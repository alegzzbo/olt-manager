"""
OLT service profile parsing and DB cache.
Extracted to avoid circular imports between routes/oxidized.py and routes/reg.py.
"""
import re as _re
import time as _time
import logging
from timeutil import utcnow

log = logging.getLogger(__name__)


def _norm_name(s: str) -> str:
    """Normalize OLT / Oxidized node name for matching."""
    return (s or '').strip().lower().replace('_', '-').replace(' ', '-')


def parse_oxd_profiles(raw: str) -> dict:
    """
    Parse onu-profile blocks from OLT config (Oxidized format).
    Returns {profile_name: {'vlan': str}}
    Matches C320/C300 blocks first:
      onu-profile gpon remote <name>
        ...
      !
    Otherwise parses C620 'onu-profile gpon service <name> ... $' and 'onu-type <name> gpon'.
    """
    profiles = {}
    block_re = _re.compile(
        r'^[ \t]*onu-profile\s+gpon\s+remote\s+(\S+)[^\n]*\n(.*?)^[ \t]*![ \t]*$',
        _re.MULTILINE | _re.DOTALL
    )
    vlan_patterns = [
        r'def-vlan\s+(\d+)',
        r'service\s+\S+\s+gemport\s+\d+\s+vlan\s+(\d+)',
        r'service\s+\S+\s+gemport\s+\d+\s+\S+\s+\S+\s+vlan\s+(\d+)',
        r'vlan-filter\s+ethuni\s+\S+\s+pri\s+\d+\s+vlan\s+(\d+)',
        r'\bvlan\s+(\d{2,4})\b',
    ]
    for m in block_re.finditer(raw):
        name  = m.group(1).strip()
        block = m.group(2)
        vlan  = ''
        for pat in vlan_patterns:
            vm = _re.search(pat, block, _re.I)
            if vm:
                v = int(vm.group(1))
                if 1 <= v <= 4094:
                    vlan = str(v)
                    break
        profiles[name] = {'vlan': vlan}
    if profiles:
        return profiles

    # ZTE C620: '  onu-profile gpon service <name>' ... '  $'
    # (service profile name == ONU 'type' on that platform; no VLAN inside)
    for m in _re.finditer(
            r'^[ \t]*onu-profile\s+gpon\s+service\s+(\S+)[^\n]*\n.*?^[ \t]*\$[ \t]*$',
            raw, _re.MULTILINE | _re.DOTALL):
        profiles[m.group(1).strip()] = {'vlan': ''}
    # ZTE C620 'onu-type <name> gpon' — factory/custom ONU types. They do NOT always have a
    # same-named service profile, so they are stored with the '@type' marker (see
    # load_profiles_from_db: kind='type') and must never be used for 'bind-onu … profile service'.
    # Only collect onu-type on C620 configs so C320 configs without remote profiles stay clean.
    if profiles or _re.search(r'(?:^[ \t]*\$[ \t]*$|\bgpon_olt-)', raw, _re.MULTILINE):
        for m in _re.finditer(r'^[ \t]*onu-type\s+(\S+)\s+gpon\b', raw, _re.MULTILINE):
            profiles.setdefault(m.group(1).strip(), {'vlan': '@type'})
    return profiles


def save_profiles_to_db(olt_name: str, profiles: dict) -> None:
    from db import get_db, execute
    # Resolve to canonical app name if possible (Oxidized may use different node name)
    canonical = _resolve_canonical_name(olt_name)
    now = utcnow().isoformat(sep=' ', timespec='seconds')
    db = get_db()
    try:
        execute(db, 'DELETE FROM olt_profiles WHERE olt_name=?', (canonical,))
        for name, data in profiles.items():
            execute(db,
                'INSERT INTO olt_profiles (olt_name, name, vlan, updated_at) VALUES (?,?,?,?)',
                (canonical, name, data.get('vlan', ''), now))
        db.commit()
    finally:
        db.close()


