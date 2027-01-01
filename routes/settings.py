"""Settings + audit log routes — /api/settings, /api/olts, /api/audit"""
from flask import Blueprint, jsonify, request
from auth import (login_required, admin_required, csrf_protected, DEFAULT_SESSION_MINUTES,
                  MAX_SESSION_MINUTES, SESSION_MODES)
from connection_manager import cm
try:
    from app import safe_error
except ImportError:
    def safe_error(e): return str(e)
from db import (load_settings, save_settings, invalidate_settings_cache,
                settings_write_lock, db_conn, fetchall, test_db_connection)
from olt_service.diag_cache import (
    DIAG_CACHE_TTL_KEYS, DIAG_CACHE_TTL_MAX,
    normalize_diag_cache_ttl, valid_diag_cache_ttl,
)
from olt_service.signal_monitor import (
    SIGNAL_THRESHOLD_KEYS,
    normalize_signal_monitor_settings,
    prune_signal_history,
    prune_events,
    recompute_port_states,
    signal_monitor,
    validate_signal_monitor_settings,
)

settings_bp = Blueprint('settings', __name__)


@settings_bp.get('/api/settings')
@login_required
def settings_get():
    from flask import session
    from db import load_users
    s = load_settings()  # load_settings() already returns an isolated deep copy
    s.setdefault('session_timeout_mode', 'idle')
    s.setdefault('session_timeout_min', DEFAULT_SESSION_MINUTES)
    s['diag_cache_ttl'] = normalize_diag_cache_ttl(s.get('diag_cache_ttl'))
    s['signal_monitor'] = normalize_signal_monitor_settings(s.get('signal_monitor'))
    # Never expose secret key to anyone
    s.pop('_secret_key', None)
    if s.get('incidents'):
        try:
            from incidents import DEFAULTS as _INC_DEFAULTS, normalize_vl_settings
            norm_inc = normalize_vl_settings(s['incidents'])
            for k in ('stop_before_min', 'stop_after_min',
                      'vl_radius_filter', 'vl_f_status', 'vl_stop_value', 'vl_start_value',
                      'vl_f_login', 'vl_f_mac', 'vl_f_node', 'vl_f_port', 'vl_f_llid',
                      'vl_syslog_filter', 'vl_f_host'):
                norm_inc.setdefault(k, _INC_DEFAULTS[k])
            s['incidents'] = norm_inc
        except Exception:
            pass
    # Non-admins get masked passwords and no SNMP community
    user = load_users(username=session['user']).get(session['user']) or {}
    if user.get('role') != 'admin':
        # Mask OLT/BRAS credentials
        creds = s.get('olt_credentials', {})
        if creds.get('password'):  creds = dict(creds); creds['password']  = '***'; s['olt_credentials'] = creds
        if creds.get('community'): creds = dict(creds); creds['community'] = '***'; s['olt_credentials'] = creds
        for olt in s.get('olts', []):
            if olt.get('password'): olt['password'] = '***'
            if olt.get('community'): olt['community'] = '***'
        for b in s.get('bras', []):
            if b.get('password'): b['password'] = '***'
        for integration in ('zabbix', 'oxidized', 'esb'):
            block = s.get(integration)
            if isinstance(block, dict):
                fields = ('token', 'api_token', 'url') if integration == 'esb' else ('token', 'api_token')
                for field in fields:
                    if block.get(field):
                        block[field] = '***'
        if s.get('incidents'):
            s['incidents'] = dict(s['incidents'])
            for k in ('telegram_token', 'vlogs_password'):
                if s['incidents'].get(k): s['incidents'][k] = '***'
        # Mask any top-level token/api_key fields
        for key in ('oxidized_token', 'zabbix_token', 'api_key', 'api_token'):
            if s.get(key): s[key] = '***'
        # Non-admins see no API keys at all
        s.pop('api_keys', None)
        # Also cover nested integration credentials added by future settings.
        def redact(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    if key.lower() in {'password', 'community', 'token', 'api_token',
                                       'api_key', 'secret', 'secret_key', '_secret_key',
                                       'client_secret', 'access_token', 'refresh_token'}:
                        if item:
                            value[key] = '***'
                    else:
                        redact(item)
            elif isinstance(value, list):
                for item in value:
                    redact(item)
        redact(s)
    else:
        # Admins see keys masked to first 8 chars (full key only shown on creation)
        s['api_keys'] = [
            {**k, 'key': k['key'][:8] + '…'} for k in s.get('api_keys', [])
        ]
    return jsonify(s)


@settings_bp.post('/api/settings')
@csrf_protected
@login_required
@admin_required
def settings_post():
    d = request.get_json(silent=True)
    if not isinstance(d, dict) or not d:
        return jsonify({'error': 'Empty request'}), 400
    if 'session_timeout_mode' in d and d['session_timeout_mode'] not in SESSION_MODES:
        return jsonify(error='Неизвестный режим автоматического выхода'), 400
    if 'session_timeout_min' in d:
        minutes = d['session_timeout_min']
        if type(minutes) is not int or not 1 <= minutes <= MAX_SESSION_MINUTES:
            return jsonify(error=f'Укажите целое число минут от 1 до {MAX_SESSION_MINUTES}'), 400
    if 'incidents' in d:
        from incidents import MAX_STOP_MINUTES, STOP_WINDOW_KEYS, valid_stop_minutes
        inc = d['incidents']
        if not isinstance(inc, dict):
            return jsonify(error='Некорректные настройки аварий'), 400
        for key in STOP_WINDOW_KEYS:
            if key in inc and not valid_stop_minutes(inc[key]):
                return jsonify(error=f'{key} — укажите целое число минут от 0 до {MAX_STOP_MINUTES}'), 400
    if 'diag_cache_ttl' in d:
        ttl_cfg = d['diag_cache_ttl']
        if not isinstance(ttl_cfg, dict):
            return jsonify(error='Некорректные настройки TTL кэша диагностики'), 400
        for key, value in ttl_cfg.items():
            if key not in DIAG_CACHE_TTL_KEYS:
                return jsonify(error=f'Неизвестный параметр diag_cache_ttl.{key}'), 400
            if not valid_diag_cache_ttl(value):
                return jsonify(
                    error=f'diag_cache_ttl.{key} — укажите целое число секунд от 0 до {DIAG_CACHE_TTL_MAX}'
                ), 400
    if 'signal_monitor' in d:
        ok, msg = validate_signal_monitor_settings(d['signal_monitor'])
        if not ok:
            return jsonify(error=msg), 400
    for reserved in ('_secret_key', '_enc_key', '_enc_key_sha256', 'main', 'db'):
        d.pop(reserved, None)  # never allow client to overwrite internal keys
    with settings_write_lock():
        old = load_settings()
        for key in ('session_timeout_mode', 'session_timeout_min'):
            if key in old:
                d.setdefault(key, old[key])
        if 'diag_cache_ttl' in d:
            merged_ttl = normalize_diag_cache_ttl(old.get('diag_cache_ttl'))
            merged_ttl.update(d['diag_cache_ttl'])
            d['diag_cache_ttl'] = merged_ttl
        elif 'diag_cache_ttl' in old:
            d.setdefault('diag_cache_ttl', old['diag_cache_ttl'])
        if 'signal_monitor' in d:
            merged_sig = normalize_signal_monitor_settings(old.get('signal_monitor'))
            merged_sig.update(d['signal_monitor'])
            d['signal_monitor'] = merged_sig
        elif 'signal_monitor' in old:
            d.setdefault('signal_monitor', old['signal_monitor'])

        # Preserve original api_keys — client only gets masked versions (key[:8]+'…')
        # so we must not overwrite with masked values
        incoming_keys = d.get('api_keys', [])
        if not isinstance(incoming_keys, list) or any(
            not isinstance(k, dict) or '…' in str(k.get('key', ''))
            for k in incoming_keys
        ):
            d['api_keys'] = old.get('api_keys', [])  # keep originals from DB
        save_settings(d)
        invalidate_settings_cache()
    if d.get('esb') != old.get('esb'):
        try:
            from cluster_state import bump_epoch
            bump_epoch('esb')
            from routes.esb import _mem, _mem_lock
            with _mem_lock:
                _mem.clear()
        except Exception:
            pass

    old_sig = normalize_signal_monitor_settings(old.get('signal_monitor'))
    new_sig = normalize_signal_monitor_settings(d.get('signal_monitor'))
    if any(old_sig.get(k) != new_sig.get(k) for k in SIGNAL_THRESHOLD_KEYS):
        try:
            recompute_port_states(new_sig, notify=False)
        except Exception:
            import logging
            logging.getLogger(__name__).exception("signal_monitor port recompute failed")
    if new_sig['event_retention_days'] < old_sig['event_retention_days']:
        try:
            prune_events(new_sig['event_retention_days'])
        except Exception:
            import logging
            logging.getLogger(__name__).exception("signal event prune failed")
    if new_sig['retention_days'] < old_sig['retention_days']:
        try:
            prune_signal_history(new_sig['retention_days'])
        except Exception:
            import logging
            logging.getLogger(__name__).exception("signal_monitor prune failed")

    from olt_service.ownership import flask_owns_olt_connections

    # OLT pools and rogue polling belong to exactly one process. When the
    # standalone service owns OLT sessions, Flask must not mutate its local CM.
    if flask_owns_olt_connections():
        _apply_local_olt_runtime_settings(old, d)
        signal_monitor.configure_from_settings(d)
    else:
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            rpc = OltReadOnlyRpcAdapter(timeout=30.0)
            olt_keys = ("olts", "olt_credentials", "olt_pool_size")
            if any(old.get(key) != d.get(key) for key in olt_keys):
                rpc.monitor_reconcile_pools()
            rogue_keys = ("rogue_enabled", "rogue_check_interval")
            if any(old.get(key) != d.get(key) for key in rogue_keys):
                rpc.uncfg_configure()
            if old.get("bras") != d.get("bras"):
                rpc.bras_connect()
            if old.get("oxidized") != d.get("oxidized"):
                rpc.oxidized_configure()
            if old.get("signal_monitor") != d.get("signal_monitor"):
                rpc.signals_configure()
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "OLT service runtime settings reconciliation failed")
            return jsonify({
                'error': 'OLT service unavailable; settings were saved',
                'settings_saved': True,
            }), 503

    if flask_owns_olt_connections():
        cm.stop_oxidized_timer()
        oxd = d.get('oxidized', {})
        if isinstance(oxd, dict) and oxd.get('auto_sync') and oxd.get('url'):
            try:
                interval = max(60, min(86400, int(oxd.get('auto_sync_interval', 3600))))
            except (TypeError, ValueError):
                interval = 3600
            cm.start_oxidized_timer(interval)
    return jsonify({'ok': True})


