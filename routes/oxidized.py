"""
Oxidized integration — /api/oxidized/
- Cache ONU index (olt_name, onu_iface, sn) from Oxidized configs
- Search ONU by SN or partial SN → find which OLT+port, link to diag
- Find duplicate SNs (same ONU registered on multiple OLTs)
- Cache stored in oxidized_cache table, updated only when OLT config changes
  (uses mtime or md5 hash, same logic as the original oxidized scripts)
"""
from olt_service.ownership import olt_rpc_route_enabled, flask_owns_olt_connections, olt_connection_process
import re
import hashlib
import logging
from copy import deepcopy
from flask import Blueprint, jsonify, request
from auth import login_required, admin_required
from db import (load_settings, save_settings, save_setting_key, settings_write_lock,
                invalidate_settings_cache, db_conn, execute, executemany, fetchall, fetchall_in, upsert_sql)
from timeutil import utcnow

log = logging.getLogger(__name__)

oxidized_bp = Blueprint('oxidized', __name__, url_prefix='/api/oxidized')

# Regexps — same as original scripts
# Match any *-olt_N/N/N interface (gpon, epon, xgpon, xpon, combo, etc.)
_IFACE_RE = re.compile(
    r'interface\s+([\w]+-olt_\d+/\d+/\d+)', re.I)
_ONU_RE   = re.compile(
    r'^\s*onu\s+(\d+)\s+(?:type\s+(\S+)\s+)?sn\s+([A-Z0-9]+)', re.I)


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _get_cfg() -> dict:
    s = load_settings()
    return s.get('oxidized', {})


def _validate_url(url: str) -> None:
    """SSRF: только http(s); loopback/link-local/metadata (в т.ч. через DNS и числовые формы) запрещены."""
    from urlguard import validate_url
    validate_url(url)


_oxd_http = None


def _get_oxd_http():
    global _oxd_http
    if _oxd_http is None:
        import requests
        _oxd_http = requests.Session()
    return _oxd_http


def _oxidized_get(url: str, path: str, timeout: int = 30):
    """HTTP GET from Oxidized with error handling, keep-alive pooling, and SSRF protection."""
    full = url.rstrip('/') + path
    _validate_url(full)
    r = _get_oxd_http().get(full, timeout=timeout, allow_redirects=False)
    if 300 <= r.status_code < 400:      # редирект мог бы уйти на внутренний адрес
        raise ValueError(f'Oxidized: редирект ({r.status_code}) заблокирован')
    r.raise_for_status()
    return r


def _parse_config(config_text: str, olt_name: str, olt_ip: str) -> list[dict]:
    """
    Parse Oxidized OLT config text → list of ONU dicts.
    Same parsing logic as the original scripts.
    """
    onus = []
    current_olt_port = None
    now = utcnow().isoformat(sep=' ', timespec='seconds')

    from olt_driver import iface_to_c320
    for line in config_text.splitlines():
        # C620: 'interface gpon_olt-1/1/1' → canonical 'gpon-olt_1/1/1'
        line = iface_to_c320(line)
        m = _IFACE_RE.search(line)
        if m:
            # gpon-olt_1/1/3 → gpon-onu_1/1/3
            current_olt_port = m.group(1).replace('-olt_', '-onu_')
            continue
        if line.strip() in ('!', '$'):   # '$' closes blocks on ZTE C620
            current_olt_port = None
            continue
        if current_olt_port:
            m2 = _ONU_RE.match(line)
            if m2:
                onu_id   = m2.group(1)
                onu_type = (m2.group(2) or '').upper()
                sn       = m2.group(3).upper()
                onus.append({
                    'olt_name':  olt_name,
                    'olt_ip':    olt_ip,
                    'onu_iface': f'{current_olt_port}:{onu_id}',
                    'sn':        sn,
                    'onu_type':  onu_type,
                    'updated_at': now,
                })
    return onus


def _get_marker(text: str) -> str:
    """MD5 hash of config text — used when mtime is unavailable."""
    return hashlib.md5(text.encode('utf-8'), usedforsecurity=False).hexdigest()


def _nn(s: str) -> str:
    """Normalize OLT/node name: case-insensitive, '_' == '-' == ' '."""
    return (s or '').strip().lower().replace('_', '-').replace(' ', '-')


def _ip_for_olt(olt_name: str, settings: dict) -> str:
    """Find IP for OLT name from settings.olts list, checking aliases too."""
    o = _find_olt(olt_name, settings)
    return o.get('host', '') if o else ''


def _olt_aliases(o: dict) -> list[str]:
    aliases = o.get('aliases') or []
    if isinstance(aliases, str):
        return [a.strip() for a in aliases.split(',') if a.strip()]
    return [str(a) for a in aliases if a]


def _find_olt(olt_name: str, settings: dict) -> dict | None:
    """
    Find OLT config by name or alias.
    Checks: exact name → alias → case-insensitive name → case-insensitive alias.
    oxd_name (with dashes) should be in aliases; hostname (with underscores) matches name directly.
    """
    name_l = olt_name.lower()
    nn = _nn(olt_name)
    olts = settings.get('olts', [])
    for o in olts:
        if o.get('name') == olt_name:
            return o
    for o in olts:
        if olt_name in _olt_aliases(o):
            return o
    for o in olts:
        if o.get('name', '').lower() == name_l:
            return o
    for o in olts:
        if name_l in [a.lower() for a in _olt_aliases(o)]:
            return o
    # 'OLT_Gubernsky_MKD' == 'olt-gubernsky-mkd'
    for o in olts:
        if _nn(o.get('name', '')) == nn or nn in [_nn(a) for a in _olt_aliases(o)]:
            return o
    return None


def _update_cache_for_olt(db, olt_name: str, olt_ip: str, onus: list[dict]) -> int:
    """Replace all cache entries for this OLT atomically using batch insert."""
    execute(db, 'DELETE FROM oxidized_cache WHERE olt_name=?', (olt_name,))
    if onus:
        executemany(db,
            'INSERT INTO oxidized_cache (olt_name,olt_ip,onu_iface,sn,onu_type,updated_at) '
            'VALUES (?,?,?,?,?,?)',
            [(o['olt_name'], o['olt_ip'], o['onu_iface'], o['sn'], o['onu_type'], o['updated_at'])
             for o in onus])
    return len(onus)


# ─── Routes ──────────────────────────────────────────────────────────────────

