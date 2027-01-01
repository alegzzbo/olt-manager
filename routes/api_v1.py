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
from olt_service.ownership import olt_rpc_route_enabled
import os
import datetime
from ipaddress import ip_address
import re
import secrets
import uuid

from flask import Blueprint, jsonify, request, session, g
from functools import wraps

from connection_manager import cm, OltUnreachable
from db import load_settings, save_settings, settings_write_lock, db_conn, _settings_lock
from parsers import enrich_session, parse_signals, OltOutputError
from validators import safe_bras_interface, safe_bras_name, canon_iface, safe_sn, ValidationError

api_v1 = Blueprint('api_v1', __name__, url_prefix='/api/v1')

_RE_ONU = re.compile(r'gpon-onu_(\d+/\d+/\d+):(\d+)$')


# ─── ENVELOPE ─────────────────────────────────────────────────────────────────

def ok(data=None, **extra):
    r = {'ok': True}
    if data is not None:
        r['data'] = data
    r.update(extra)
    return jsonify(r)


def observation_time() -> str:
    """Return current UTC timestamp in ISO-8601 format with Z suffix."""
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def observed(data, timestamp: str):
    """Wrap data in ok() and attach X-Observed-At UTC response header."""
    response = ok(data=data)
    response.headers['X-Observed-At'] = timestamp
    return response


def last_offline_at(history: list[dict]) -> str | None:
    """Return latest OfflineTime with explicit UTC offset, or None if absent/naive."""
    events = []
    for row in history:
        raw = row.get('OfflineTime')
        if not raw or raw == '0000-00-00 00:00:00':
            continue
        try:
            event = datetime.datetime.fromisoformat(raw.replace('Z', '+00:00'))
        except ValueError:
            return None
        if event.utcoffset() is None:
            return None
        events.append(event)
    return max(events).isoformat() if events else None


def _format_api_states(states: list[dict]) -> list[dict]:
    """Ensure API state entries include canonical onu_addr alongside idx."""
    formatted = []
    for row in states:
        item = dict(row)
        idx = str(item.get('idx', '') or '')
        if not item.get('onu_addr') and idx:
            item['onu_addr'] = idx if idx.startswith('gpon-onu_') else f'gpon-onu_{idx}'
        formatted.append(item)
    return formatted


def err(msg: str, code: int = 400):
    return jsonify({'ok': False, 'error': msg}), code