def _resolve_canonical_name(olt_name: str) -> str:
    """
    Resolve Oxidized node name to canonical app OLT name.
    Tries exact match first, then matches by oxd_name, aliases or normalized name.
    """
    try:
        from db import load_settings
        s = load_settings()
        nn = _norm_name(olt_name)
        for olt in s.get('olts', []):
            n = olt.get('name', '')
            aliases = olt.get('aliases') or []
            if isinstance(aliases, str):
                aliases = [a.strip() for a in aliases.split(',') if a.strip()]
            if n == olt_name or olt_name in aliases or olt_name == olt.get('oxd_name', ''):
                return n
            if n.lower() == olt_name.lower() or _norm_name(n) == nn:
                return n
            if any(_norm_name(a) == nn for a in aliases):
                return n
    except Exception:
        pass
    return olt_name  # fallback: use as-is


def load_profiles_from_db(olt_name: str) -> dict | None:
    """Load from DB. Tries canonical name and Oxidized node name variants."""
    from db import get_db, fetchall
    db = get_db()
    try:
        names_to_try = _get_name_variants(olt_name)
        rows = []
        matched_name = None
        for n in names_to_try:
            rows = fetchall(db,
                'SELECT name, vlan, updated_at FROM olt_profiles WHERE olt_name=?', (n,))
            if rows:
                matched_name = n
                break
        if not rows:
            return None
        log.info(f'load_profiles_from_db: {olt_name!r} → matched {matched_name!r}, profiles={[r["name"] for r in rows]}')
        # No TTL: cache is replaced by Oxidized sync whenever OLT config changes.
        out = {}
        for r in rows:
            v = r['vlan'] or ''
            is_type = v.startswith('@')          # C620 onu-type without service profile
            out[r['name']] = {'vlan': '' if is_type else v,
                              'kind': 'type' if is_type else 'service'}
        return out
    finally:
        db.close()


def _get_name_variants(olt_name: str) -> list:
    """Generate all possible name variants for an OLT (including Oxidized node name)."""
    variants = []

    def _add(v):
        if v and v not in variants:
            variants.append(v)

    _add(olt_name)
    matched_host = ''
    nn = _norm_name(olt_name)
    try:
        from db import load_settings
        s = load_settings()
        for olt in s.get('olts', []):
            n = olt.get('name', '')
            al = olt.get('aliases') or []
            if isinstance(al, str):
                al = [a.strip() for a in al.split(',') if a.strip()]
            if _norm_name(n) == nn or any(_norm_name(a) == nn for a in al) or _norm_name(olt.get('oxd_name', '')) == nn:
                _add(n)
                _add(olt.get('oxd_name', ''))
                for a in al:
                    _add(a)
                matched_host = (olt.get('host') or '').strip()
                break
    except Exception:
        pass
    try:
        from db import get_db, fetchall
        db = get_db()
        try:
            rows = fetchall(db, 'SELECT oxd_name, hostname, ip FROM oxidized_node_names')
        finally:
            db.close()
        for r in rows:
            on = (r.get('oxd_name') or '').strip()
            hn = (r.get('hostname') or '').strip()
            ip = (r.get('ip') or '').strip()
            if (hn and _norm_name(hn) == nn) or (matched_host and ip == matched_host) or _norm_name(on) == nn:
                _add(on)
                _add(hn)
    except Exception:
        pass
    _add(_norm_name(olt_name))
    return variants


def usable_profile_names(oxd: dict, is_c620: bool) -> list[str]:
    """Return usable profile names for the platform (exclude '@type' rows on non-C620)."""
    if not oxd:
        return []
    if is_c620:
        return sorted(oxd.keys())
    return sorted(k for k, v in oxd.items() if (v or {}).get('kind', 'service') != 'type')