@oxidized_bp.post('/sync')
@login_required
@admin_required
def sync():
    """
    Sync ONU cache from Oxidized.
    Checks each OLT's mtime (or hash if mtime unknown) — only fetches
    configs that changed since last sync. Same logic as original scripts.

    Body: {force: bool}  — force=true re-fetches all regardless of mtime
    """
    d = request.json or {}
    force = bool(d.get('force', False))
    cfg = _get_cfg()
    url = cfg.get('url', '').strip()
    # Support comma-separated models: "ZTEOLT, BDCOMOLT, CDATA"
    models_raw = cfg.get('model', 'ZTEOLT, ZTEOLT620')
    models = {m.strip() for m in models_raw.split(',') if m.strip()}

    if not url:
        return jsonify({'error': 'Oxidized URL не настроен (Настройки → Oxidized)'}), 400

    from cluster_state import try_dist_lock, release_dist_lock
    ok_lock, lock_token = try_dist_lock('oxidized_autosync', ttl_sec=600)
    if not ok_lock:
        return jsonify({'error': 'Синхронизация Oxidized уже выполняется'}), 409
    try:
        return _run_manual_sync(url, models, force)
    finally:
        release_dist_lock('oxidized_autosync', lock_token)


def _sync_markers() -> dict:
    # Older manual syncs stored a marker without ever recording the hostname.
    # In that case even an unchanged config needs to be read again.
    # Без JOIN: в MariaDB у таблиц могут быть разные collation (ошибка 1267).
    with db_conn() as db:
        named = {r['oxd_name'] for r in fetchall(
            db, "SELECT oxd_name FROM oxidized_node_names WHERE TRIM(hostname) <> ''")}
        rows = fetchall(db, 'SELECT olt_name, marker FROM oxidized_sync')
    return {r['olt_name']: r['marker'] for r in rows if r['olt_name'] in named}


def _save_node_info(conn, node: dict, config_text: str, now_str: str) -> None:
    hostname = _hostname_from_config(config_text)
    ip = (node.get('ip') or '').strip()
    if not hostname:
        # Конфиг без строки hostname не должен стирать ранее найденное имя.
        row = fetchall(conn, 'SELECT hostname FROM oxidized_node_names WHERE oxd_name=?',
                       (node['name'],))
        hostname = row[0]['hostname'] if row else ''
    if hostname or ip:
        execute(conn,
                upsert_sql('oxidized_node_names',
                           ['oxd_name', 'hostname', 'ip', 'updated_at'], 'oxd_name'),
                (node['name'], hostname, ip, now_str))


def _run_manual_sync(url: str, models: set, force: bool):
    """Fetch and synchronize Oxidized configs under cluster lock."""
    settings = load_settings()

    try:
        nodes_r = _oxidized_get(url, '/nodes.json', 60)
        nodes = nodes_r.json()
    except Exception as e:
        return jsonify({'error': f'Ошибка подключения к Oxidized: {e}'}), 500

    # Load existing sync markers
    markers = _sync_markers()

    updated = skipped = errors = 0
    details = []
    log.info(f'Oxidized sync start: force={force}, models={models}, nodes={len(nodes)}')

    for node in nodes:
        if node.get('model') not in models:
            continue
        name  = node.get('name', '')
        group = node.get('group', '')
        mtime = node.get('mtime', '')
        if not name:
            continue

        olt_ip = _ip_for_olt(name, settings)
        fetch_path = f'/node/fetch/{group}/{name}' if group else f'/node/fetch/{name}'

        # Decide if update needed
        old_marker = markers.get(name)
        new_marker  = mtime if mtime and mtime != 'unknown' else None
        should_update = force

        if not force:
            if new_marker:
                should_update = (old_marker != new_marker)
                if not should_update:
                    log.debug(f'  {name}: mtime unchanged ({new_marker}), skip')
            else:
                should_update = True   # must fetch to compare hash

        if not should_update:
            skipped += 1
            # Still update synced_at so status shows current time
            now_str = utcnow().isoformat(sep=' ', timespec='seconds')
            with db_conn() as conn:
                execute(conn,
                    upsert_sql('oxidized_sync', ['olt_name', 'marker', 'synced_at'], 'olt_name'),
                    (name, new_marker, now_str))
            continue

        # Fetch config
        log.info(f'  {name}: fetching {fetch_path} (mtime={mtime!r})')
        try:
            cfg_r = _oxidized_get(url, fetch_path, 30)
            config_text = cfg_r.text
            log.info(f'  {name}: got {len(config_text)} chars, status={cfg_r.status_code}')
        except Exception as e:
            errors += 1
            log.warning(f'  {name}: fetch error: {e}')
            details.append({'olt': name, 'error': str(e)})
            continue

        # Validate config — reject HTML responses, allow empty configs
        if '<html' in config_text.lower():
            errors += 1
            log.warning(f'  {name}: HTML response, skipping')
            details.append({'olt': name, 'error': 'HTML ответ — проверьте URL Oxidized'})
            continue
        if not config_text.strip():
            skipped += 1
            log.info(f'  {name}: empty config (no ONUs)')
            details.append({'olt': name, 'note': 'пустой конфиг (нет ONU)'})
            continue

        # If no mtime — use hash as marker
        if not new_marker:
            new_marker = _get_marker(config_text)
            if not force and old_marker == new_marker:
                skipped += 1
                log.info(f'  {name}: hash unchanged, skip cache update')
                with db_conn() as conn:
                    execute(conn,
                        upsert_sql('oxidized_sync', ['olt_name', 'marker', 'synced_at'], 'olt_name'),
                        (name, new_marker, utcnow().isoformat(sep=' ', timespec='seconds')))
                continue

        # Parse and store ONUs
        onus = _parse_config(config_text, name, olt_ip)
        log.info(f'  {name}: parsed {len(onus)} ONUs, writing to cache')
        # Parse and store profiles
        try:
            from olt_profiles import parse_oxd_profiles, save_profiles_to_db
            profiles = parse_oxd_profiles(config_text)
            if profiles:
                save_profiles_to_db(name, profiles)
                log.info(f'  {name}: saved {len(profiles)} profiles to DB')
        except Exception as pe:
            log.warning(f'  {name}: profile parse error: {pe}')
        now_str = utcnow().isoformat(sep=' ', timespec='seconds')
        try:
            with db_conn() as conn:
                cnt = _update_cache_for_olt(conn, name, olt_ip, onus)
                _save_node_info(conn, node, config_text, now_str)
                execute(conn,
                    upsert_sql('oxidized_sync', ['olt_name', 'marker', 'synced_at'], 'olt_name'),
                    (name, new_marker, now_str))
            log.info(f'  {name}: cached {cnt} ONUs OK, synced_at={now_str}')
        except Exception as db_err:
            log.error(f'  {name}: DB write FAILED: {db_err}')
            errors += 1
            details.append({'olt': name, 'error': f'DB: {db_err}'})
            continue

        updated += 1
        details.append({'olt': name, 'onus': cnt, 'ip': olt_ip})

    log.info(f'Oxidized sync done: updated={updated} skipped={skipped} errors={errors}')
    # Manual refresh updates the config cache only. Inventory changes belong to auto-sync.
    return jsonify({
        'ok': True,
        'updated': updated, 'skipped': skipped, 'errors': errors,
        'details': details,
    })


