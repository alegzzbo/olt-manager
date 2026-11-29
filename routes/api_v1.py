"""
Public REST API v1 — /api/v1/
Auth: session cookie (browser) OR X-API-Key header (external integrations).

API key management:
  GET  /api/v1/keys          — list keys (admin session only)
  POST /api/v1/keys          — create key (admin session only)
  DELETE /api/v1/keys/<key>  — revoke key (admin session only)

Key format: 40-char hex (160-bit random).
Keys stored in settings.json api_keys list (plaintext — treat file as secret).
Each key has: key, name, role ('admin'|'user'), created_at, enabled.
"""
import datetime
import re
import secrets

from flask import Blueprint, jsonify, request, session, g
from functools import wraps

from connection_manager import cm
from db import load_settings, save_settings, get_db
from parsers import enrich_session, parse_signals
from validators import safe_bras_interface, safe_bras_name

api_v1 = Blueprint('api_v1', __name__, url_prefix='/api/v1')

_RE_ONU = re.compile(r'gpon-onu_(\d+/\d+/\d+):(\d+)')


# ─── ENVELOPE ─────────────────────────────────────────────────────────────────

def ok(data=None, **extra):
    r = {'ok': True}
    if data is not None:
        r['data'] = data
    r.update(extra)
    return jsonify(r)


def err(msg: str, code: int = 400):
    return jsonify({'ok': False, 'error': msg}), code


def _safe_err(e: Exception, code: int = 500) -> tuple:
    """Log full error, return generic message to client."""
    import logging, os, traceback
    from connection_manager import OltUnreachable
    if isinstance(e, OltUnreachable):
        return err(str(e), 503)
    logging.getLogger(__name__).warning(f'API error: {e}\n{traceback.format_exc()}')
    detail = str(e) if os.environ.get('OLT_DEBUG') else 'Internal server error'
    return err(detail, code)


def _check_olt_error(raw: str) -> str | None:
    """Return error message if OLT returned an error, else None."""
    if not raw:
        return 'No response from OLT'
    err_patterns = ('%Error', 'Invalid input', 'Error:', 'not found', 'No such')
    for pat in err_patterns:
        if pat.lower() in raw.lower():
            # Extract error line
            for line in raw.splitlines():
                if pat.lower() in line.lower():
                    return line.strip()
    return None


# ─── AUTH — session OR API key ────────────────────────────────────────────────

def _resolve_api_key(key: str) -> dict | None:
    """Return key record if valid and enabled, else None.
    Uses hmac.compare_digest to prevent timing attacks."""
    import hmac
    for k in load_settings().get('api_keys', []):
        if k.get('enabled', True) and hmac.compare_digest(k['key'], key):
            return k
    return None


def api_required(f):
    """
    Accept either:
      - Flask session (browser login)
      - X-API-Key header (external client)
    Sets g.api_role to the effective role.
    """
    @wraps(f)
    def decorated(*args, **kwargs):
        # 1. API key header
        key = request.headers.get('X-API-Key', '').strip()
        if key:
            rec = _resolve_api_key(key)
            if not rec:
                return err('Invalid or disabled API key', 401)
            g.api_role = rec.get('role', 'user')
            g.api_user = f"apikey:{rec.get('name', key[:8])}"
            return f(*args, **kwargs)

        # 2. Session cookie
        if 'user' in session:
            from db import load_users
            u = load_users().get(session['user'], {})
            g.api_role = u.get('role', 'user')
            g.api_user = session['user']
            return f(*args, **kwargs)

        return err('Unauthorized — provide X-API-Key header or login first', 401)
    return decorated


def api_admin_required(f):
    """Require admin role (via key or session)."""
    @wraps(f)
    @api_required
    def decorated(*args, **kwargs):
        if getattr(g, 'api_role', 'user') != 'admin':
            return err('Forbidden — admin role required', 403)
        return f(*args, **kwargs)
    return decorated


# ─── KEY MANAGEMENT (session-only, admin) ─────────────────────────────────────