def get_profiles_cached(olt_name: str) -> dict:
    """
    DB first → Oxidized HTTP refresh (when stale) → empty.
    Only uses Oxidized if OLT is confirmed in Oxidized DB cache.
    Falls back to empty (caller uses telnet) if not found.
    """
    in_oxd = _olt_in_oxidized(olt_name)
    log.info(f'get_profiles_cached: {olt_name!r} in_oxidized={in_oxd}')
    if not in_oxd:
        return {}

    try:
        from olt_driver import get_olt_config
        is_c620 = (get_olt_config(olt_name).get('vendor') == 'zte_c620')
    except Exception:
        is_c620 = False

    cached = load_profiles_from_db(olt_name)
    if cached is not None:
        # Non-C620 DB rows with '@type' came from the old parser matching onu-type before remote profiles.
        if is_c620 or not any(v.get('kind') == 'type' for v in cached.values()):
            return cached
        log.info(f'get_profiles_cached: {olt_name!r} has @type rows for non-C620, refreshing from Oxidized')

    # Bootstrap / refresh once directly from Oxidized
    try:
        raw = _fetch_oxd_config(olt_name)
        if not raw:
            return {}
        profiles = parse_oxd_profiles(raw)
        if profiles:
            save_profiles_to_db(olt_name, profiles)
            return {k: {'vlan': v.get('vlan', ''), 'kind': 'type' if str(v.get('vlan', '')).startswith('@') else 'service'}
                    for k, v in profiles.items()}
        return {}
    except Exception as e:
        log.warning(f'get_profiles_cached bootstrap {olt_name}: {e}')
        return {}


def _olt_in_oxidized(olt_name: str) -> bool:
    """Check if OLT has profiles in DB (populated by Oxidized auto-sync).
    No HTTP request — just DB lookup."""
    try:
        from db import get_db, fetchone
        db = get_db()
        try:
            for name in _get_name_variants(olt_name):
                if fetchone(db, 'SELECT 1 FROM olt_profiles WHERE olt_name=? LIMIT 1', (name,)):
                    return True
        finally:
            db.close()
    except Exception:
        pass
    return False


_oxd_nodes_cache: dict = {}    # oxd_url -> (ts, list_of_nodes)
_OXD_NODES_TTL = 300.0


def _oxd_get_nodes(oxd_url: str, headers: dict) -> list:
    """Fetch and briefly cache /nodes.json to resolve Oxidized node name and group."""
    import json as _json
    import urllib.request as _ur
    from urlguard import safe_urlopen
    hit = _oxd_nodes_cache.get(oxd_url)
    if hit and _time.monotonic() - hit[0] < _OXD_NODES_TTL:
        return hit[1]
    try:
        req = _ur.Request(f'{oxd_url}/nodes.json', headers=headers)
        with safe_urlopen(req, timeout=5) as resp:
            nodes = _json.loads(resp.read().decode('utf-8', errors='replace'))
        if isinstance(nodes, list):
            _oxd_nodes_cache[oxd_url] = (_time.monotonic(), nodes)
            return nodes
    except Exception as e:
        log.debug(f'_oxd_get_nodes {oxd_url}: {e!r}')
    return []


def _fetch_oxd_config(olt_name: str) -> str:
    """Fetch raw config from Oxidized, resolving node group, alias and oxidized_node_names."""
    from db import load_settings
    from olt_driver import get_olt_config
    import urllib.parse as _up
    import urllib.request as _ur
    from urlguard import safe_urlopen
    s = load_settings()
    _ox = s.get('oxidized') or {}
    oxd_url   = (_ox.get('url') or s.get('oxidized_url', '')).rstrip('/')
    oxd_token = _ox.get('token') or s.get('oxidized_token', '')
    if not oxd_url:
        return ''
    try:
        cfg = get_olt_config(olt_name)
    except Exception:
        cfg = {'name': olt_name, 'host': '', 'aliases': [], 'oxd_name': ''}
    headers = {'Authorization': f'Token {oxd_token}'} if oxd_token else {}
    host_ip = (cfg.get('host') or '').strip()

    candidates = []
    for c in ([cfg.get('oxd_name')] + _get_name_variants(olt_name) + [cfg.get('name')]):
        if c and c not in candidates:
            candidates.append(c)
    cand_norms = {_norm_name(c) for c in candidates if c}

    def _try_path(path: str) -> str:
        try:
            req = _ur.Request(f'{oxd_url}{path}', headers=headers)
            with safe_urlopen(req, timeout=10) as resp:
                text = resp.read().decode('utf-8', errors='replace')
            if text.strip() and '<html' not in text.lower():
                return text
        except Exception as e:
            log.debug(f'_fetch_oxd_config {path}: {e!r}')
        return ''

    nodes = _oxd_get_nodes(oxd_url, headers)
    if nodes:
        matched = next(
            (n for n in nodes if _norm_name(n.get('name', '')) in cand_norms),
            None,
        ) or (next((n for n in nodes if host_ip and (n.get('ip') or '').strip() == host_ip), None))
        if matched and matched.get('name'):
            n_name = matched['name']
            n_grp = (matched.get('group') or '').strip()
            paths = ([f'/node/fetch/{_up.quote(n_grp, safe="")}/{_up.quote(n_name, safe="")}']
                     if n_grp else []) + [f'/node/fetch/{_up.quote(n_name, safe="")}']
            for path in paths:
                text = _try_path(path)
                if text:
                    return text

    for cand in candidates:
        text = _try_path(f'/node/fetch/{_up.quote(cand, safe="")}')
        if text:
            return text
    return ''