def _safe_err(e: Exception, code: int = 500) -> tuple:
    """Log full error, return generic message to client."""
    import logging, os, traceback
    from connection_manager import OltUnreachable
    from olt_rpc.adapter import (
        OltRpcBadRequest, OltRpcNotFound, OltRpcOltUnreachable, OltRpcUnavailable,
    )
    if isinstance(e, OltRpcBadRequest):
        return err(str(e), 400)
    if isinstance(e, OltRpcNotFound):
        return err(str(e), 404)
    if isinstance(e, (OltUnreachable, OltRpcOltUnreachable, OltRpcUnavailable)):
        return err(str(e), 503)
    if isinstance(e, ValueError) and str(e).startswith('OLT ') and str(e).endswith(' not found in settings'):
        return err('Unknown OLT', 404)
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
    Сравнение за постоянное время (validators.const_eq), безопасно для не-ASCII."""
    from validators import const_eq
    for k in load_settings().get('api_keys', []):
        if k.get('enabled', True) and const_eq(k.get('key', ''), key):
            return k
    return None


# Role 'installer' (field technicians): only registration of discovered ONU + signal check
_INSTALLER_ENDPOINTS = {'api_v1.v1_onu_register_auto', 'api_v1.v1_olt_unconfigured_all',
                        'api_v1.v1_onu_signal'}


def _installer_denied():
    if getattr(g, 'api_role', '') == 'installer' and request.endpoint not in _INSTALLER_ENDPOINTS:
        return err('Forbidden — role installer may only register ONU', 403)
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
            denied = _installer_denied()
            return denied if denied else f(*args, **kwargs)

        # 2. Session cookie
        if 'user' in session:
            from auth import refresh_session
            u = refresh_session()          # удалённый пользователь больше не получает роль 'user'
            if u is None:
                return err('Unauthorized — session expired or user removed', 401)
            g.api_role = u.get('role', 'user')
            g.api_user = session['user']
            denied = _installer_denied()
            return denied if denied else f(*args, **kwargs)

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
        u = load_users(username=session['user']).get(session['user']) or {}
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
    d = request.get_json(silent=True)
    d = d if isinstance(d, dict) else {}
    name = d.get('name', '')
    role = d.get('role', 'user')
    if not isinstance(name, str) or not name.strip():
        return err('name is required')
    name = name.strip()
    if len(name) > 64:
        return err('name: максимум 64 символа')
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
        with settings_write_lock():
            s = load_settings()
            if any(k.get('name') == name for k in s.get('api_keys', [])):
                return err('Ключ с таким именем уже существует', 409)
            s.setdefault('api_keys', []).append(record)
            save_settings(s)
        return ok(data=record)  # full key returned only on creation
    except Exception as e:
        return _safe_err(e)


@api_v1.delete('/keys/<key_prefix>')
@_session_admin_required
def revoke_key(key_prefix):
    """
    Disable/enable/delete ONE key by exact name or by key prefix (минимум 8 символов).
    Body: {action: 'disable'|'enable'|'delete'} — default 'disable'.
    Неоднозначное совпадение (несколько ключей) — 409, ничего не меняется.
    """
    d      = request.get_json(silent=True)
    d      = d if isinstance(d, dict) else {}
    action = d.get('action', 'disable')
    if action not in ('disable', 'enable', 'delete'):
        return err("action: 'disable' | 'enable' | 'delete'")
    try:
        with settings_write_lock():
            s    = load_settings()
            keys = s.get('api_keys', [])
            hits = [i for i, k in enumerate(keys)
                    if k.get('name') == key_prefix
                    or (len(key_prefix) >= 8 and str(k.get('key', '')).startswith(key_prefix))]
            if not hits:
                return err('Key not found', 404)
            if len(hits) > 1:
                return err(f'Неоднозначно: подходит {len(hits)} ключей — укажите префикс ключа '
                           f'(не короче 8 символов) или уникальное имя', 409)
            i = hits[0]
            if action == 'delete':
                keys = keys[:i] + keys[i + 1:]
            else:
                keys = [({**k, 'enabled': action == 'enable'} if j == i else k) for j, k in enumerate(keys)]
            s['api_keys'] = keys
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

def _bras_rpc_enabled():
    return olt_rpc_route_enabled("OLT_RPC_ROUTING")


def _bras_rpc():
    from olt_rpc.adapter import OltReadOnlyRpcAdapter
    return OltReadOnlyRpcAdapter()


@api_v1.get('/health')
def v1_health():
    """Health check — no auth required."""
    try:
        bras_connected = _bras_rpc().bras_status() if _bras_rpc_enabled() else cm.bras_status()
    except Exception as e:
        return _safe_err(e)
    return ok(data={
        'version': '1',
        'bras_connected': bras_connected,
        'time': datetime.datetime.now().isoformat(),
    })


@api_v1.get('/myip')
def v1_myip():
    """Return the client's IP address and basic geo info — no auth required."""
    # Get client IP from headers (respects proxies/load balancers)
    xff = request.headers.get('X-Forwarded-For', '').strip()
    xri = request.headers.get('X-Real-IP', '').strip()
    client_ip = (xff.split(',')[0].strip() if xff else xri) or request.remote_addr or ''

    # Basic IP type detection
    is_ipv6 = ':' in client_ip

    # Geo lookup using free ip-api.com (rate limited to 45 req/min from same IP)
    geo = {}
    try:
        import urllib.request
        import json as _json
        # Use http (not https) to avoid cert issues in containers
        url = f'http://ip-api.com/json/{client_ip}?fields=status,country,countryCode,region,regionName,city,zip,lat,lon,timezone,isp,org,as,query'
        with urllib.request.urlopen(url, timeout=3) as resp:
            geo = _json.loads(resp.read().decode())
    except Exception:
        pass  # Silently ignore geo lookup failures

    return ok(data={
        'ip': client_ip,
        'is_ipv6': is_ipv6,
        'country': geo.get('country', ''),
        'country_code': geo.get('countryCode', ''),
        'region': geo.get('regionName', ''),
        'city': geo.get('city', ''),
        'asn': geo.get('as', ''),
        'isp': geo.get('isp', ''),
        'org': geo.get('org', ''),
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
        if _bras_rpc_enabled():
            result = _bras_rpc().bras_search(q)
            sessions, errors = result.get('sessions', []), result.get('errors', [])
        else:
            sessions, errors = cm.bras_search(q)
        olts_cfg = load_settings()['olts']
        for s in sessions:
            enrich_session(s, olts_cfg)
        return ok(data=sessions, errors=errors, count=len(sessions))
    except ValueError as e:
        return err(str(e))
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
        out = (_bras_rpc().bras_clear(bras, interface).get('result', '')
               if _bras_rpc_enabled() else
               cm.bras_cmd(bras, f'clear subscriber session identifier interface {interface}'))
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
        if _bras_rpc_enabled():
            from olt_rpc.adapter import OltRpcOltUnreachable
            try:
                return ok(data=_bras_rpc().bras_traffic(bras, interface))
            except OltRpcOltUnreachable as e:
                return err(str(e), 502)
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

def _onu_full(olt_name: str, onu_addr: str):
    """
    Full ONU diagnostics. Telnet only for detail-info (auth history);
    signals and MAC table come from SNMP first, Telnet is the fallback.
    Returns (data, timestamp, None) or (None, None, error_response).
    """
    if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
        from olt_rpc.adapter import OltReadOnlyRpcAdapter, OltRpcBadRequest, OltRpcNotFound
        try:
            return OltReadOnlyRpcAdapter().detail(olt_name, onu_addr), observation_time(), None
        except OltRpcNotFound as exc:
            return None, None, err(str(exc), 404)
        except OltRpcBadRequest as exc:
            return None, None, err(str(exc), 400)
    from olt_driver import get_olt_config, cmd as vcmd, olt_run
    from parsers import parse_onu_detail_info, parse_signals, parse_mac_table, _mac_vendor
    import snmp_first
    try:
        cfg = get_olt_config(olt_name)
    except ValueError:
        return None, None, err('Unknown OLT', 404)
    p   = cfg['prompt']
    outs = olt_run(olt_name, [(vcmd(cfg, 'detail_info', onu=onu_addr), p)], 30)
    info, history = parse_onu_detail_info(outs[0] if outs else '')
    if info.get('_olt_error'):
        return None, None, err(f'OLT error: {info["_olt_error"]}', 404)

    signals = snmp_first.onu_signals(cfg, onu_addr)
    macs    = snmp_first.onu_macs(cfg, onu_addr)
    fallback = []
    if signals is None:
        fallback.append((vcmd(cfg, 'signal', onu=onu_addr), p))
    if macs is None:
        fallback.append((vcmd(cfg, 'mac_table', onu=onu_addr), p))
    if fallback:
        fb = iter(olt_run(olt_name, fallback, 30))
        if signals is None:
            signals = parse_signals(next(fb, ''))
        if macs is None:
            macs = parse_mac_table(next(fb, ''))
    timestamp = observation_time()
    macs = [{**m, 'vendor': _mac_vendor(m['mac'])} for m in macs]
    return {'olt': olt_name, 'onu': onu_addr, 'info': info, 'history': history,
            'last_offline_at': last_offline_at(history),
            'signals': signals, 'macs': macs}, timestamp, None


@api_v1.get('/onu/<olt_name>/<path:onu_addr>')
@api_required
def v1_onu_get(olt_name, onu_addr):
    """Full ONU diagnostics (SNMP-first for signals and MACs)."""
    onu_addr = canon_iface(onu_addr)
    if not _RE_ONU.match(onu_addr):
        return err(f'Invalid onu_addr: {onu_addr}')
    try:
        data, timestamp, ersp = _onu_full(olt_name, onu_addr)
        return ersp if ersp else observed(data, timestamp)
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/onu/<olt_name>/<path:onu_addr>/signal')
@api_required
def v1_onu_signal(olt_name, onu_addr):
    """ONU optical signal — fast single poll."""
    onu_addr = canon_iface(onu_addr)
    if not _RE_ONU.match(onu_addr):
        return err(f'Invalid onu_addr: {onu_addr}')
    try:
        if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter().optical(olt_name, onu_addr)
            sigs = result.get('signals') or {}
            return ok(data={'signals': sigs, 'online': bool(sigs)})
        from olt_driver import get_olt_config, cmd as vcmd, olt_run
        import snmp_first
        cfg  = get_olt_config(olt_name)
        sigs = snmp_first.onu_signals(cfg, onu_addr)          # SNMP first
        if sigs is None:
            outs = olt_run(olt_name, [(vcmd(cfg, 'signal', onu=onu_addr), cfg['prompt'])], 15)
            sigs = parse_signals(outs[0] if outs else '')
        return ok(data={'signals': sigs, 'online': bool(sigs)})
    except Exception as e:
        return _safe_err(e)


def _param(name: str, default: str = '') -> str:
    """Параметр из query или JSON-тела (для POST)."""
    v = request.args.get(name)
    if v is None:
        v = (request.get_json(silent=True) or {}).get(name, default)
    if isinstance(v, list):
        v = ','.join(str(x) for x in v)
    return str(v if v is not None else default)


def _no_session_get():
    """Изменяющие действия через GET допустимы только по X-API-Key (совместимость API);
    по cookie-сессии — только POST (защита от CSRF через <img>/ссылку)."""
    if request.method == 'GET' and not request.headers.get('X-API-Key'):
        return err('Use POST (or X-API-Key header with GET)', 405)
    return None


@api_v1.get('/onu/<olt_name>/<path:onu_addr>/action')
@api_v1.post('/onu/<olt_name>/<path:onu_addr>/action')
@api_required
def v1_onu_action(olt_name, onu_addr):
    """
    ONU action via query param.
    GET /onu/<olt>/<onu>/action?action=reboot
    GET /onu/<olt>/<onu>/action?action=flap&ports=1,2
    Actions: shutdown, enable, reset, reboot, delete, save, flap
    """
    _blk = _no_session_get()
    if _blk:
        return _blk
    action = _param('action').strip()
    ports  = [p.strip() for p in _param('ports').split(',') if p.strip()]
    if not action:
        return err('action query parameter required')
    from routes.diag import _onu_parts, _parse_eth_mode
    onu_addr = canon_iface(onu_addr)
    if not _RE_ONU.match(onu_addr):
        return err(f'Invalid onu_addr: {onu_addr}')
    _, onu_id, olt_port = _onu_parts(onu_addr)
    if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
        if action == 'flap':
            selected_ports = [p.strip() for p in _param('ports').split(',') if p.strip()]
            if (not 1 <= len(selected_ports) <= 4 or
                    any(p not in {'1', '2', '3', '4'} for p in selected_ports) or
                    len(set(selected_ports)) != len(selected_ports)):
                return err('ports must be a unique selection from 1, 2, 3, 4', 400)
            try:
                mode = _parse_eth_mode(_param('mode'), _param('no_unlock'))
            except ValueError as e:
                return err(str(e), 400)
            operation_id = _param('operation_id').strip() or uuid.uuid4().hex
            if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{7,95}', operation_id):
                return err('Invalid operation_id', 400)
            params = {'olt': olt_name, 'onu_addr': onu_addr, 'ports': selected_ports,
                      'mode': mode,
                      'user': getattr(g, 'api_user', 'api') or 'api',
                      'operation_id': operation_id}
            try:
                from olt_rpc.adapter import OltReadOnlyRpcAdapter
                result = OltReadOnlyRpcAdapter(timeout=120.0).onu_flap(params)
            except Exception:
                return jsonify({'ok': False,
                                'error': 'OLT service unavailable; verify ONU Ethernet port state',
                                'operation_id': operation_id, 'state': 'uncertain'}), 503
            if result.get('state') != 'completed':
                return jsonify({'ok': False,
                                'error': result.get('message', 'flap outcome is uncertain; verify ONU Ethernet port state'),
                                'operation_id': operation_id,
                                'state': result.get('state', 'uncertain')}), 409
            return ok(result=result.get('result', ''), operation_id=operation_id)
        if action not in {'shutdown', 'enable', 'reset', 'reboot', 'delete', 'save',
                          'disable_onu', 'enable_onu', 'shutdown_onu', 'no_shutdown_onu'}:
            return err(f'Unknown action: {action}', 400)
        operation_id = _param('operation_id').strip() or uuid.uuid4().hex
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{7,95}', operation_id):
            return err('Invalid operation_id', 400)
        params = {'olt': olt_name, 'onu_addr': onu_addr, 'action': action,
                  'user': getattr(g, 'api_user', 'api') or 'api',
                  'operation_id': operation_id}
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter().onu_action(params)
        except Exception:
            return jsonify({'ok': False,
                            'error': 'OLT service unavailable; verify ONU state before retry',
                            'operation_id': operation_id, 'state': 'uncertain'}), 503
        if result.get('state') != 'completed':
            return jsonify({'ok': False,
                            'error': result.get('message', 'action outcome is uncertain'),
                            'operation_id': operation_id,
                            'state': result.get('state', 'uncertain')}), 409
        return ok(result=result.get('result', ''),
                  operation_id=operation_id)
    from olt_driver import get_olt_config, olt_run_write
    from routes.diag import _build_action_cmds, _flap_ports, _parse_eth_mode, _raise_if_error, _validate_flap_ports
    try:
        cfg  = get_olt_config(olt_name)
        if action == 'flap':
            try:
                clean_ports = _validate_flap_ports(ports)
                mode = _parse_eth_mode(_param('mode'), _param('no_unlock'))
            except ValueError as e:
                return err(str(e), 400)
            result = _flap_ports(olt_name, cfg, onu_addr, clean_ports, mode=mode)
            try:
                from logger import audit
                action_label = {'flap': 'flap', 'lock': 'eth_lock', 'unlock': 'eth_unlock'}[mode]
                audit(getattr(g, 'api_user', 'api'), 'v1_onu_action', olt_name,
                      f'{onu_addr} {action_label} ports={clean_ports}')
            except Exception:
                pass
            return ok(result=result)
        cmds = _build_action_cmds(cfg, action, onu_addr, olt_port, onu_id, ports)
        if cmds is None:
            return err(f'Unknown action: {action}')
        outs = olt_run_write(olt_name, cmds, 90 if action == 'save' else 30, checked=True)
        _raise_if_error(outs)
        try:
            from logger import audit
            audit(getattr(g, 'api_user', 'api'), 'v1_onu_action', olt_name, f'{onu_addr} {action}')
        except Exception:
            pass
        return ok(result='\n'.join(o for o in outs if o))
    except OltUnreachable as e:
        return _safe_err(e)          # 503
    except (OltOutputError, TimeoutError, ConnectionError) as e:
        return err(f'OLT: {e}', 502)
    except Exception as e:
        return _safe_err(e)


_REG_AUTO_LAST: dict = {}          # (olt, SN) → time of last register-auto
_REG_AUTO_LOCK = __import__('threading').Lock()


def _reg_auto_cooldown() -> int:
    """Seconds between two register-auto calls for the same SN (Settings; 0 = off)."""
    try:
        return max(0, int(load_settings().get('reg_auto_cooldown_min', 5))) * 60
    except Exception:
        return 300


def _reg_execute(olt_name: str, d: dict):
    """Validate payload and register through the owning service when RPC is enabled."""
    from validators import parse_reg_register
    try:
        data = parse_reg_register({**d, 'olt': olt_name})
    except ValidationError as e:
        return jsonify({'ok': False, 'error': 'Validation failed', 'errors': e.errors}), 400

    if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
        operation_id = d.get('operation_id') or uuid.uuid4().hex
        user = getattr(g, 'api_user', 'api') or 'api'
        params = {**data, 'user': user, 'operation_id': operation_id}
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=150.0).onu_register(params)
        except Exception:
            return jsonify({'ok': False,
                            'error': 'OLT service unavailable; verify ONU state before retry',
                            'operation_id': operation_id, 'state': 'uncertain'}), 503
        state = result.get('state', 'uncertain')
        if state != 'completed':
            return jsonify({'ok': False,
                            'error': result.get('message', 'ONU registration outcome is uncertain'),
                            'operation_id': operation_id, 'state': state}), 409
        body = result.get('body')
        if not isinstance(body, dict):
            return jsonify({'ok': False,
                            'error': 'Invalid registration response; verify ONU state before retry',
                            'operation_id': operation_id, 'state': 'uncertain'}), 502
        if int(result.get('http_status', 200)) != 200:
            return jsonify({'ok': False, 'error': body.get('error', 'Registration failed'),
                            'operation_id': operation_id}), int(result.get('http_status', 500))
        body = dict(body)
        body['olt'] = olt_name
        body['operation_id'] = operation_id
        return ok(data=body)

    from routes.reg import _do_register
    body, code = _do_register(data, getattr(g, 'api_user', 'api'))
    if code != 200:
        return err(body.get('error', 'Registration failed'), code)
    body['olt'] = olt_name
    return ok(data=body)


@api_v1.get('/onu/operation/<operation_id>')
@api_required
def v1_onu_operation_status(operation_id):
    """Check a typed RPC ONU write operation by its idempotency key."""
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{7,95}', operation_id):
        return err('Invalid operation_id')
    if not olt_rpc_route_enabled("OLT_RPC_ROUTING"):
        return err('RPC routing is not enabled', 409)
    try:
        from olt_rpc.adapter import OltReadOnlyRpcAdapter
        result = OltReadOnlyRpcAdapter().onu_operation_status(operation_id)
        return ok(data=result)
    except Exception:
        return err('OLT service unavailable', 503)


@api_v1.post('/onu/<olt_name>/register')
@api_required
def v1_onu_register(olt_name):
    """
    Register ONU, all parameters explicit (same fields as /api/reg/register).
    Required: olt_port, sn, vlan. Others: lead(1), type, line_profile, service_profile,
    eth_vlans, gem_services, replace, description, pon_mng_extra, interface_extra.
    For the 'fill everything for me' variant use POST /onu/<olt>/register-auto.
    """
    from routes.reg import _detect_line_profile
    d = request.json or {}
    for f in ('olt_port', 'sn', 'vlan'):
        if not d.get(f):
            return err(f'Field {f!r} is required')
    d = dict(d)
    d['sn'] = str(d['sn']).strip().upper()
    d.setdefault('line_profile', _detect_line_profile(d['sn']))
    return _reg_execute(olt_name, d)


@api_v1.post('/onu/<olt_name>/register-auto')
@api_required
def v1_onu_register_auto(olt_name):
    """
    Simplified registration — only 'sn' is required, the rest is filled like in the web UI:
      olt_port         ← port where the ONU is discovered (unconfigured list)
      type             ← model → 'ONU mapping' in Settings (then SN-based default)
      lead             ← first free ONU id on the port
      line_profile / service_profile / vlan ← detected from OLT profiles
    Any of these can still be passed to override. Optional: replace, description,
    eth_vlans, gem_services, pon_mng_extra, interface_extra, dry_run (true → only show what
    would be registered, nothing is sent to the OLT).
    """
    from routes.reg import _uncfg_list, _free_lead, _detect_core
    service_rpc = olt_rpc_route_enabled("OLT_RPC_ROUTING")
    rpc = None
    d = dict(request.json or {})
    ignored = []
    if getattr(g, 'api_role', '') == 'installer':
        # installers: no replace / custom lead / raw CLI lines / port override.
        # The port always comes from the discovered (unconfigured) list.
        allowed = {'sn', 'description', 'vlan', 'type', 'dry_run', 'force'}
        ignored = sorted(k for k in d if k not in allowed)
        d = {k: v for k, v in d.items() if k in allowed}
    try:
        sn = safe_sn(d.get('sn')).upper()
    except ValueError as e:
        return err(str(e))
    marked = None
    claimed_redis = False
    cd_key = ''
    try:
        if service_rpc:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            rpc = OltReadOnlyRpcAdapter(timeout=60.0)
        # 1. where is this SN?
        rec = None
        olt_port = canon_iface(str(d.get('olt_port') or d.get('port') or '').strip())
        if not olt_port or not d.get('type'):
            if rpc is not None:
                discovery = rpc.reg_unconfigured(olt_name)
                onus = discovery.get('onus', [])
            else:
                onus, _src = _uncfg_list(olt_name)
            rec = next((o for o in onus if (o.get('sn') or '').upper() == sn), None)
        if not olt_port:
            if not rec or not rec.get('port'):
                return err(f'SN {sn} не найден среди незарегистрированных ONU на {olt_name}. '
                           f'Проверьте SN или передайте olt_port', 404)
            olt_port = rec['port']
        # 2. type
        onu_type = (d.get('type') or '').strip() or (rec or {}).get('suggested_type', '') or ''
        # 3. lead
        lead = d.get('lead')
        lead_src = 'request'
        if not lead:
            if rpc is not None:
                lead_result = rpc.reg_free_lead(olt_name, olt_port)
                lead, lead_src = lead_result.get('lead'), lead_result.get('source', 'rpc')
            else:
                lead, lead_src = _free_lead(olt_name, olt_port)
            if not lead:
                return err(f'На порту {olt_port} нет свободных ONU ID', 409)
        # 4. profiles / vlan
        det = rpc.reg_detect(olt_name, sn) if rpc is not None else _detect_core(olt_name, sn)
        if not onu_type:
            onu_type = det.get('onu_type', '')
        line_profile    = (d.get('line_profile') or '').strip() or det.get('line_profile', '')
        service_profile = d.get('service_profile')
        vlan = str(d.get('vlan') or det.get('vlan') or '').strip()
        if not vlan:
            return err('VLAN не удалось определить по профилю — передайте поле vlan', 422)
        # A manually overridden VLAN must not inherit the detected service profile.
        if not service_profile and vlan != str(det.get('vlan') or '').strip():
            d['simple_profile'] = True
        if d.get('simple_profile') is True:
            service_profile = ''
        elif service_profile is None:
            service_profile = det.get('service_profile', '')

        d.update({'sn': sn, 'olt_port': olt_port, 'lead': lead, 'type': onu_type,
                  'line_profile': line_profile, 'service_profile': service_profile,
                  'vlan': vlan})
        d.pop('dry_run', None)
        plan = {'olt': olt_name}
        plan.update({k: d[k] for k in ('olt_port', 'sn', 'lead', 'type', 'line_profile',
                                       'service_profile', 'vlan')})
        plan['lead_source'] = lead_src
        if d.get('simple_profile') is True:
            plan['simple_profile'] = True
        if (request.json or {}).get('dry_run'):
            return ok(data={'dry_run': True, 'plan': plan, **({'ignored_fields': ignored} if ignored else {})})
        # pause against double submits: same SN on same OLT within N minutes
        import time as _t
        from cluster_state import claim_cooldown, release_cooldown
        key, now, cd = (olt_name, sn), _t.time(), _reg_auto_cooldown()
        cd_key = f'reg_auto:{olt_name}:{sn}'
        force_reg = bool((request.json or {}).get('force'))
        if cd and force_reg:
            release_cooldown(cd_key)
        shared_cd = claim_cooldown(cd_key, cd) if cd else None
        if shared_cd is not None:
            if not shared_cd[0] and not force_reg:
                wait = shared_cd[1]
                r_ = err(f'SN {sn} уже регистрировался через register-auto менее '
                         f'{cd // 60} мин назад. Повторите через {wait} с или передайте force:true', 429)
                r_[0].headers['Retry-After'] = str(wait)
                return r_
            claimed_redis = bool(shared_cd[0])
        else:
            with _REG_AUTO_LOCK:
                for k_ in [k_ for k_, t_ in _REG_AUTO_LAST.items() if now - t_ > 3600]:
                    del _REG_AUTO_LAST[k_]
                last = _REG_AUTO_LAST.get(key)
                if cd and last and now - last < cd and not force_reg:
                    wait = int(cd - (now - last)) + 1
                    r_ = err(f'SN {sn} уже регистрировался через register-auto менее '
                             f'{cd // 60} мин назад. Повторите через {wait} с или передайте force:true', 429)
                    r_[0].headers['Retry-After'] = str(wait)
                    return r_
                _REG_AUTO_LAST[key] = now
                marked = now
        resp = _reg_execute(olt_name, d)
        if isinstance(resp, tuple):              # failed → allow an immediate retry
            if claimed_redis:
                release_cooldown(cd_key)
                claimed_redis = False
            with _REG_AUTO_LOCK:
                _REG_AUTO_LAST.pop(key, None)
        # add the diagnostics link to a successful answer
        if not isinstance(resp, tuple):          # ok() returns a bare Response, errors a tuple
            j = resp.get_json()
            onu = j['data'].get('onu_iface', '')
            j['data']['plan'] = plan
            if ignored:
                j['data']['ignored_fields'] = ignored
            j['data']['diag_url'] = (f"{request.host_url.rstrip('/')}/?module=diag"
                                     f"&olt={olt_name}&onu={onu.replace('gpon-onu_', '')}")
            return jsonify(j)
        return resp
    except Exception as e:
        if claimed_redis:
            release_cooldown(cd_key)
        if marked is not None:                   # our own mark only; allow a retry
            with _REG_AUTO_LOCK:
                if _REG_AUTO_LAST.get((olt_name, sn)) == marked:
                    _REG_AUTO_LAST.pop((olt_name, sn), None)
        return _safe_err(e)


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
        with db_conn() as db:
            total = fetchall(db, f'SELECT COUNT(*) AS n FROM migrations {ws}', params)[0]['n']
            rows  = fetchall(db,
                f'SELECT * FROM migrations {ws} ORDER BY timestamp DESC LIMIT ? OFFSET ?',
                params + [per, (page-1)*per])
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
        if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter().search_by_sn(olt_name, sn)
            return ok(data={'sn': sn, 'found': result.get('found', [])})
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
    onu_addr = canon_iface(onu_addr)
    if not _RE_ONU.match(onu_addr):
        return err(f'Invalid onu_addr: {onu_addr}')
    try:
        if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter().mac(olt_name, onu_addr)
            return ok(data=result.get('macs', []))
        from olt_driver import get_olt_config, cmd as vcmd, olt_run
        from parsers import parse_mac_table, _mac_vendor
        import snmp_first
        cfg  = get_olt_config(olt_name)
        macs = snmp_first.onu_macs(cfg, onu_addr)             # SNMP first
        if macs is None:
            outs = olt_run(olt_name, [(vcmd(cfg, 'mac_table', onu=onu_addr), cfg['prompt'])], 20)
            macs = parse_mac_table(outs[0] if outs else '')
        return ok(data=[{**m, 'vendor': _mac_vendor(m['mac'])} for m in macs])
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/onu/<olt_name>/<path:onu_addr>/eth')
@api_required
def v1_onu_eth(olt_name, onu_addr):
    """ONU Ethernet interface status."""
    onu_addr = canon_iface(onu_addr)
    if not _RE_ONU.match(onu_addr):
        return err(f'Invalid onu_addr: {onu_addr}')
    try:
        if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter().eth(olt_name, onu_addr)
            return ok(data=result.get('eth_ifaces', []))
        from olt_driver import get_olt_config, cmd as vcmd, olt_run
        from parsers import parse_eth_interfaces
        cfg  = get_olt_config(olt_name)
        outs = olt_run(olt_name, [(vcmd(cfg, 'eth_interfaces', onu=onu_addr), cfg['prompt'])], 15)
        return ok(data=parse_eth_interfaces(outs[0] if outs else ''))
    except Exception as e:
        return _safe_err(e)


def _uncfg_view(onus: list) -> list:
    return [{'sn': o.get('sn', ''), 'port': o.get('port', ''), 'model': o.get('model', ''),
             'version': o.get('version', ''), 'suggested_type': o.get('suggested_type', '')}
            for o in onus]


@api_v1.get('/olt/lookup')
@api_required
def v1_olt_lookup():
    """Resolve a configured management IP to the OLT name used by API v1."""
    values = request.args.getlist('ip')
    if len(values) != 1:
        return err('Exactly one ip parameter is required')
    try:
        address = ip_address(values[0].strip())
    except ValueError:
        return err('Invalid IPv4 or IPv6 address')

    matches = []
    for olt in load_settings().get('olts', []):
        try:
            host = ip_address(str(olt.get('host', '')).strip())
        except ValueError:
            continue
        if host == address and olt.get('name'):
            matches.append(olt['name'])
    if not matches:
        return err('OLT not found', 404)
    if len(matches) > 1:
        return err('Multiple OLTs configured with this IP', 409)
    return ok(data={'olt': matches[0], 'ip': str(address)})


@api_v1.get('/olt/unconfigured')
@api_required
def v1_olt_unconfigured_all():
    """
    Unregistered ONU on ALL OLTs.
      default      — data of the background monitor (instant, refreshed every
                     'rogue_check_interval' seconds; see checked_at per OLT)
      ?live=1      — poll every OLT right now (slower, parallel)
    Returns {olts: {<olt>: {count, onus[], source, checked_at, error?}}, total}.
    """
    live = request.args.get('live', '').lower() in ('1', 'true', 'yes')
    result = {}
    try:
        if live and olt_rpc_route_enabled("OLT_RPC_ROUTING"):
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            rpc = OltReadOnlyRpcAdapter()
            rpc.uncfg_check()
            uncfg_snapshot = rpc.uncfg_status()
            for name, v in sorted(uncfg_snapshot.items()):
                if 'checked_at' not in v and 'error' not in v:
                    continue
                onus = _uncfg_view(v.get('rogues', []))
                r = {'count': len(onus), 'onus': onus, 'source': v.get('source', ''),
                     'checked_at': v.get('checked_at', '')}
                if v.get('error'):
                    r['error'] = v['error']
                result[name] = r
        elif live:
            from concurrent.futures import ThreadPoolExecutor
            from olt_driver import get_olt_config
            from routes.reg import _uncfg_list
            names, seen = [], set()
            for o in load_settings().get('olts', []):
                try:
                    host = get_olt_config(o['name'])['host']
                except Exception:
                    continue
                if host not in seen:
                    seen.add(host)
                    names.append(o['name'])

            def one(name):
                try:
                    onus, src = _uncfg_list(name)
                    return name, {'count': len(onus), 'onus': _uncfg_view(onus), 'source': src}
                except Exception as e:
                    return name, {'count': 0, 'onus': [], 'error': str(e)[:200]}
            with ThreadPoolExecutor(max_workers=8) as ex:
                for name, r in ex.map(one, names):
                    result[name] = r
        else:
            if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
                from olt_rpc.adapter import OltReadOnlyRpcAdapter
                uncfg_snapshot = OltReadOnlyRpcAdapter().uncfg_status()
            else:
                uncfg_snapshot = cm.get_rogue()
            for name, v in sorted(uncfg_snapshot.items()):
                if 'checked_at' not in v and 'error' not in v:
                    continue
                onus = _uncfg_view(v.get('rogues', []))
                r = {'count': len(onus), 'onus': onus, 'source': v.get('source', ''),
                     'checked_at': v.get('checked_at', '')}
                if v.get('error'):
                    r['error'] = v['error']
                result[name] = r
        total = sum(r['count'] for r in result.values())
        return ok(data={'olts': result, 'total': total}, live=live)
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/olt/<olt_name>/unconfigured')
@api_required
def v1_olt_unconfigured(olt_name):
    """List unconfigured (unregistered) ONU of one OLT — live (SNMP, telnet fallback)."""
    try:
        if olt_rpc_route_enabled("OLT_RPC_REG_READS"):
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=45.0).reg_unconfigured(olt_name)
            return ok(data=_uncfg_view(result.get('onus', [])),
                      source=result.get('source', ''))
        from routes.reg import _uncfg_list
        onus, source = _uncfg_list(olt_name)
        return ok(data=_uncfg_view(onus), source=source)
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/olt/<olt_name>/profiles')
@api_required
def v1_olt_profiles(olt_name):
    """List ONU types / service profiles of the OLT (Oxidized cache first, then telnet)."""
    try:
        if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter().reg_profiles(olt_name)
            return ok(data=result.get('profiles', []), source=result.get('source', ''))
        from olt_driver import get_olt_config, olt_run
        from olt_profiles import get_profiles_cached, usable_profile_names
        from routes.reg import _parse_profiles, _c620_types_telnet
        cfg = get_olt_config(olt_name)
        oxd = get_profiles_cached(olt_name)
        oxd_profiles = usable_profile_names(oxd, cfg['vendor'] == 'zte_c620')
        if oxd_profiles:
            return ok(data=oxd_profiles, source='oxidized')
        if cfg['vendor'] == 'zte_c620':
            return ok(data=_c620_types_telnet(olt_name, cfg), source='telnet')
        outs = olt_run(olt_name, [('show pon onu-profile gpon remote', cfg['prompt'])], 15)
        return ok(data=_parse_profiles(outs[0] if outs else ''), source='telnet')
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
        from db import fetchall
        # Support trailing wildcard: ZTEG* → ZTEG%
        pattern = sn.replace('*', '%')
        with db_conn() as db:
            if '%' in pattern:
                rows = fetchall(db,
                    'SELECT olt_name, onu_iface, sn, olt_ip FROM oxidized_cache '
                    'WHERE sn LIKE ? ORDER BY olt_name, onu_iface',
                    (pattern,))
            else:
                rows = fetchall(db,
                    'SELECT olt_name, onu_iface, sn, olt_ip FROM oxidized_cache '
                    'WHERE sn=? ORDER BY olt_name, onu_iface',
                    (sn,))
        from olt_driver import _get_olt_cfg_cache, norm_olt_name
        cfg_cache = _get_olt_cfg_cache()
        found = []
        for r in rows:
            oxd_name = r['olt_name']
            # Resolve real OLT name from settings (O(1) snapshot lookup, no per-row Redis RTT)
            cfg = (cfg_cache.get(oxd_name)
                   or cfg_cache.get(oxd_name.lower())
                   or cfg_cache.get('\0' + norm_olt_name(oxd_name)))
            real_name = cfg['name'] if cfg else oxd_name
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
    onu_addr = canon_iface(onu_addr)
    if not _RE_ONU.match(onu_addr):
        return err(f'Invalid onu: {onu_addr}')
    try:
        data, timestamp, ersp = _onu_full(olt_name, onu_addr)
        return ersp if ersp else observed(data, timestamp)
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/olt/<olt_name>/ports')
@api_required
def v1_olt_ports(olt_name):
    """Discover physical GPON ports via IF-MIB::ifDescr, including empty ports."""
    try:
        if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter().olt_ports(olt_name)
            ports = result.get('ports', [])
            return observed({'olt': olt_name, 'ports': ports, 'count': len(ports)},
                            observation_time())
        from olt_driver import get_olt_config
        from snmp import get_gpon_ports_sync
        try:
            cfg = get_olt_config(olt_name)
        except ValueError:
            return err('Unknown OLT', 404)
        if not cfg.get('community'):
            return err('SNMP community not configured for this OLT', 400)
        ports = get_gpon_ports_sync(cfg['host'], cfg['community'])
        return observed({'olt': olt_name, 'ports': ports, 'count': len(ports)}, observation_time())
    except TimeoutError:
        return err('OLT poll timed out', 504)
    except ValueError as e:
        return err(str(e), 400)
    except Exception as e:
        return _safe_err(e)