def _do_sync(force: bool = False) -> None:
    """
    Background-callable sync — replicates sync() logic without Flask context.
    Called by ConnectionManager.start_oxidized_timer().
    """
    from cluster_state import try_dist_lock, release_dist_lock
    ok_lock, lock_token = try_dist_lock('oxidized_autosync', ttl_sec=600)
    if not ok_lock:
        log.debug('Oxidized auto-sync skipped: another instance holds lock')
        return
    try:
        cfg = _get_cfg()
        url = cfg.get('url', '').strip()
        if not url:
            return
        models_raw = cfg.get('model', 'ZTEOLT, ZTEOLT620')
        models = {m.strip() for m in models_raw.split(',') if m.strip()}
        settings = load_settings()

        import requests as _req
        nodes_r = _req.get(url.rstrip('/') + '/nodes.json', timeout=60)
        nodes_r.raise_for_status()
        nodes = nodes_r.json()

        markers = _sync_markers()

        for node in nodes:
            if node.get('model') not in models:
                continue
            name  = node.get('name', '')
            group = node.get('group', '')
            mtime = node.get('mtime', '')
            if not name:
                continue

            old_marker = markers.get(name)
            new_marker = mtime if mtime and mtime != 'unknown' else None
            if not force and new_marker and old_marker == new_marker:
                continue

            fetch_path = f'/node/fetch/{group}/{name}' if group else f'/node/fetch/{name}'
            try:
                cfg_r = _req.get(url.rstrip('/') + fetch_path, timeout=30)
                cfg_r.raise_for_status()
                config_text = cfg_r.text
            except Exception as e:
                log.debug(f'oxidized sync: fetch {name} failed: {e}')
                continue

            if '<html' in config_text.lower():
                continue
            if not config_text.strip():
                continue

            if not new_marker:
                new_marker = _get_marker(config_text)
                if not force and old_marker == new_marker:
                    continue

            olt_ip = _ip_for_olt(name, settings)
            onus = _parse_config(config_text, name, olt_ip)
            # Parse and save profiles
            try:
                from olt_profiles import parse_oxd_profiles, save_profiles_to_db
                profiles = parse_oxd_profiles(config_text)
                if profiles:
                    save_profiles_to_db(name, profiles)
            except Exception as pe:
                log.warning(f'  {name}: profile parse error: {pe}')
            now_str = utcnow().isoformat(sep=' ', timespec='seconds')

            with db_conn() as conn:
                _save_node_info(conn, node, config_text, now_str)
                _update_cache_for_olt(conn, name, olt_ip, onus)
                execute(conn,
                    upsert_sql('oxidized_sync', ['olt_name', 'marker', 'synced_at'], 'olt_name'),
                    (name, new_marker, now_str))
        log.info('Oxidized background sync done')

        # ── Auto-update OLT IPs and add new OLTs from Oxidized nodes ──────────
        _sync_olts_from_nodes(nodes, models, settings)

    except Exception as e:
        log.warning(f'Oxidized background sync error: {e}')
    finally:
        release_dist_lock('oxidized_autosync', lock_token)


def _sync_olts_from_nodes(nodes: list, models: set, settings: dict) -> None:
    """
    After Oxidized sync:
    1. Update IP for existing OLTs if changed
    2. Add new OLTs not yet in settings
    Skip nodes whose hostname, Oxidized name and IP identify different OLTs.
    """
    try:
        # Load hostname→ip map from DB (populated during config fetch)
        from db import fetchall as _fall
        with db_conn() as _db:
            node_rows = _fall(_db, 'SELECT oxd_name, hostname, ip FROM oxidized_node_names')
        # oxd_name → {hostname, ip}
        node_info = {r['oxd_name']: {'hostname': r['hostname'], 'ip': r['ip']}
                     for r in node_rows}

        olts    = deepcopy(settings.get('olts', []))
        oxd_cfg = settings.get('oxidized', {})
        auto_update_ip = oxd_cfg.get('auto_update_ip', False)
        auto_add_olts  = oxd_cfg.get('auto_add_olts', False)

        # Build lookup maps for our OLTs
        name_map = {_nn(o['name']): i for i, o in enumerate(olts)}
        ip_map   = {o['host'].strip(): i for i, o in enumerate(olts) if o.get('host')}
        # Also index by aliases
        alias_map = {}
        for i, o in enumerate(olts):
            for a in _olt_aliases(o):
                alias_map[_nn(a)] = i

        changed = False
        reset_ips = []

        if not models:
            log.warning('Oxidized auto-sync: no models configured, skipping OLT sync')
            return

        for node in nodes:
            # Only process nodes with configured models (ZTEOLT, BDCOMOLT, etc.)
            if node.get('model') not in models:
                continue
            oxd_name = node.get('name', '').strip()
            node_ip  = (node.get('ip') or '').strip()
            if not oxd_name:
                continue

            info     = node_info.get(oxd_name, {})
            hostname = info.get('hostname', '').strip()
            ip = node_ip or (info.get('ip') or '').strip()
            matches = {ip_map.get(ip)}
            for key in (oxd_name, hostname):
                if key:
                    matches.update((name_map.get(_nn(key)), alias_map.get(_nn(key))))
            matches.discard(None)
            if len(matches) > 1:
                log.warning('Oxidized auto-sync: conflicting OLT matches for %s, skipping', oxd_name)
                continue

            if matches:
                matched_idx = matches.pop()
                olt = olts[matched_idx]
                aliases = _olt_aliases(olt)
                # Repair only a fallback name on the same IP. Keep custom names.
                if (auto_add_olts and hostname and hostname != oxd_name
                        and olt['name'] == oxd_name and node_ip
                        and olt.get('host', '').strip() == node_ip):
                    del name_map[_nn(oxd_name)]
                    olt['name'] = hostname
                    name_map[_nn(hostname)] = matched_idx
                    aliases = [a for a in aliases if a != hostname]
                    olt['aliases'] = aliases
                    changed = True
                    log.info('Oxidized auto-sync: restored hostname %s for %s', hostname, oxd_name)
                # oxd_name (OLT-IVLEVO) → alias, so Oxidized search links work
                if oxd_name and oxd_name != olt['name'] and oxd_name not in aliases:
                    aliases.append(oxd_name)
                    olt['aliases'] = aliases
                    alias_map[_nn(oxd_name)] = matched_idx
                    log.info(f'Oxidized auto-sync: added alias {oxd_name!r} → {olt["name"]}')
                    changed = True
                if auto_update_ip and ip:
                    olt    = olts[matched_idx]
                    old_ip = olt.get('host', '').strip()
                    if old_ip != ip:
                        olt['host'] = ip
                        if old_ip in ip_map: del ip_map[old_ip]
                        ip_map[ip] = matched_idx
                        log.info(f'Oxidized auto-sync: {olt["name"]} IP {old_ip} → {ip}')
                        if old_ip and old_ip not in reset_ips:
                            reset_ips.append(old_ip)
                        changed = True
                old_vendor = (olt.get('vendor') or '').lower()
                new_vendor = _vendor_from_oxd_model(node.get('model', ''))
                if (old_vendor in ('zte', 'zte_c620')
                        and new_vendor in ('zte', 'zte_c620')
                        and new_vendor != old_vendor):
                    olt['vendor'] = new_vendor
                    log.info(f'Oxidized auto-sync: {olt["name"]} vendor {old_vendor} → {new_vendor}')
                    cur_ip = olt.get('host', '').strip()
                    if cur_ip and cur_ip not in reset_ips:
                        reset_ips.append(cur_ip)
                    changed = True
            else:
                if not auto_add_olts or not ip:
                    continue
                # hostname from config = real OLT name; oxd_name goes to aliases
                use_name = hostname or oxd_name
                new_idx  = len(olts)
                olts.append({
                    'name':      use_name,
                    'host':      ip,
                    'vendor':    _vendor_from_oxd_model(node.get('model', '')),
                    'aliases':   [oxd_name] if oxd_name and oxd_name != use_name else [],
                    'username':  '',
                    'password':  '',
                    'community': '',
                })
                name_map[_nn(use_name)] = new_idx
                ip_map[ip]          = new_idx
                alias_map[_nn(oxd_name)] = new_idx
                log.info(f'Oxidized auto-sync: added {use_name} ({ip}), alias={oxd_name}')
                changed = True

        if changed:
            with settings_write_lock():
                current = load_settings()
                if (current.get('olts', []) != settings.get('olts', [])
                        or current.get('oxidized', {}) != oxd_cfg):
                    log.warning('Oxidized auto-sync: settings changed during fetch, deferring update')
                    return
                save_setting_key('olts', olts)
                invalidate_settings_cache()
            if flask_owns_olt_connections():
                for old_ip in reset_ips:
                    try:
                        from connection_manager import cm
                        cm.reset_olt_pool(old_ip)
                    except Exception as e:
                        log.warning(f'Oxidized sync: reset pool {old_ip}: {e}')
            elif olt_connection_process() == "service":
                try:
                    from connection_manager import cm
                    from olt_connection_service import reconcile_service_pools
                    reconcile_service_pools(cm, {**current, 'olts': olts})
                except Exception:
                    log.exception("Oxidized auto-sync: local service pool reconciliation failed")
            else:
                # Reconcile the service-owned pools after the shared settings
                # have been persisted. RPC failure is logged; never use Flask CM.
                try:
                    from olt_rpc.adapter import OltReadOnlyRpcAdapter
                    OltReadOnlyRpcAdapter(timeout=30.0).monitor_reconcile_pools()
                except Exception as exc:
                    log.exception("Oxidized auto-sync: service pool reconciliation failed")
            log.info('Oxidized auto-sync: settings saved')
    except Exception as e:
        log.warning(f'Oxidized _sync_olts_from_nodes error: {e}')