def _apply_local_olt_runtime_settings(old: dict, d: dict) -> None:
    """Apply OLT pool and rogue timer changes only in Flask-owner mode."""
    # Reset pools for OLTs whose credentials changed
    old_creds_global = old.get('olt_credentials', {})
    new_creds_global = d.get('olt_credentials', {})
    global_user_changed = old_creds_global.get('username') != new_creds_global.get('username')
    global_pw_changed = old_creds_global.get('password') != new_creds_global.get('password')

    old_olts = {o['host']: o for o in old.get('olts', []) if o.get('host')}
    for olt in d.get('olts', []):
        host = olt.get('host', '')
        if not host:
            continue
        old_olt = old_olts.get(host, {})
        # Check if per-OLT or global credentials changed
        pw_changed = olt.get('password') != old_olt.get('password')
        user_changed = olt.get('username') != old_olt.get('username')
        inherited_changed = (
            (global_pw_changed and not olt.get('password'))
            or (global_user_changed and not olt.get('username'))
        )
        if (pw_changed or user_changed or inherited_changed
                or (olt.get('pool_size') or d.get('olt_pool_size', 1)) != (old_olt.get('pool_size') or old.get('olt_pool_size', 1))):
            cm.reset_olt_pool(host)

    # Close pools for OLTs removed from settings
    current_hosts = [o['host'] for o in d.get('olts', []) if o.get('host')]
    cm.close_removed_olt_pools(current_hosts)
    cm.stop_rogue_timer()
    if d.get('rogue_enabled'):
        cm.start_rogue_timer(d.get('rogue_check_interval', 300))