# ─── PORT endpoints ────────────────────────────────────────────────────────────

_RE_OLT_PORT = re.compile(r'^gpon-olt_\d+/\d+/\d+$')


def _validate_olt_port(port: str):
    """Validate gpon-olt_X/X/X format. Returns (port, None) or (None, error_response)."""
    p = canon_iface(port.strip())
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
        if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter().port_signals(olt_name, olt_port)
            entries = result.get('entries', [])
        else:
            from olt_driver import get_olt_config
            from snmp import snmp_port_signals_sync
            cfg = get_olt_config(olt_name)
            community = cfg.get('community', '')
            if not community:
                return err('SNMP community not configured for this OLT', 400)
            entries = snmp_port_signals_sync(cfg['host'], community, olt_port, timeout=20.0)
        return ok(data={'olt': olt_name, 'port': olt_port,
                        'count': len(entries), 'entries': entries})
    except ValueError as e:
        return err(str(e), 400)
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/port/<olt_name>/state')
@api_required
def v1_port_state(olt_name):
    """
    ONU states on a GPON port (phase, admin, SN, onu_addr).
    Query: port=gpon-olt_1/1/1  [&phase=working]
    """
    olt_port, ersp = _validate_olt_port(request.args.get('port', ''))
    if ersp:
        return ersp
    phase_filter = (request.args.get('phase') or 'all').strip().lower()
    try:
        if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter().port_state(olt_name, olt_port)
            states = _format_api_states(result.get('states', []))
            if phase_filter and phase_filter != 'all':
                states = [s for s in states if s.get('phase', '').lower() == phase_filter]
            return observed({
                'olt': olt_name, 'port': olt_port,
                'count': len(states), 'states': states,
            }, observation_time())
        from olt_driver import get_olt_config
        from routes.diag import _port_states_any
        try:
            cfg = get_olt_config(olt_name)
        except ValueError:
            return err('Unknown OLT', 404)
        states = _port_states_any(olt_name, cfg, olt_port)    # SNMP first, Telnet fallback
        timestamp = observation_time()
        states = _format_api_states(states)
        if phase_filter != 'all':
            states = [s for s in states if s.get('phase', '').lower() == phase_filter]
        return observed({'olt': olt_name, 'port': olt_port,
                         'count': len(states), 'states': states}, timestamp)
    except OltOutputError as e:
        return err(f'OLT error: {e}', 502)
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/port/<olt_name>/action')
@api_v1.post('/port/<olt_name>/action')
@api_required
def v1_port_action(olt_name):
    """
    Port-level action.
    Query: port=gpon-olt_1/1/1&action=shutdown|enable|reset
    """
    _blk = _no_session_get()
    if _blk:
        return _blk
    olt_port, ersp = _validate_olt_port(_param('port'))
    if ersp:
        return ersp
    action = _param('action').strip()
    if not action:
        return err('action parameter required')
    ALLOWED = ('shutdown', 'enable', 'reset', 'save')
    if action not in ALLOWED:
        return err(f'Unknown action: {action!r}. Allowed: {", ".join(ALLOWED)}')
    if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
        operation_id = _param('operation_id').strip() or uuid.uuid4().hex
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{7,95}', operation_id):
            return err('Invalid operation_id', 400)
        params = {'olt': olt_name, 'olt_port': olt_port, 'action': action,
                  'user': getattr(g, 'api_user', 'api') or 'api',
                  'operation_id': operation_id}
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter().port_action(params)
        except Exception:
            return jsonify({'ok': False,
                            'error': 'OLT service unavailable; verify port state before retry',
                            'operation_id': operation_id, 'state': 'uncertain'}), 503
        if result.get('state') != 'completed':
            return jsonify({'ok': False,
                            'error': result.get('message', 'action outcome is uncertain'),
                            'operation_id': operation_id,
                            'state': result.get('state', 'uncertain')}), 409
        return ok(result=result.get('result', ''), operation_id=operation_id)
    try:
        from olt_driver import get_olt_config, olt_run_write
        from routes.diag import _build_action_cmds, _raise_if_error
        cfg = get_olt_config(olt_name)
        # Port actions use olt_port directly (onu_addr = None, onu_id = None)
        cmds = _build_action_cmds(cfg, action, None, olt_port, None, [])
        if cmds is None:
            return err(f'Action {action!r} not supported for port')
        outs = olt_run_write(olt_name, cmds, 90 if action == 'save' else 30, checked=True)
        _raise_if_error(outs)
        try:
            from logger import audit
            audit(getattr(g, 'api_user', 'api'), 'v1_port_action', olt_name, f'{olt_port} {action}')
        except Exception:
            pass
        return ok(result='\n'.join(o for o in outs if o))
    except OltUnreachable as e:
        return _safe_err(e)          # 503
    except (OltOutputError, TimeoutError, ConnectionError) as e:
        return err(f'OLT: {e}', 502)
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/olt/<olt_name>/state')
@api_required
def v1_olt_state_all(olt_name):
    """
    States of all ONU on OLT (all ports).
    Query: phase=working|LOS|OffLine|...  (optional filter)
    Returns list of {onu_addr, idx, sn, phase, admin, omcc, channel, type?}.
    """
    phase_filter = request.args.get('phase', '').strip().lower()
    try:
        if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter().state_all(olt_name)
            states = _format_api_states(result.get('states', []))
            if phase_filter:
                states = [s for s in states if s.get('phase', '').lower() == phase_filter]
            from collections import Counter
            phases = Counter(s.get('phase', '') for s in states)
            return observed({
                'olt': olt_name, 'count': len(states),
                'summary': dict(phases), 'states': states,
            }, observation_time())
        from olt_driver import get_olt_config
        from routes.diag import _olt_states_any
        try:
            cfg = get_olt_config(olt_name)
        except ValueError:
            return err('Unknown OLT', 404)
        states = _olt_states_any(olt_name, cfg)               # SNMP first, Telnet fallback
        timestamp = observation_time()
        states = _format_api_states(states)
        if phase_filter:
            states = [s for s in states if s.get('phase', '').lower() == phase_filter]
        # Add summary
        from collections import Counter
        phases = Counter(s.get('phase', '') for s in states)
        return observed({
            'olt':     olt_name,
            'count':   len(states),
            'summary': dict(phases),
            'states':  states,
        }, timestamp)
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/signals/history')
@api_required
def v1_signals_history():
    """Saved optical measurements by serial number or OLT and ONU interface."""
    from routes.signals import signal_history_data
    from validators import safe_onu_iface

    sn = request.args.get('sn', '').strip().upper()
    olt = request.args.get('olt', '').strip()
    iface = request.args.get('onu_iface', '').strip()
    if (sn and (olt or iface)) or (not sn and not (olt and iface)):
        return err('Provide sn or both olt and onu_iface')
    if len(sn) > 64:
        return err('sn must contain at most 64 characters')
    days = request.args.get('days', '30').strip()
    if not re.fullmatch(r'[0-9]{1,3}', days) or int(days) > 365:
        return err('days must be an integer from 0 to 365')
    period = request.args.get('period', 'calendar')
    if period not in ('calendar', 'measured'):
        return err('period must be calendar or measured')
    if iface:
        try:
            iface = safe_onu_iface(iface)
        except ValueError:
            return err('Invalid onu_iface')
    try:
        return ok(signal_history_data(olt, iface, sn, int(days), period))
    except Exception as e:
        return _safe_err(e)


@api_v1.get('/incidents/by_login')
@api_required
def v1_incidents_by_login():
    """Exact RADIUS login membership and outstanding Stops in active incidents."""
    from incidents import active_incidents_by_login

    login = request.args.get('login', '').strip()
    if not login or len(login) > 128:
        return err('login must contain 1 to 128 characters')
    try:
        return ok(active_incidents_by_login(login))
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
        from db import fetchall
        pattern = sn.replace('*', '%')
        with db_conn() as db:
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