_SEARCH_DEFAULT_LIMIT = 200
_SEARCH_MAX_LIMIT = 500


def _escape_like(value: str, escape: str = '!') -> str:
    """Escape SQL LIKE wildcard characters using the given escape character."""
    return (value
            .replace(escape, escape + escape)
            .replace('%', escape + '%')
            .replace('_', escape + '_'))


def _parse_search_limit(raw_limit: str | None) -> int:
    """Parse and clamp the Oxidized search page limit to [1, _SEARCH_MAX_LIMIT]."""
    if raw_limit is None or raw_limit == '':
        return _SEARCH_DEFAULT_LIMIT
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError):
        return _SEARCH_DEFAULT_LIMIT
    return max(1, min(limit, _SEARCH_MAX_LIMIT))


@oxidized_bp.get('/search')
@login_required
def search():
    """
    Search ONU by SN (full or partial) in Oxidized cache.
    Query: q=ZTEGC1025  (min 4 chars), optional limit (default 200, max 500)
    Returns matching ONU with OLT info and link to diag.
    """
    q = request.args.get('q', '').strip().upper()
    if len(q) < 4:
        return jsonify({'error': 'Минимум 4 символа'}), 400

    limit = _parse_search_limit(request.args.get('limit'))
    like_pat = f'%{_escape_like(q)}%'
    settings = load_settings()

    try:
        with db_conn() as db:
            rows = fetchall(db,
                "SELECT * FROM oxidized_cache WHERE sn LIKE ? ESCAPE '!' "
                'ORDER BY olt_name, onu_iface LIMIT ?',
                (like_pat, limit))
            if len(rows) >= limit:
                total = int(fetchall(db,
                    "SELECT COUNT(*) AS n FROM oxidized_cache WHERE sn LIKE ? ESCAPE '!'",
                    (like_pat,))[0]['n'])
            else:
                total = len(rows)

        olt_cache: dict[str, dict | None] = {}
        results = []
        for r in rows:
            d = dict(r)
            oxd_name = d['olt_name']  # name as stored in Oxidized
            if oxd_name not in olt_cache:
                olt_cache[oxd_name] = _find_olt(oxd_name, settings)
            olt = olt_cache[oxd_name]
            d['in_settings']  = olt is not None
            # Use canonical name from settings for diag/copy links
            d['canonical_name'] = olt['name'] if olt else oxd_name
            if not d['olt_ip'] and olt:
                d['olt_ip'] = olt.get('host', '')
            results.append(d)

        return jsonify({
            'results': results,
            'total': total,
            'limit': limit,
            'truncated': total > len(results),
            'query': q,
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@oxidized_bp.get('/duplicates')
@login_required
def duplicates():
    """
    Find ONU with the same SN on multiple OLTs.
    Returns: list of {sn, count, locations: [{olt_name, olt_ip, onu_iface}]}
    """
    try:
        with db_conn() as db:
            # SNs that appear more than once (same or different OLT)
            dup_sns = fetchall(db,
                'SELECT sn, COUNT(DISTINCT olt_name) AS olt_count, COUNT(*) AS total '
                'FROM oxidized_cache '
                'GROUP BY sn '
                'HAVING total > 1 '
                'ORDER BY olt_count DESC, total DESC, sn')

            if not dup_sns:
                return jsonify({'duplicates': [], 'total': 0})

            # Single query for all locations instead of N+1
            dup_sn_set = tuple(r['sn'] for r in dup_sns)
            all_locs = fetchall_in(db,
                'SELECT olt_name, olt_ip, onu_iface, onu_type, updated_at, sn '
                'FROM oxidized_cache WHERE sn IN ({ph}) ORDER BY sn, olt_name',
                dup_sn_set)

        # Group locations by SN
        from collections import defaultdict
        locs_by_sn = defaultdict(list)
        for loc in all_locs:
            locs_by_sn[loc['sn']].append(dict(loc))

        settings = load_settings()
        results = []
        for row in dup_sns:
            locs_out = []
            for d in locs_by_sn.get(row['sn'], []):
                olt = _find_olt(d['olt_name'], settings)
                d['canonical_name'] = olt['name'] if olt else d['olt_name']
                d['in_settings'] = olt is not None
                if not d['olt_ip'] and olt:
                    d['olt_ip'] = olt.get('host', '')
                locs_out.append(d)
            results.append({
                'sn':        row['sn'],
                'olt_count': row['olt_count'],
                'locations': locs_out,
            })

        return jsonify({'duplicates': results, 'total': len(results)})
    except Exception as e:
        return jsonify({'error': str(e)}), 500




def _chunk_rpc_locations(items: list, limit: int = 500) -> list[list]:
    """Split large duplicate batches for RPC without fragmenting per-OLT order needlessly."""
    if len(items) <= limit:
        return [items]
    from collections import defaultdict
    ordered: list = []
    if all(isinstance(x, dict) and isinstance(x.get('olt_name'), str) for x in items):
        by_olt = defaultdict(list)
        for item in items:
            by_olt[item['olt_name'].strip()].append(item)
        for grp in by_olt.values():
            ordered.extend(grp)
    else:
        ordered = list(items)
    return [ordered[i:i + limit] for i in range(0, len(ordered), limit)]


@oxidized_bp.post('/duplicates/check')
@login_required
def duplicates_check():
    """Poll OLT via SNMP (fallback: telnet) for duplicate ONU states."""
    locations = (request.json or {}).get('locations', [])
    if not isinstance(locations, list) or not locations:
        return jsonify({'error': 'locations required'}), 400
    if olt_rpc_route_enabled("OLT_RPC_OXIDIZED_DUPLICATES_CHECK"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            adapter = OltReadOnlyRpcAdapter(timeout=180.0)
            results = []
            for batch in _chunk_rpc_locations(locations):
                result = adapter.oxidized_duplicates_check(batch)
                if not isinstance(result, dict) or not isinstance(result.get("results"), list):
                    return jsonify({"error": "invalid OLT service response"}), 502
                results.extend(result["results"])
            return jsonify({"results": results})
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            log.exception("Oxidized duplicate check RPC failed")
            return jsonify({"error": "OLT service unavailable"}), 503

    from concurrent.futures import ThreadPoolExecutor, as_completed
    from collections import defaultdict
    from olt_driver import get_olt_config

    locations = (request.json or {}).get('locations', [])
    if not locations:
        return jsonify({'error': 'locations required'}), 400

    by_olt = defaultdict(list)
    for loc in locations:
        by_olt[loc['olt_name']].append(loc['onu_iface'])

    iface_sn_map = {f"{loc['olt_name']}|{loc['onu_iface']}": loc.get('sn', '')
                    for loc in locations}

    def check_olt_snmp(olt_name, ifaces, iface_sn_map):
        out = []
        try:
            cfg       = get_olt_config(olt_name)
            community = cfg.get('snmp_community') or cfg.get('community', '')
            if not community:
                raise ValueError('no SNMP community')
            from snmp import snmp_onu_states_get
            states    = snmp_onu_states_get(cfg['host'], community, ifaces, timeout=10.0)
            iface_map = {s['onu_iface']: s for s in states}
            for iface in ifaces:
                s    = iface_map.get(iface)
                last = (s['last_online'] or s['last_offline'] or '') if s else ''
                out.append({'olt_name': olt_name, 'onu_iface': iface,
                            'status':      s['status'] if s else 'not_found',
                            'last_change': last})
        except Exception as e:
            log.warning(f'duplicates_check SNMP {olt_name}: {e!r} — falling back to telnet')
            out = check_olt_telnet(olt_name, ifaces)
        return out

    def check_olt_telnet(olt_name, ifaces):
        from parsers import parse_onu_detail_info, onu_status_from_history
        from olt_driver import olt_run, get_olt_config
        out = []
        try:
            cfg  = get_olt_config(olt_name)
            cmds = [(f'sh gpon onu detail-info {iface}', cfg['prompt']) for iface in ifaces]
            raws = olt_run(olt_name, cmds, timeout=15 * len(ifaces))
            for iface, raw in zip(ifaces, raws):
                try:
                    info, history = parse_onu_detail_info(raw)
                    st = onu_status_from_history(history, info)
                    out.append({'olt_name': olt_name, 'onu_iface': iface,
                                'status': st['status'], 'last_change': st['last_change']})
                except Exception as e2:
                    out.append({'olt_name': olt_name, 'onu_iface': iface,
                                'status': 'error', 'last_change': '', 'error': str(e2)})
        except Exception as e:
            return [{'olt_name': olt_name, 'onu_iface': iface,
                     'status': 'error', 'last_change': '', 'error': str(e)}
                    for iface in ifaces]
        return out

    results = []
    # SNMP GET is fast and stateless — allow more parallel OLTs
    # Telnet fallback uses olt_run which has its own per-host lock
    max_parallel = min(8, len(by_olt))
    with ThreadPoolExecutor(max_workers=max_parallel) as ex:
        futures = {ex.submit(check_olt_snmp, olt, ifaces, iface_sn_map): olt
                   for olt, ifaces in by_olt.items()}
        for f in as_completed(futures, timeout=120):
            try:
                results.extend(f.result())
            except Exception as e:
                log.warning(f'duplicates_check: {e}')

    return jsonify({'results': results})


@oxidized_bp.post('/duplicates/delete')
@login_required
def duplicates_delete():
    """
    Batch delete ONUs grouped by OLT — one write per OLT.
    Body: {items: [{olt_name, onu_iface}, ...]}
    """
    import os
    body = request.json or {}
    rpc_items = body.get('items', [])
    if not rpc_items and body.get('olt_name'):
        rpc_items = [{'olt_name': body['olt_name'],
                      'onu_iface': body.get('onu_iface', '')}]
    if not isinstance(rpc_items, list) or not rpc_items:
        return jsonify({'error': 'items required'}), 400
    if olt_rpc_route_enabled("OLT_RPC_OXIDIZED_DUPLICATES_DELETE"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            adapter = OltReadOnlyRpcAdapter(timeout=240.0)
            results = []
            for batch in _chunk_rpc_locations(rpc_items):
                part = adapter.oxidized_duplicates_delete(batch)
                if not isinstance(part, dict) or not isinstance(part.get("results"), list):
                    return jsonify({"error": "invalid OLT service response"}), 502
                results.extend(part["results"])
            result = {
                "results": results,
                "ok": sum(1 for x in results if x.get("ok")),
                "failed": sum(1 for x in results if not x.get("ok")),
            }
            # Keep the Oxidized DB cache in Flask; only the service process
            # performs equipment writes. Delete cache rows only after confirmed
            # successful OLT deletion results.
            removed = [(x.get("olt_name"), x.get("onu_iface"))
                       for x in results
                       if x.get("ok") and x.get("olt_name") and x.get("onu_iface")]
            if removed:
                try:
                    with db_conn() as conn:
                        for olt_name, iface in removed:
                            execute(conn,
                                'DELETE FROM oxidized_cache WHERE olt_name=? AND onu_iface=?',
                                (olt_name, iface))
                except Exception as cache_exc:
                    log.warning("Oxidized cache cleanup after RPC delete failed: %s",
                                type(cache_exc).__name__)
            return jsonify(result)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            log.exception("Oxidized duplicate delete RPC failed")
            return jsonify({"error": "OLT service unavailable"}), 503

    from collections import defaultdict
    from concurrent.futures import ThreadPoolExecutor, as_completed
    from olt_driver import olt_run_write, get_olt_config, cmd as vcmd

    body  = request.json or {}
    items = body.get('items', [])
    # Compat: single {olt_name, onu_iface} → wrap in list
    if not items and body.get('olt_name'):
        items = [{'olt_name': body['olt_name'], 'onu_iface': body.get('onu_iface', '')}]
    if not items:
        return jsonify({'error': 'items required'}), 400

    # Group by OLT
    by_olt = defaultdict(list)
    for item in items:
        olt  = item.get('olt_name', '').strip()
        face = item.get('onu_iface', '').strip()
        if olt and face:
            by_olt[olt].append(face)

    def _delete_on_olt(olt_name, ifaces):
        try:
            from parsers import OltOutputError
            from validators import canon_iface
            cfg = get_olt_config(olt_name)
            p   = cfg['prompt']

            _re_dup_onu = re.compile(r'^(gpon|epon)-onu_(\d+/\d+/\d+):(\d+)$', re.I)
            by_port = defaultdict(list)
            bad = []
            for iface in ifaces:
                canon = canon_iface(iface)
                m = _re_dup_onu.fullmatch(canon)
                if not m:
                    bad.append({'onu_iface': iface, 'error': 'bad format'})
                    continue
                is_epon = m.group(1).lower() == 'epon'
                port    = m.group(2)
                onu_id  = m.group(3)
                by_port[(port, is_epon)].append((onu_id, iface))

            if not by_port:
                return bad

            conf    = vcmd(cfg, 'conf_t')
            cmds    = [(conf, p)]
            deleted = []
            for (port, is_epon), onu_list in by_port.items():
                prefix = 'epon-olt_' if is_epon else 'gpon-olt_'
                cmds.append((f'interface {prefix}{port}', p))
                for onu_id, iface in sorted(onu_list, key=lambda x: int(x[0])):
                    cmds.append((f'no onu {onu_id}', p))
                    deleted.append(iface)
                cmds.append(('exit', p))
            cmds.append(('exit', p))   # exit conf t

            # Run delete commands and write separately so write gets its own
            # timeout and we can log each step independently.
            log.info(f'duplicates_delete: {olt_name} running {len(cmds)} delete cmds for {deleted}')
            del_outs = olt_run_write(olt_name, cmds, timeout=30, checked=True)
            bad_del = next((o for o in del_outs or [] if isinstance(o, str) and o.startswith('ERROR:')), None)
            if bad_del:
                raise OltOutputError(bad_del)

            write_cmd = vcmd(cfg, 'write')
            log.info(f'duplicates_delete: {olt_name} running write')
            write_outs = olt_run_write(olt_name, [(write_cmd, p)], timeout=90, checked=True)
            bad_wr = next((o for o in write_outs or [] if isinstance(o, str) and o.startswith('ERROR:')), None)
            if bad_wr:
                raise OltOutputError(bad_wr)

            # Remove the deleted ONUs from the local Oxidized cache so they
            # don't reappear in the duplicates list until the next full sync.
            if deleted:
                try:
                    from db import db_conn, execute
                    with db_conn() as conn:
                        for iface in deleted:
                            execute(conn,
                                'DELETE FROM oxidized_cache WHERE olt_name=? AND onu_iface=?',
                                (olt_name, iface))
                except Exception as ce:
                    log.warning(f'duplicates_delete cache cleanup {olt_name}: {ce}')

            out = [{'olt_name': olt_name, 'onu_iface': i, 'ok': True} for i in deleted]
            out.extend(bad)
            return out
        except Exception as e:
            log.warning(f'duplicates_delete {olt_name}: {e}')
            return [{'olt_name': olt_name, 'onu_iface': i, 'ok': False, 'error': str(e)}
                    for i in ifaces]

    # Parallel delete across different OLTs — limit to 2 to avoid overwhelming
    # OLT telnet session limits (OLTs typically allow 1-2 concurrent sessions)
    results = []
    with ThreadPoolExecutor(max_workers=min(2, len(by_olt))) as ex:
        futures = {ex.submit(_delete_on_olt, olt, ifaces): olt
                   for olt, ifaces in by_olt.items()}
        for f in as_completed(futures, timeout=180):
            try:
                results.extend(f.result())
            except Exception as e:
                log.warning(f'duplicates_delete future: {e}')

    ok_count   = sum(1 for r in results if r.get('ok'))
    fail_count = sum(1 for r in results if not r.get('ok'))
    return jsonify({'results': results, 'ok': ok_count, 'failed': fail_count})



@oxidized_bp.get('/logins')
@login_required
def olt_logins():
    """Get logins for all ONUs on an OLT. Query: olt=OLT_Name"""
    olt_name = request.args.get('olt', '').strip()
    if not olt_name:
        return jsonify({'error': 'olt required'}), 400
    try:
        with db_conn() as db:
            rows = fetchall(db,
                'SELECT DISTINCT sn FROM oxidized_cache WHERE olt_name=? ORDER BY sn',
                (olt_name,))
            sns  = [r['sn'] for r in rows]
            if not sns:
                return jsonify({'logins': [], 'total': 0, 'found': 0, 'olt': olt_name})

            upper_sns = [s.upper() for s in sns]
            # Split into chunks to avoid huge IN clauses (SQLite limit ~999)
            def _chunks(lst, n):
                for i in range(0, len(lst), n):
                    yield lst[i:i+n]

            # address_book and esb_cache — chunked to stay within SQLite IN limit
            addr_map, esb_map = {}, {}
            for chunk in _chunks(upper_sns, 200):
                ph = ','.join('?' * len(chunk))
                for r in fetchall(db,
                        f'SELECT sn, login FROM address_book '
                        f'WHERE UPPER(sn) IN ({ph}) AND login != ""', chunk):
                    addr_map[r['sn'].upper()] = r['login']
                for r in fetchall(db,
                        f'SELECT sn, login FROM esb_cache '
                        f'WHERE UPPER(sn) IN ({ph}) AND sn IS NOT NULL', chunk):
                    if r['sn'] and r['login']:
                        esb_map[r['sn'].upper()] = r['login']

            logins = []
            for sn in sns:
                login = addr_map.get(sn.upper()) or esb_map.get(sn.upper())
                if login:
                    logins.append(login)

        return jsonify({'logins': logins, 'total': len(sns),
                        'found': len(logins), 'olt': olt_name})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


# ── Oxidized OLT import ───────────────────────────────────────────────────────

def _vendor_from_oxd_model(oxd_model: str) -> str:
    """Detect vendor from Oxidized model name (e.g. ZTEOLT→zte, BDCOMOLT→bdcom)."""
    m = oxd_model.upper()
    if m == 'ZTEOLT620' or 'C620' in m:
        return 'zte_c620'
    if 'HUAWEI' in m or 'MA5' in m:
        return 'huawei'
    if 'BDCOM' in m or 'P3' in m:
        return 'bdcom'
    if 'CDATA' in m:
        return 'zte'  # CDATA uses ZTE-compatible CLI
    return 'zte'  # default


def _hostname_from_config(config_text: str) -> str:
    """Extract hostname from ZTE config text (first 'hostname XXX' line)."""
    m = re.search(r'''^[\ufeff \t]*hostname[ \t]+["']?([^\s"']+)''',
                  config_text, re.MULTILINE | re.IGNORECASE)
    return m.group(1) if m else ''


@oxidized_bp.post('/import_preview')
@login_required
@admin_required
def import_preview():
    """
    Preview OLT list from Oxidized for import.
    Reads nodes.json, fetches config for each matching node, extracts hostname.
    Returns candidates with dup_ip / dup_name / name_mismatch flags.
    """
    cfg  = _get_cfg()
    url  = cfg.get('url', '').strip()
    if not url:
        return jsonify({'error': 'Oxidized URL не настроен'}), 400

    models_raw = cfg.get('model', 'ZTEOLT, ZTEOLT620')
    models     = {m.strip() for m in models_raw.split(',') if m.strip()}

    settings = load_settings()
    # Build lookup maps from current OLT settings
    existing_by_ip   = {o['host'].strip(): o for o in settings.get('olts', []) if o.get('host')}
    existing_by_name = {o['name'].strip(): o for o in settings.get('olts', []) if o.get('name')}

    try:
        nodes_r = _oxidized_get(url, '/nodes.json', 60)
        nodes_r.raise_for_status()
        nodes = nodes_r.json()
    except Exception as e:
        return jsonify({'error': f'Ошибка Oxidized nodes.json: {e}'}), 500

    import concurrent.futures

    def fetch_node(node):
        name  = node.get('name', '')
        group = node.get('group', '')
        model = node.get('model', '')
        ip    = node.get('ip', '').strip()
        if not name or model not in models:
            return None
        # Fetch config to get hostname
        fetch_path = f'/node/fetch/{group}/{name}' if group else f'/node/fetch/{name}'
        try:
            r = _oxidized_get(url, fetch_path, 20)
            config_text = r.text
        except Exception as e:
            log.debug(f'oxidized candidates: fetch {fetch_path}: {e}')
            config_text = ''
        hostname = _hostname_from_config(config_text) if config_text.strip() else ''

        # Determine status vs existing
        olt_by_ip   = existing_by_ip.get(ip)
        olt_by_name = existing_by_name.get(hostname) if hostname else None

        dup_ip          = ip in existing_by_ip
        dup_name        = bool(hostname and hostname in existing_by_name)
        name_mismatch   = dup_ip and olt_by_ip and hostname and olt_by_ip['name'] != hostname
        ip_changed      = dup_name and olt_by_name and olt_by_name['host'] != ip

        # Check if oxd_name is missing from existing OLT aliases
        oxd_name = node.get('name', '')
        existing_olt = olt_by_ip or olt_by_name
        alias_missing = bool(
            existing_olt and oxd_name and oxd_name != hostname
            and oxd_name not in (existing_olt.get('aliases') or [])
            and oxd_name != existing_olt.get('name', '')
        )

        return {
            'oxd_name':      name,
            'hostname':      hostname,
            'host':          ip,
            'model':         model,
            'group':         group,
            'dup_ip':        dup_ip,
            'dup_name':      dup_name,
            'name_mismatch': name_mismatch,
            'ip_changed':    ip_changed,
            'alias_missing': alias_missing,
            'current_name':  olt_by_ip['name'] if olt_by_ip else '',
            'current_ip':    olt_by_name['host'] if olt_by_name else '',
        }

    candidates = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as ex:
        futures = [ex.submit(fetch_node, n) for n in nodes]
        for f in concurrent.futures.as_completed(futures, timeout=30):
            result = f.result()
            if result:
                candidates.append(result)

    candidates.sort(key=lambda c: (c.get('hostname') or c['oxd_name']).lower())
    return jsonify({'candidates': candidates, 'total': len(candidates)})


@oxidized_bp.post('/import_apply')
@login_required
@admin_required
def import_apply():
    """
    Apply selected candidates from Oxidized preview.
    Logic:
      - New (no dup_ip, no dup_name): add if mode includes 'add'
      - dup_name + ip_changed: update IP if mode includes 'update'
      - name_mismatch (same IP, different name): update name from hostname if mode includes 'update'
      - dup_ip + dup_name (same OLT, nothing changed): skip
    Body: {candidates: [...], mode: 'add_new'|'update'|'add_or_update'}
    """
    d          = request.json or {}
    candidates = d.get('candidates', [])
    mode       = d.get('mode', 'add_or_update')

    with settings_write_lock():
        s    = load_settings()
        olts = s.get('olts', [])
        by_name = {o['name'].strip(): i for i, o in enumerate(olts)}
        by_ip   = {o['host'].strip(): i for i, o in enumerate(olts) if o.get('host')}

        added = updated = skipped = 0

        for c in candidates:
            hostname = (c.get('hostname') or c.get('oxd_name', '')).strip()
            ip       = c.get('host', '').strip()
            if not hostname or not ip:
                skipped += 1
                continue

            dup_ip        = ip in by_ip
            dup_name      = hostname in by_name
            name_mismatch = c.get('name_mismatch', False)
            ip_changed    = c.get('ip_changed', False)

            if dup_name and dup_ip and not name_mismatch and not ip_changed:
                # Check if oxd_name needs to be added to aliases
                oxd_name = c.get('oxd_name', '')
                if oxd_name and c.get('alias_missing') and mode in ('update', 'add_or_update'):
                    idx = by_name[hostname]
                    aliases = olts[idx].get('aliases', [])
                    if oxd_name not in aliases and oxd_name != olts[idx]['name']:
                        aliases.append(oxd_name)
                        olts[idx]['aliases'] = aliases
                        updated += 1
                        continue
                skipped += 1
                continue

            if dup_name and ip_changed and mode in ('update', 'add_or_update'):
                # Update IP for existing OLT
                idx = by_name[hostname]
                old_ip = olts[idx]['host']
                olts[idx]['host'] = ip
                if old_ip in by_ip:
                    del by_ip[old_ip]
                by_ip[ip] = idx
                updated += 1
                continue

            if name_mismatch and mode in ('update', 'add_or_update'):
                # Update name from Oxidized hostname, keep old name + oxd_name as aliases
                idx = by_ip[ip]
                old_name = olts[idx]['name']
                olts[idx]['name'] = hostname
                aliases = olts[idx].get('aliases', [])
                if old_name and old_name not in aliases:
                    aliases.append(old_name)
                oxd_name = c.get('oxd_name', '')
                if oxd_name and oxd_name not in aliases and oxd_name != hostname:
                    aliases.append(oxd_name)
                olts[idx]['aliases'] = aliases
                del by_name[old_name]
                by_name[hostname] = idx
                updated += 1
                continue

            if not dup_ip and not dup_name and mode in ('add_new', 'add_or_update'):
                oxd_name = c.get('oxd_name', '')
                aliases  = [oxd_name] if oxd_name and oxd_name != hostname else []
                olts.append({
                    'name':      hostname,
                    'host':      ip,
                    'vendor':    _vendor_from_oxd_model(c.get('model', '')),
                    'aliases':   aliases,
                    'username':  '',
                    'password':  '',
                    'community': '',
                })
                idx = len(olts) - 1
                by_name[hostname] = idx
                by_ip[ip]         = idx
                added += 1
            else:
                skipped += 1

        save_setting_key('olts', olts)
        invalidate_settings_cache()

    return jsonify({
        'ok': True,
        'added': added, 'updated': updated, 'skipped': skipped,
    })


@oxidized_bp.post('/sync_ips')
@login_required
@admin_required
def sync_ips_from_oxidized():
    """Update OLT IPs in settings from Oxidized /nodes.json."""
    settings = load_settings()
    url   = settings.get('oxidized', {}).get('url', '').rstrip('/')
    if not url:
        return jsonify({'error': 'Oxidized URL не настроен'}), 400
    try:
        nodes_r = _oxidized_get(url, '/nodes.json', 30)
        nodes   = nodes_r.json()
    except Exception as e:
        return jsonify({'error': f'Ошибка подключения к Oxidized: {e}'}), 500

    # Build oxd_name→{hostname,ip} from DB
    from db import fetchall as _fall
    with db_conn() as _db:
        node_rows = _fall(_db, 'SELECT oxd_name, hostname, ip FROM oxidized_node_names')
    node_info = {r['oxd_name']: {'hostname': r['hostname'], 'ip': r['ip']} for r in node_rows}

    # Also use fresh IP from nodes.json
    for node in nodes:
        n = node.get('name','').strip()
        i = node.get('ip','').strip()
        if n and i:
            node_info.setdefault(n, {})['ip'] = i

    olts    = settings.get('olts', [])
    # Build alias map too
    alias_map = {}
    for idx, o in enumerate(olts):
        for a in (o.get('aliases') or []):
            alias_map[a.strip()] = idx
    updated = []
    skipped = []

    for olt in olts:
        olt_name = olt.get('name', '')
        new_ip   = None
        for oxd_name, info in node_info.items():
            hostname = info.get('hostname','').strip()
            node_ip  = info.get('ip','').strip()
            if not node_ip:
                continue
            # Match by hostname (exact) or oxd_name in aliases
            if (hostname and _nn(hostname) == _nn(olt_name)) or \
               _nn(oxd_name) in [_nn(a) for a in (olt.get('aliases') or [])] or \
               _nn(oxd_name) == _nn(olt_name):
                new_ip = node_ip
                break
        if not new_ip:
            skipped.append(olt_name)
            continue
        old_ip = olt.get('host','').strip()
        if old_ip != new_ip:
            olt['host'] = new_ip
            updated.append({'name': olt_name, 'old_ip': old_ip, 'new_ip': new_ip})

    if updated:
        with settings_write_lock():
            save_setting_key('olts', settings['olts'])
            invalidate_settings_cache()
        if not flask_owns_olt_connections():
            try:
                from olt_rpc.adapter import OltReadOnlyRpcAdapter
                OltReadOnlyRpcAdapter(timeout=30.0).monitor_reconcile_pools()
            except Exception:
                log.exception("Oxidized IP update: service pool reconciliation failed")
                return jsonify({
                    'error': 'OLT service unavailable; settings were saved',
                    'settings_saved': True,
                    'updated': updated,
                }), 503
        else:
            from connection_manager import cm
            for u in updated:
                cm.reset_olt_pool(u['old_ip'])

    return jsonify({'updated': updated, 'skipped': len(skipped),
                    'total_oxd': len(node_info), 'total_olts': len(olts)})


@oxidized_bp.get('/status')
@login_required
def status():
    """Return cache stats, last sync times, and per-OLT ONU counts."""
    try:
        from config import DB_PATH, DB_TYPE
        with db_conn() as db:
            total = fetchall(db, 'SELECT COUNT(*) AS n FROM oxidized_cache')[0]['n']
            olts  = fetchall(db, 'SELECT COUNT(DISTINCT olt_name) AS n FROM oxidized_cache')[0]['n']
            dups  = fetchall(db,
                'SELECT COUNT(*) AS n FROM ('
                '  SELECT sn FROM oxidized_cache GROUP BY sn HAVING COUNT(DISTINCT olt_name)>1'
                ') AS dup_sns')[0]['n']
            syncs = fetchall(db,
                'SELECT olt_name, synced_at FROM oxidized_sync ORDER BY synced_at DESC LIMIT 50')
            olt_counts = fetchall(db,
                'SELECT olt_name, COUNT(*) AS cnt FROM oxidized_cache '
                'GROUP BY olt_name ORDER BY olt_name')
        return jsonify({
            'total_onus': total, 'total_olts': olts, 'duplicates': dups,
            'last_syncs':  [dict(r) for r in syncs],
            'olt_counts':  [dict(r) for r in olt_counts],
            'db_type': DB_TYPE,
            'db_path': DB_PATH if DB_TYPE == 'sqlite' else None,
        })
    except Exception as e:
        return jsonify({'error': str(e)}), 500
