"""BRAS session routes — /api/bras/"""
from flask import Blueprint, jsonify, request
from auth import login_required
from validators import safe_bras_interface, safe_bras_name
from olt_rpc.adapter import OltRpcBadRequest, OltRpcOltUnreachable
from olt_service.ownership import olt_rpc_route_enabled
from olt_service.diag_cache import bypass_diag_cache
from parsers import enrich_session, parse_traffic
from db import load_settings
from logger import audit, get_current_user
try:
    from app import safe_error
except ImportError:
    def safe_error(e): return str(e)

bras_bp = Blueprint('bras', __name__, url_prefix='/api/bras')

def _rpc_enabled():
    # Service ownership routes all BRAS operations through the Connection Service.
    return olt_rpc_route_enabled("OLT_RPC_ROUTING")


def _manager():
    from connection_manager import cm
    return cm


def _rpc():
    from olt_rpc.adapter import OltReadOnlyRpcAdapter
    return OltReadOnlyRpcAdapter()


def _bras_error(e: Exception):
    if isinstance(e, (ValueError, OltRpcBadRequest)):
        return jsonify({'error': str(e)}), 400
    if isinstance(e, OltRpcOltUnreachable):
        return jsonify({'error': str(e)}), 500
    return jsonify({'error': safe_error(e)}), 500


@bras_bp.get('/status')
@login_required
def status():
    try:
        return jsonify(_rpc().bras_status() if _rpc_enabled() else _manager().bras_status())
    except Exception as e:
        return _bras_error(e)


@bras_bp.post('/connect')
@login_required
def connect():
    try:
        if _rpc_enabled():
            result = _rpc().bras_connect()
        else:
            s = load_settings()
            result = _manager().init_bras(s.get('bras', []))
        return jsonify({'status': result})
    except Exception as e:
        return _bras_error(e)


@bras_bp.post('/search')
@login_required
def search():
    import re
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({'error': 'Некорректный запрос'}), 400
    raw_q = body.get('query', '')
    if not isinstance(raw_q, str):
        return jsonify({'error': 'Некорректный запрос'}), 400
    query = raw_q.strip()
    if not query:
        return jsonify({'error': 'Пустой запрос'}), 400
    if len(query) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in query):
        return jsonify({'error': 'Некорректный запрос'}), 400
    is_mac = bool(re.fullmatch(
        r'(?:[0-9a-fA-F]{4}\.){2}[0-9a-fA-F]{4}|'
        r'(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}|[0-9a-fA-F]{12}', query))
    if not is_mac and not re.fullmatch(r'[\w.@:+-]{1,128}', query, re.UNICODE):
        return jsonify({'error': 'Некорректный запрос'}), 400
    raw_nc = body.get('no_cache')
    if raw_nc is None or raw_nc == '':
        no_cache = False
    elif isinstance(raw_nc, bool):
        no_cache = raw_nc
    elif isinstance(raw_nc, str) and raw_nc.strip().lower() in ('1', 'true', 'yes', 'on', '0', 'false', 'no', 'off'):
        no_cache = raw_nc.strip().lower() in ('1', 'true', 'yes', 'on')
    else:
        return jsonify({'error': 'no_cache must be a boolean'}), 400
    try:
        if _rpc_enabled():
            result = _rpc().bras_search(query, **({'no_cache': True} if no_cache else {}))
            sessions, errors = result.get('sessions', []), result.get('errors', [])
        else:
            with bypass_diag_cache(no_cache):
                sessions, errors = _manager().bras_search(query)
        olts_cfg = load_settings()['olts']
        for sess in sessions:
            enrich_session(sess, olts_cfg)
        return jsonify({'sessions': sessions, 'errors': errors})
    except Exception as e:
        return _bras_error(e)


@bras_bp.post('/clear')
@login_required
def clear():
    d    = request.json or {}
    user = get_current_user()
    try:
        bras_name = safe_bras_name(d.get('bras', ''), load_settings())
        iface     = safe_bras_interface(d.get('interface', ''))
        out = (_rpc().bras_clear(bras_name, iface).get("result", "")
               if _rpc_enabled() else
               _manager().bras_cmd(bras_name, f"clear subscriber session identifier interface {iface}"))
        audit(user, 'bras_clear', bras_name, f"interface={iface}")
        return jsonify({'result': out or ''})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        audit(user, 'bras_clear', d.get('bras','?'),
              f"interface={d.get('interface','?')}", result=f'error: {e}')
        return _bras_error(e)


@bras_bp.post('/clear_all')
@login_required
def clear_all():
    body = request.get_json(silent=True)
    sessions = body.get('sessions', []) if isinstance(body, dict) else []
    if not isinstance(sessions, list) or not sessions:
        return jsonify({'error': 'Нет сессий'}), 400
    if len(sessions) > 200:
        return jsonify({'error': 'Слишком много сессий (максимум 200)'}), 400
    user = get_current_user()
    from validators import safe_bras_interface
    try:
        sessions = [{**s_, 'interface': safe_bras_interface(s_.get('interface', ''))}
                    for s_ in sessions if isinstance(s_, dict)]
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if not sessions or any(not str(s_.get('bras', '')).strip() or '\n' in str(s_.get('bras')) or '\r' in str(s_.get('bras'))
                           for s_ in sessions):
        return jsonify({'error': 'Некорректные сессии'}), 400
    try:
        if _rpc_enabled():
            result = _rpc().bras_clear_all(sessions)
            ok, fail = result.get('ok', 0), result.get('fail', 0)
        else:
            ok, fail = _manager().bras_clear_all(sessions)
        bras_names = list({s['bras'] for s in sessions})
        audit(user, 'bras_clear_all', ','.join(bras_names),
              f'total={len(sessions)} ok={ok} fail={fail}')
        return jsonify({'ok': ok, 'fail': fail})
    except Exception as e:
        return _bras_error(e)


@bras_bp.post('/traffic')
@login_required
def traffic():
    d = request.json or {}
    try:
        bras_name = safe_bras_name(d.get('bras', ''), load_settings())
        iface     = safe_bras_interface(d.get('interface', ''))
        if _rpc_enabled():
            return jsonify(_rpc().bras_traffic(bras_name, iface))
        out = _manager().bras_cmd(bras_name, f"show interfaces {iface}", 60)
        if not out:
            return jsonify({'error': 'Нет ответа от BRAS'}), 500
        return jsonify(parse_traffic(out))
    except Exception as e:
        return _bras_error(e)