@settings_bp.get('/api/olts')
@login_required
def olts_list():
    s = load_settings()
    return jsonify({'olts': [{'name': o['name'], 'host': o['host']} for o in s['olts']]})


@settings_bp.post('/api/db/test')
@login_required
@admin_required
def db_test():
    """Test current DB connection from settings."""
    ok, msg = test_db_connection()
    return jsonify({'ok': ok, 'message': msg})


# ─── AUDIT LOG ────────────────────────────────────────────────────────────────

@settings_bp.get('/api/audit')
@login_required
@admin_required
def audit_list():
    try:
        page = max(1, int(request.args.get('page', 1)))
        per  = min(500, max(1, int(request.args.get('per_page', 100))))
    except (TypeError, ValueError):
        page, per = 1, 100
    search = request.args.get('search', '')
    user_f = request.args.get('username', '')
    action_f = request.args.get('action', '')
    olt_f  = request.args.get('olt', '')
    df     = request.args.get('date_from', '')
    dt_    = request.args.get('date_to', '')

    where, params = [], []
    if search:
        where.append('(username LIKE ? OR action LIKE ? OR olt LIKE ? OR detail LIKE ?)')
        params += [f'%{search}%'] * 4
    if user_f:
        where.append('username=?'); params.append(user_f)
    if action_f:
        where.append('action LIKE ?'); params.append(f'%{action_f}%')
    if olt_f:
        where.append('olt LIKE ?'); params.append(f'%{olt_f}%')
    if df:
        where.append('timestamp>=?'); params.append(df)
    if dt_:
        where.append('timestamp<=?'); params.append(dt_ + ' 23:59:59')

    ws = ('WHERE ' + ' AND '.join(where)) if where else ''

    try:
        with db_conn() as db:
            total_row = fetchall(db, f'SELECT COUNT(*) AS n FROM audit_log {ws}', params)
            total = total_row[0]['n'] if total_row else 0
            rows  = fetchall(db,
                f'SELECT * FROM audit_log {ws} ORDER BY timestamp DESC LIMIT ? OFFSET ?',
                params + [per, (page - 1) * per])
        return jsonify({'total': total, 'page': page, 'per_page': per, 'items': rows})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500