def _session_admin_required(f):
    """Only browser admins can manage keys — API keys cannot bootstrap themselves."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user' not in session:
            return err('Login required', 401)
        from db import load_users
        u = load_users().get(session['user'], {})
        if u.get('role') != 'admin':
            return err('Admin role required', 403)
        return f(*args, **kwargs)
    return decorated


@api_v1.get('/keys')
@_session_admin_required
def list_keys():
    """List all API keys (key value masked to first 8 chars)."""
    try:
        keys = load_settings().get('api_keys', [])
        masked = [{**k, 'key': k['key'][:8] + '…'} for k in keys]
        return ok(data=masked)
    except Exception as e:
        return _safe_err(e)


@api_v1.post('/keys')
@_session_admin_required
def create_key():
    """
    Create a new API key.
    Body: {name, role: 'user'|'admin'}
    Returns the full key — store it, it won't be shown again.
    """
    d = request.json or {}
    name = d.get('name', '').strip()
    role = d.get('role', 'user')
    if not name:
        return err('name is required')
    if role not in ('user', 'admin'):
        return err('role must be user or admin')

    new_key = secrets.token_hex(20)  # 40-char hex
    record = {
        'key':        new_key,
        'name':       name,
        'role':       role,
        'created_at': datetime.datetime.now().isoformat(sep=' ', timespec='seconds'),
        'enabled':    True,
    }
    try:
        s = load_settings()
        s.setdefault('api_keys', []).append(record)
        save_settings(s)
        return ok(data=record)  # full key returned only on creation
    except Exception as e:
        return _safe_err(e)


@api_v1.delete('/keys/<key_prefix>')
@_session_admin_required
def revoke_key(key_prefix):
    """
    Disable a key by its name or first-8-chars prefix.
    Body: {action: 'disable'|'delete'} — default 'disable'.
    """
    d     = request.json or {}
    action = d.get('action', 'disable')
    s     = load_settings()
    keys  = s.get('api_keys', [])
    found = False
    new_keys = []
    for k in keys:
        if k['name'] == key_prefix or k['key'].startswith(key_prefix):
            found = True
            if action == 'delete':
                continue           # drop from list
            k = {**k, 'enabled': False}
        new_keys.append(k)
    if not found:
        return err('Key not found', 404)
    try:
        s['api_keys'] = new_keys
        save_settings(s)
        return ok(action=action)
    except Exception as e:
        return _safe_err(e)


# ─── HELPERS ─────────────────────────────────────────────────────────────────

def _olt_cmd(olt_name, commands, timeout=30):
    s = load_settings()
    olt = next((o for o in s['olts'] if o['name'] == olt_name), None)
    if not olt:
        raise ValueError(f'OLT {olt_name!r} not found in settings')
    from olt_driver import olt_run
    return olt_run(olt_name, commands, timeout)


# ─── HEALTH ──────────────────────────────────────────────────────────────────

@api_v1.get('/health')
def v1_health():
    """Health check — no auth required."""
    return ok(data={
        'version': '1',
        'bras_connected': cm.bras_status(),
        'time': datetime.datetime.now().isoformat(),
    })


# ─── BRAS ─────────────────────────────────────────────────────────────────────

@api_v1.get('/bras/sessions')
@api_required
def v1_bras_sessions():
    """
    Search BRAS sessions.
    Query: q=<mac|username>
    """
    q = request.args.get('q', '').strip()
    if not q:
        return err('q parameter required')
    try:
        sessions, errors = cm.bras_search(q)
        olts_cfg = load_settings()['olts']
        for s in sessions:
            enrich_session(s, olts_cfg)
        return ok(data=sessions, errors=errors, count=len(sessions))
    except Exception as e:
        return _safe_err(e)


@api_v1.delete('/bras/sessions/<path:interface>')
@api_required
def v1_bras_clear(interface):
    """
    Clear a BRAS session.
    Body: {bras: "BRAS1"}
    """
    bras = (request.json or {}).get('bras')
    if not bras:
        return err('bras field required')
    try:
        bras = safe_bras_name(bras, load_settings())
        interface = safe_bras_interface(interface)
        out = cm.bras_cmd(bras, f'clear subscriber session identifier interface {interface}')
        return ok(result=out or '')
    except ValueError as e:
        return err(str(e))
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/bras/traffic')
@api_required
def v1_bras_traffic():
    """
    Traffic counters.
    Query: bras=BRAS1&interface=<iface>
    """
    bras      = request.args.get('bras')
    interface = request.args.get('interface')
    if not bras or not interface:
        return err('bras and interface params required')
    try:
        bras = safe_bras_name(bras, load_settings())
        interface = safe_bras_interface(interface)
        from parsers import parse_traffic
        out = cm.bras_cmd(bras, f'show interfaces {interface}', 60)
        if not out:
            return err('No response from BRAS', 502)
        return ok(data=parse_traffic(out))
    except ValueError as e:
        return err(str(e))
    except Exception as e:
        return _safe_err(e)


# ─── ONU ─────────────────────────────────────────────────────────────────────

@api_v1.get('/onu/<olt_name>/<path:onu_addr>')
@api_required
def v1_onu_get(olt_name, onu_addr):
    """Full ONU diagnostics."""
    if not _RE_ONU.match(onu_addr):
        return err(f'Invalid onu_addr: {onu_addr}')
    try:
        from olt_driver import get_olt_config, cmd as vcmd, olt_run
        from parsers import parse_onu_detail_info, parse_signals, parse_mac_table, _mac_vendor
        cfg = get_olt_config(olt_name)
        p   = cfg['prompt']
        outs = olt_run(olt_name, [
            (vcmd(cfg, 'detail_info', onu=onu_addr), p),
            (vcmd(cfg, 'signal',      onu=onu_addr), p),
            (vcmd(cfg, 'mac_table',   onu=onu_addr), p),
        ], 30)
        info, history = parse_onu_detail_info(outs[0] if outs else '')
        if info.get('_olt_error'):
            return err(f'OLT error: {info["_olt_error"]}', 404)
        signals       = parse_signals(outs[1] if len(outs) > 1 else '')
        macs          = [{**m, 'vendor': _mac_vendor(m['mac'])}
                         for m in parse_mac_table(outs[2] if len(outs) > 2 else '')]
        return ok(data={'olt': olt_name, 'onu': onu_addr,
                        'info': info, 'history': history,
                        'signals': signals, 'macs': macs})
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/onu/<olt_name>/<path:onu_addr>/signal')
@api_required
def v1_onu_signal(olt_name, onu_addr):
    """ONU optical signal — fast single poll."""
    if not _RE_ONU.match(onu_addr):
        return err(f'Invalid onu_addr: {onu_addr}')
    try:
        from olt_driver import get_olt_config, cmd as vcmd, olt_run
        cfg  = get_olt_config(olt_name)
        outs = olt_run(olt_name, [(vcmd(cfg, 'signal', onu=onu_addr), cfg['prompt'])], 15)
        sigs = parse_signals(outs[0] if outs else '')
        return ok(data={'signals': sigs, 'online': bool(sigs)})
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/onu/<olt_name>/<path:onu_addr>/action')
@api_required
def v1_onu_action(olt_name, onu_addr):
    """
    ONU action via query param.
    GET /onu/<olt>/<onu>/action?action=reboot
    GET /onu/<olt>/<onu>/action?action=flap&ports=1,2
    Actions: shutdown, enable, reset, reboot, delete, save, flap
    """
    action = request.args.get('action', '').strip()
    ports  = [p.strip() for p in request.args.get('ports', '').split(',') if p.strip()]
    if not action:
        return err('action query parameter required')
    from routes.diag import _build_action_cmds, _onu_parts
    from olt_driver import get_olt_config, olt_run
    _, onu_id, olt_port = _onu_parts(onu_addr)
    try:
        cfg  = get_olt_config(olt_name)
        cmds = _build_action_cmds(cfg, action, onu_addr, olt_port, onu_id, ports)
        if cmds is None:
            return err(f'Unknown action: {action}')
        outs = olt_run(olt_name, cmds, 30)
        return ok(result='\n'.join(o for o in outs if o))
    except Exception as e:
        return _safe_err(e)


@api_v1.post('/onu/<olt_name>/register')
@api_required
def v1_onu_register(olt_name):
    """Register a new ONU. Body: same as /api/reg/register."""
    from routes.reg import _build_reg_cmds
    from olt_driver import get_olt_config, olt_run
    d = request.json or {}
    for f in ('olt_port', 'sn', 'vlan'):
        if not d.get(f):
            return err(f'Field {f!r} is required')
    olt_port = d['olt_port'].strip()
    if not _RE_OLT_PORT.match(olt_port):
        return err(f'Invalid olt_port: {olt_port!r} (expected gpon-olt_X/X/X)')
    sn        = d['sn']
    vlan      = str(d['vlan'])
    lead      = int(d.get('lead', 1))
    port_num  = olt_port.split('_')[1]
    onu_iface = f'gpon-onu_{port_num}:{lead}'
    try:
        cfg  = get_olt_config(olt_name)
        if cfg['vendor'] == 'zte_c620':
            from routes.reg import _build_reg_cmds_c620
            onu_type = d.get('type', '1ETH-bridge')
            cmds = _build_reg_cmds_c620(cfg, olt_port, onu_iface, sn, onu_type, vlan, lead,
                                        d.get('service_profile', ''),
                                        d.get('eth_vlans', {}), d.get('gem_services', []),
                                        bool(d.get('replace', False)),
                                        d.get('description', ''),
                                        d.get('pon_mng_extra', ''), d.get('interface_extra', ''))
        else:
            onu_type = d.get('type', 'ZTE-F660')
            cmds = _build_reg_cmds(cfg, olt_port, onu_iface, sn, onu_type, vlan, lead,
                                    d.get('service_profile',''), d.get('bridge', False),
                                    d.get('eth_vlans', {}), d.get('gem_services', []),
                                    d.get('is_4port', False))
        outs = olt_run(olt_name, cmds, 90)
        return ok(data={'onu_iface': onu_iface,
                        'result': '\n'.join(o for o in outs if o)})
    except Exception as e:
        return _safe_err(e)


# ─── MIGRATIONS ──────────────────────────────────────────────────────────────

@api_v1.get('/migrations')
@api_required
def v1_migrations():
    """Migration log with filtering. Query: page, per_page, search, source_olt, target_olt."""
    try:
        from db import fetchall
        page   = max(1, int(request.args.get('page', 1)))
        per    = min(200, max(1, int(request.args.get('per_page', 50))))
        search = request.args.get('search', '')
        src    = request.args.get('source_olt', '')
        dst    = request.args.get('target_olt', '')
        where, params = [], []
        if search:
            where.append('(sn LIKE ? OR source_port LIKE ? OR target_port LIKE ? OR operator LIKE ?)')
            params += [f'%{search}%'] * 4
        if src: where.append('source_olt=?'); params.append(src)
        if dst: where.append('target_olt=?'); params.append(dst)
        ws    = ('WHERE ' + ' AND '.join(where)) if where else ''
        db    = get_db()
        total = fetchall(db, f'SELECT COUNT(*) AS n FROM migrations {ws}', params)[0]['n']
        rows  = fetchall(db,
            f'SELECT * FROM migrations {ws} ORDER BY timestamp DESC LIMIT ? OFFSET ?',
            params + [per, (page-1)*per])
        db.close()
        return ok(data=rows, total=total, page=page, per_page=per)
    except Exception as e:
        return _safe_err(e)


# ─── ADDITIONAL ONU ENDPOINTS ─────────────────────────────────────────────────

@api_v1.get('/onu/<olt_name>/search')
@api_required
def v1_onu_search(olt_name):
    """
    Search ONU by serial number.
    Query: sn=ZTEGXXXXXXXX
    Returns list of gpon-onu_X/X/X:Y addresses found.
    """
    sn = request.args.get('sn', '').strip()
    if not sn:
        return err('sn parameter required')
    try:
        from validators import safe_sn
        sn = safe_sn(sn)
    except ValueError as e:
        return err(str(e), 400)
    try:
        from olt_driver import get_olt_config, olt_run
        cfg  = get_olt_config(olt_name)
        outs = olt_run(olt_name, [(f'sh gpon onu by sn {sn}', cfg['prompt'])], 20)
        raw  = outs[0] if outs else ''
        found = list(dict.fromkeys(re.findall(r'gpon-onu_\d+/\d+/\d+:\d+', raw)))
        return ok(data={'sn': sn, 'found': found})
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/onu/<olt_name>/<path:onu_addr>/macs')
@api_required
def v1_onu_macs(olt_name, onu_addr):
    """ONU MAC table only."""
    if not _RE_ONU.match(onu_addr):
        return err(f'Invalid onu_addr: {onu_addr}')
    try:
        from olt_driver import get_olt_config, cmd as vcmd, olt_run
        from parsers import parse_mac_table, _mac_vendor
        cfg  = get_olt_config(olt_name)
        outs = olt_run(olt_name, [(vcmd(cfg, 'mac_table', onu=onu_addr), cfg['prompt'])], 20)
        macs = [{**m, 'vendor': _mac_vendor(m['mac'])}
                for m in parse_mac_table(outs[0] if outs else '')]
        return ok(data=macs)
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/onu/<olt_name>/<path:onu_addr>/eth')
@api_required
def v1_onu_eth(olt_name, onu_addr):
    """ONU Ethernet interface status."""
    if not _RE_ONU.match(onu_addr):
        return err(f'Invalid onu_addr: {onu_addr}')
    try:
        from olt_driver import get_olt_config, cmd as vcmd, olt_run
        from parsers import parse_eth_interfaces
        cfg  = get_olt_config(olt_name)
        outs = olt_run(olt_name, [(vcmd(cfg, 'eth_interfaces', onu=onu_addr), cfg['prompt'])], 15)
        return ok(data=parse_eth_interfaces(outs[0] if outs else ''))
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/olt/<olt_name>/unconfigured')
@api_required
def v1_olt_unconfigured(olt_name):
    """List unconfigured (unregistered) ONU on OLT."""
    try:
        from olt_driver import get_olt_config, cmd as vcmd, olt_run
        from parsers import parse_uncfg_onus
        cfg  = get_olt_config(olt_name)
        outs = olt_run(olt_name, [(vcmd(cfg, 'uncfg'), cfg['prompt'])], 30)
        return ok(data=parse_uncfg_onus(outs[0] if outs else ''))
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/olt/<olt_name>/profiles')
@api_required
def v1_olt_profiles(olt_name):
    """List available remote service profiles on OLT."""
    try:
        from olt_driver import get_olt_config, olt_run
        from routes.reg import _parse_profiles
        cfg  = get_olt_config(olt_name)
        outs = olt_run(olt_name,
                       [('show pon onu-profile gpon remote', cfg['prompt'])], 15)
        return ok(data=_parse_profiles(outs[0] if outs else ''))
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/onu/search')
@api_required
def v1_onu_search_global():
    """
    Search ONU by serial number in Oxidized cache (instant, no telnet).
    Query: sn=ZTEGXXXXXXXX  OR  sn=ZTEG*  (partial, trailing wildcard)
    Returns list of {olt, onu_addr, sn, olt_ip} found.
    """
    sn = request.args.get('sn', '').strip().upper()
    if not sn:
        return err('sn parameter required')
    try:
        from db import fetchall, get_db
        db = get_db()
        # Support trailing wildcard: ZTEG* → ZTEG%
        pattern = sn.replace('*', '%')
        if '%' in pattern:
            rows = fetchall(db,
                'SELECT olt_name, onu_iface, sn, olt_ip FROM oxidized_cache '
                'WHERE UPPER(sn) LIKE ? ORDER BY olt_name, onu_iface',
                (pattern,))
        else:
            rows = fetchall(db,
                'SELECT olt_name, onu_iface, sn, olt_ip FROM oxidized_cache '
                'WHERE UPPER(sn)=? ORDER BY olt_name, onu_iface',
                (sn,))
        found = []
        for r in rows:
            oxd_name = r['olt_name']
            # Resolve real OLT name from settings (search by name/alias)
            real_name = oxd_name
            try:
                from olt_driver import get_olt_config
                cfg = get_olt_config(oxd_name)
                real_name = cfg['name']
            except Exception:
                pass
            found.append({'olt': real_name, 'onu_addr': r['onu_iface'],
                          'sn': r['sn'], 'olt_ip': r.get('olt_ip', '')})
        return ok(data={'sn': sn, 'found': found, 'count': len(found)})
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/onu/info')
@api_required
def v1_onu_info_query():
    """
    Full ONU diagnostics via query params (avoids URL encoding issues).
    Query: olt=olt-name&onu=gpon-onu_1/1/13:116
    """
    olt_name = request.args.get('olt', '').strip()
    onu_addr = request.args.get('onu', '').strip()
    if not olt_name or not onu_addr:
        return err('olt and onu parameters required')
    if not _RE_ONU.match(onu_addr):
        return err(f'Invalid onu: {onu_addr}')
    try:
        from olt_driver import get_olt_config, cmd as vcmd, olt_run
        from parsers import parse_onu_detail_info, parse_signals, parse_mac_table, _mac_vendor
        cfg  = get_olt_config(olt_name)
        p    = cfg['prompt']
        outs = olt_run(olt_name, [
            (vcmd(cfg, 'detail_info', onu=onu_addr), p),
            (vcmd(cfg, 'signal',      onu=onu_addr), p),
            (vcmd(cfg, 'mac_table',   onu=onu_addr), p),
        ], 30)
        info, history = parse_onu_detail_info(outs[0] if outs else '')
        if info.get('_olt_error'):
            return err(f'OLT error: {info["_olt_error"]}', 404)
        signals       = parse_signals(outs[1] if len(outs) > 1 else '')
        macs          = [{**m, 'vendor': _mac_vendor(m['mac'])}
                         for m in parse_mac_table(outs[2] if len(outs) > 2 else '')]
        return ok(data={'olt': olt_name, 'onu': onu_addr,
                        'info': info, 'history': history,
                        'signals': signals, 'macs': macs})
    except Exception as e:
        return _safe_err(e)


# ─── PORT endpoints ────────────────────────────────────────────────────────────

_RE_OLT_PORT = re.compile(r'^gpon-olt_\d+/\d+/\d+$')


def _validate_olt_port(port: str):
    """Validate gpon-olt_X/X/X format. Returns (port, None) or (None, error_response)."""
    p = port.strip()
    if not _RE_OLT_PORT.match(p):
        return None, err(f'Invalid olt_port: {p!r} (expected gpon-olt_X/X/X)')
    return p, None


@api_v1.get('/port/<olt_name>/signals')
@api_required
def v1_port_signals(olt_name):
    """
    ONU RX/TX signals on a GPON port via SNMP.
    Query: port=gpon-olt_1/1/1
    Returns list of {onu_addr, onu_rx, onu_tx, olt_rx, olt_tx, atten_dn, atten_up}.
    """
    olt_port, ersp = _validate_olt_port(request.args.get('port', ''))
    if ersp:
        return ersp
    try:
        from olt_driver import get_olt_config
        from snmp import snmp_port_signals_sync
        cfg       = get_olt_config(olt_name)
        community = cfg.get('community', '')
        if not community:
            return err('SNMP community not configured for this OLT', 400)
        entries = snmp_port_signals_sync(cfg['host'], community, olt_port, timeout=20.0)
        return ok(data={'olt': olt_name, 'port': olt_port,
                        'count': len(entries), 'entries': entries})
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/port/<olt_name>/state')
@api_required
def v1_port_state(olt_name):
    """
    ONU states on a GPON port (phase, admin, SN, model).
    Query: port=gpon-olt_1/1/1  [&phase=working]
    """
    olt_port, ersp = _validate_olt_port(request.args.get('port', ''))
    if ersp:
        return ersp
    phase_filter = request.args.get('phase', 'all').strip().lower()
    try:
        from olt_driver import get_olt_config, olt_run, cmd as vcmd
        from parsers import parse_onu_states
        cfg  = get_olt_config(olt_name)
        outs = olt_run(olt_name, [(vcmd(cfg, 'onu_state', olt_port=olt_port), cfg['prompt'])], 30)
        raw  = outs[0] if outs else ''
        states = parse_onu_states(raw)
        if phase_filter != 'all':
            states = [s for s in states if s.get('phase', '').lower() == phase_filter]
        return ok(data={'olt': olt_name, 'port': olt_port,
                        'count': len(states), 'states': states})
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/port/<olt_name>/action')
@api_required
def v1_port_action(olt_name):
    """
    Port-level action.
    Query: port=gpon-olt_1/1/1&action=shutdown|enable|reset
    """
    olt_port, ersp = _validate_olt_port(request.args.get('port', ''))
    if ersp:
        return ersp
    action = request.args.get('action', '').strip()
    if not action:
        return err('action parameter required')
    ALLOWED = ('shutdown', 'enable', 'reset', 'save')
    if action not in ALLOWED:
        return err(f'Unknown action: {action!r}. Allowed: {", ".join(ALLOWED)}')
    try:
        from olt_driver import get_olt_config, olt_run_write
        from routes.diag import _build_action_cmds
        cfg = get_olt_config(olt_name)
        # Port actions use olt_port directly (onu_addr = None, onu_id = None)
        cmds = _build_action_cmds(cfg, action, None, olt_port, None, [])
        if cmds is None:
            return err(f'Action {action!r} not supported for port')
        outs = olt_run_write(olt_name, cmds, 30)
        return ok(result='\n'.join(o for o in outs if o))
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/olt/<olt_name>/state')
@api_required
def v1_olt_state_all(olt_name):
    """
    States of all ONU on OLT (all ports).
    Query: phase=working|LOS|OffLine|...  (optional filter)
    Returns list of {onu_addr, sn, phase, admin, type, port}.
    """
    phase_filter = request.args.get('phase', '').strip().lower()
    try:
        from olt_driver import get_olt_config, olt_run, cmd as vcmd
        from parsers import parse_onu_state
        cfg  = get_olt_config(olt_name)
        outs = olt_run(olt_name, [(vcmd(cfg, 'onu_state_all'), cfg['prompt'])], 60)
        raw  = outs[0] if outs else ''
        states = parse_onu_state(raw, '')
        if phase_filter:
            states = [s for s in states if s.get('phase', '').lower() == phase_filter]
        # Add summary
        from collections import Counter
        phases = Counter(s.get('phase', '') for s in states)
        return ok(data={
            'olt':     olt_name,
            'count':   len(states),
            'summary': dict(phases),
            'states':  states,
        })
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/address/by_sn')
@api_required
def v1_address_by_sn():
    """
    Get address book entry by ONU serial number.
    Query: sn=ZTEGC1007AB2  OR  sn=ZTEG*  (trailing wildcard)

    Returns: {sn, login, address} or 404 if not found.
    """
    sn = request.args.get('sn', '').strip().upper()
    if not sn:
        return err('sn parameter required')
    try:
        from db import get_db, fetchall
        db = get_db()
        pattern = sn.replace('*', '%')
        if '%' in pattern:
            rows = fetchall(db,
                'SELECT sn, login, address, updated_at FROM address_book '
                'WHERE UPPER(sn) LIKE ? ORDER BY sn',
                (pattern,))
        else:
            rows = fetchall(db,
                'SELECT sn, login, address, updated_at FROM address_book '
                'WHERE UPPER(sn)=?',
                (sn,))
        if not rows:
            return err(f'SN {sn!r} not found in address book', 404)
        results = [dict(r) for r in rows]
        if '%' not in pattern and len(results) == 1:
            return ok(data=results[0])
        return ok(data=results, count=len(results))
    except Exception as e:
        return _safe_err(e)