_RE_ONU_IFACE = _re.compile(r'^gpon-onu_\d+/(\d+)/(\d+):(\d+)$')


def get_cached_sn_map(olt_name: str) -> dict:
    """Oxidized cache -> {(slot, port, lead): SN}. Empty dict if OLT not cached."""
    from db import get_db, fetchall
    db = get_db()
    try:
        for n in _get_name_variants(olt_name):
            rows = fetchall(db, 'SELECT onu_iface, sn FROM oxidized_cache WHERE olt_name=?', (n,))
            if rows:
                res = {}
                for r in rows:
                    m = _RE_ONU_IFACE.match(r['onu_iface'] or '')
                    if m:
                        res[(int(m.group(1)), int(m.group(2)), int(m.group(3)))] = r['sn']
                return res
        return {}
    finally:
        db.close()


def get_cached_type_map(olt_name: str) -> dict:
    """Oxidized cache -> {(slot, port, lead): onu_type}. Empty dict if OLT not cached."""
    from db import get_db, fetchall
    db = get_db()
    try:
        for n in _get_name_variants(olt_name):
            rows = fetchall(db, 'SELECT onu_iface, onu_type FROM oxidized_cache WHERE olt_name=?', (n,))
            if rows:
                res = {}
                for r in rows:
                    m = _RE_ONU_IFACE.match(r['onu_iface'] or '')
                    if m and r['onu_type']:
                        res[(int(m.group(1)), int(m.group(2)), int(m.group(3)))] = r['onu_type']
                return res
        return {}
    finally:
        db.close()


def parse_onu_types(raw: str) -> list:
    """
    ZTE C620 'show onu-type' → list of GPON ONU type names:
        ONU type name:          1ETH-bridge
        PON type:               gpon
    EPON (and other PON types) are dropped.
    """
    import re as _r
    res, cur = [], None
    for line in (raw or '').splitlines():
        m = _r.match(r'\s*ONU type name\s*:\s*(\S+)', line, _r.I)
        if m:
            cur = m.group(1)
            continue
        m = _r.match(r'\s*PON type\s*:\s*(\S+)', line, _r.I)
        if m and cur:
            if m.group(1).lower() == 'gpon' and cur not in res:
                res.append(cur)
            cur = None
    return res


# ─── VLAN ПО ИМЕНИ (ZTE C620: «vlan 1415 / name PPPOE / $») ──────────────────
_RE_VLAN_HDR  = _re.compile(r'^vlan\s+(\d{1,4})\s*$', _re.I)
_RE_VLAN_NAME = _re.compile(r'^\s+name\s+(\S+)\s*$', _re.I)
_RE_VLAN_ROW  = _re.compile(r'^\s*(\d{1,4})\s+(\S+)')
_VLAN_ROW_SKIP = {'static', 'dynamic', 'active', 'inactive', 'enable', 'disable', 'tagged', 'untagged'}
_vlan_cache: dict = {}          # (olt, name) -> (ts, ttl, (vlan, source))
_VLAN_TTL_OK, _VLAN_TTL_MISS = 600, 60


def parse_vlan_names(raw: str) -> dict:
    """{vlan_id: name} из конфига: блок 'vlan N' + более глубокий отступ 'name X'.
    Строка '$', '!' или любая строка с тем же/меньшим отступом закрывает блок."""
    out: dict = {}
    cur = None
    cur_indent = -1
    for line in (raw or '').splitlines():
        line = line.rstrip('\r')
        stripped = line.strip()
        if not stripped:
            continue
        indent = len(line) - len(line.lstrip())
        if stripped in ('!', '$') or (cur is not None and indent <= cur_indent):
            cur = None
            cur_indent = -1
        if cur is None:
            m = _RE_VLAN_HDR.match(stripped)
            if m:
                cur = int(m.group(1))
                cur_indent = indent
            continue
        m = _RE_VLAN_NAME.match(line)
        if m:
            out.setdefault(cur, m.group(1))
    return out


def find_vlan_by_name(raw: str, wanted: str) -> list:
    """Отсортированные id VLAN с именем wanted (без учёта регистра).
    Если блоков конфига нет — пробуем табличный вывод «1415  PPPOE ...»."""
    w = (wanted or '').strip().lower()
    if not w:
        return []
    names = parse_vlan_names(raw)
    if not names:
        for line in (raw or '').splitlines():
            m = _RE_VLAN_ROW.match(line)
            if not m:
                continue
            vid = int(m.group(1))
            if not (1 <= vid <= 4094):
                continue
            tokens = line.split()[1:]
            picked = next((t for t in tokens if t.lower() == w), None)
            if picked is None:
                picked = next((t for t in tokens if t.lower() not in _VLAN_ROW_SKIP), m.group(2))
            names.setdefault(vid, picked)
    return sorted(v for v, n in names.items() if n.lower() == w)


def vlan_by_name(olt_name: str, wanted: str = 'PPPOE', telnet_cmd: str | tuple | list = '') -> tuple:
    """(vlan, source). Oxidized-конфиг (без нагрузки на OLT) → telnet_cmd (строка или список).
    Результат кэшируется: успех 10 мин, неудача 1 мин."""
    key = (olt_name, (wanted or '').lower())
    hit = _vlan_cache.get(key)
    if hit and _time.monotonic() - hit[0] < hit[1]:
        return hit[2]
    res = ('', '')
    try:
        raw = _fetch_oxd_config(olt_name)      # '' если Oxidized не настроен
        names = parse_vlan_names(raw)
        ids = find_vlan_by_name(raw, wanted)
        log.info(f'vlan_by_name {olt_name}: oxidized config {len(raw)} bytes, '
                 f'vlans parsed={len(names)}, {wanted!r} -> {ids}')
        if ids:
            res = (str(ids[0]), 'oxidized')
            if len(ids) > 1:
                log.warning(f'vlan_by_name {olt_name}: several VLANs named {wanted!r}: {ids}, using {ids[0]}')
    except Exception as e:
        log.warning(f'vlan_by_name {olt_name}: oxidized: {e!r}')
    cmds = [telnet_cmd] if isinstance(telnet_cmd, str) else list(telnet_cmd or ())
    cmds = [c.strip() for c in cmds if c and c.strip()]
    if not res[0] and cmds:
        try:
            from olt_driver import olt_run, get_olt_config
            cfg = get_olt_config(olt_name)
            for tcmd in cmds:
                outs = olt_run(olt_name, [(tcmd, cfg['prompt'])], 20)
                raw = outs[0] if outs else ''
                ids = find_vlan_by_name(raw, wanted)
                if ids:
                    res = (str(ids[0]), 'telnet')
                    if len(ids) > 1:
                        log.warning(f'vlan_by_name {olt_name}: several VLANs named {wanted!r}: {ids}, using {ids[0]}')
                    break
                log.info(f'vlan_by_name {olt_name}: {wanted!r} not found via {tcmd!r}; head={raw[:200]!r}')
        except Exception as e:
            log.warning(f'vlan_by_name {olt_name}: telnet: {e}')
    _vlan_cache[key] = (_time.monotonic(), _VLAN_TTL_OK if res[0] else _VLAN_TTL_MISS, res)
    return res
