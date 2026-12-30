"""
OLT Manager — Flask application factory.

Deployment options:
  1. Development:   python app.py
  2. Production:    gunicorn -k gthread -w 1 --threads 8 -b 0.0.0.0:5000 'app:create_app()'

Why gthread and NOT gevent/eventlet:
  - ConnectionManager uses a real asyncio event loop in a daemon thread.
  - gevent monkey-patches asyncio and breaks the CM loop.
  - gthread (OS threads) + async_mode='threading' works cleanly with CM.
  - Only 1 worker process — CM is a process-level singleton with live Telnet sessions.
"""
import hashlib
import os
import threading

from envutil import load_dotenv
load_dotenv()

from flask import Flask
from flask_socketio import SocketIO
from config import SECRET_KEY as _CONFIG_SECRET

socketio = SocketIO()
log = __import__('logging').getLogger(__name__)


_static_hashes: dict = {}  # cached at startup

def _file_hash(path: str, length: int = 8) -> str:
    try:
        mt = os.stat(path).st_mtime_ns
    except Exception:
        return 'dev'
    c = _static_hashes.get(path)
    if c and c[0] == mt:                 # file unchanged → cached hash
        return c[1]
    try:
        with open(path, 'rb') as f:
            h = hashlib.md5(f.read(), usedforsecurity=False).hexdigest()[:length]
    except Exception:
        h = 'dev'
    _static_hashes[path] = (mt, h)
    return h


# ─── Simple API rate limiter ─────────────────────────────────────────────────
import collections as _collections
import time as _time_m
_api_rl: dict = {}  # {ip: deque of timestamps}
_api_rl_lock = __import__('threading').Lock()
_api_rl_req_count = 0          # total requests seen (for periodic cleanup)
_API_RL_MAX     = 60           # requests
_API_RL_WIN     = 60           # per N seconds
_API_RL_CLEANUP = 200          # run cleanup every N requests regardless of map size

def check_api_rate_limit(ip: str, limit: int = _API_RL_MAX) -> bool:
    """Returns True if request is allowed."""
    from cluster_state import check_sliding_rate_limit
    shared = check_sliding_rate_limit(f'api:{ip}', limit, _API_RL_WIN)
    if shared is not None:
        return shared[0]
    global _api_rl_req_count
    now = _time_m.time()
    with _api_rl_lock:
        _api_rl_req_count += 1
        # Periodic cleanup: remove IPs with no recent activity every 200 requests
        # (previously only ran when map exceeded 1000 entries, allowing unbounded growth)
        if _api_rl_req_count % _API_RL_CLEANUP == 0:
            stale = [k for k, v in _api_rl.items() if not v or now - v[-1] > _API_RL_WIN * 2]
            for k in stale:
                del _api_rl[k]
        dq = _api_rl.setdefault(ip, _collections.deque())
        while dq and now - dq[0] > _API_RL_WIN:
            dq.popleft()
        if len(dq) >= limit:
            return False
        dq.append(now)
        return True


def safe_error(e: Exception) -> str:
    """In debug mode return full error, in production return generic message."""
    import os
    try:
        from connection_manager import OltUnreachable
        from cli_safe import UnsafeCommand
        if isinstance(e, (OltUnreachable, UnsafeCommand)):
            return str(e)          # понятное сообщение, не прячем
    except ImportError:
        pass
    if os.environ.get('FLASK_DEBUG') or os.environ.get('OLT_DEBUG'):
        return str(e)
    # Log full error but return safe message
    import logging
    logging.getLogger(__name__).debug(f'Suppressed error detail: {e}')
    return 'Внутренняя ошибка сервера'


# Значения-заглушки из старых config.py/примеров и env: ключом считаться не могут.
_PLACEHOLDER_SECRETS = {'', 'olt-mgr-change-me', 'olt-mgr-v4-change-me', 'change-me', 'changeme'}


def _get_or_create_secret() -> str:
    """SECRET_KEY: env OLT_SECRET → config.SECRET_KEY → ключ в БД (создаётся при первом запуске)."""
    import os, secrets
    for src, key in (('OLT_SECRET', os.environ.get('OLT_SECRET', '').strip()),
                     ('config.SECRET_KEY', (_CONFIG_SECRET or '').strip())):
        if key and key.lower() not in _PLACEHOLDER_SECRETS:
            return key
    try:
        from cluster_state import dist_lock
        from db import invalidate_settings_cache, load_settings, save_setting_key
        with dist_lock('secret_key_init', ttl_sec=15, wait_sec=10.0):
            invalidate_settings_cache()
            s = load_settings()
            if str(s.get('_secret_key', '')).startswith('enc:'):
                raise RuntimeError('Не удалось расшифровать ключ сессий, проверьте OLT_ENCRYPT_KEY')
            if s.get('_secret_key'):
                return s['_secret_key']
            key = secrets.token_hex(32)
            save_setting_key('_secret_key', key)
            log.info('SECRET_KEY сгенерирован и сохранён в БД (для продакшена задайте OLT_SECRET)')
            return key
    except Exception as e:
        log.warning(f'SECRET_KEY не удалось сохранить в БД ({e!r}): ключ временный, '
                    f'сессии сбросятся при перезапуске')
        return secrets.token_hex(32)


def create_app() -> Flask:
    from db import load_settings, db_type
    from olt_service.ownership import assert_multiworker_configuration_valid
    assert_multiworker_configuration_valid(db_backend=db_type())
    from connection_manager import cm

    # ── Logging setup ─────────────────────────────────────────────────────────
    import logging as _logging
    from config import LOG_LEVEL
    _logging.basicConfig(
        level=LOG_LEVEL,
        format='%(asctime)s %(levelname)s %(name)s: %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
    )
    _logging.getLogger('werkzeug').setLevel(_logging.WARNING)
    _logging.getLogger('engineio').setLevel(_logging.WARNING)
    _logging.getLogger('socketio').setLevel(_logging.WARNING)

    app = Flask(__name__)

    @app.after_request
    def _olt_ownership_violation_response(response):
        # Some legacy route handlers catch broad Exception and would otherwise
        # downgrade OltOwnershipError to HTTP 500. Preserve the fail-closed API
        # contract regardless of the route's local error handling.
        from flask import g, jsonify, make_response
        if getattr(g, "olt_ownership_violation", False):
            return make_response(jsonify({
                "error": "OLT access is owned by the Connection Service; RPC is required"
            }), 503)
        if getattr(g, "olt_rpc_unavailable", False):
            return make_response(jsonify({
                "error": "OLT Connection Service is unavailable; no local fallback was attempted"
            }), 503)
        return response

    # Auto-generate and persist SECRET_KEY so sessions survive restarts
    app.secret_key = _get_or_create_secret()

    # Клиентский IP: X-Forwarded-For принимается только от доверенных прокси.
    # OLT_TRUSTED_PROXIES = число прокси перед приложением (за nginx — 1; напрямую — 0).
    # Иначе заголовок подделывается и снимает лимиты запросов и подбора пароля.
    try:
        _n_proxies = max(0, int(os.environ.get('OLT_TRUSTED_PROXIES', '0') or 0))
    except ValueError:
        _n_proxies = 0
    if _n_proxies:
        from werkzeug.middleware.proxy_fix import ProxyFix
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=_n_proxies, x_proto=_n_proxies,
                                x_host=0, x_port=0, x_prefix=0)

    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    app.config['TEMPLATES_AUTO_RELOAD'] = bool(
        os.environ.get('FLASK_DEBUG') or os.environ.get('OLT_DEBUG')
        or os.environ.get('OLT_TEMPLATE_RELOAD') == '1'
    )
    # Set OLT_HTTPS=1 in environment when the app is served behind HTTPS
    app.config['SESSION_COOKIE_SECURE'] = os.environ.get('OLT_HTTPS', '0') == '1'

    # Лимит тела: 2 МБ для всех; импорт Telegram (multipart) — до 256 МБ, но только после входа.
    # Вызывается первым: лимит должен действовать до любого чтения тела (в т.ч. get_json ниже).
    _BIG_UPLOAD_PATHS = {'/api/address/import'}

    @app.before_request
    def _body_limit():
        from flask import request, session
        if request.path in _BIG_UPLOAD_PATHS and 'user' in session:
            request.max_content_length = 256 * 1024 * 1024
        else:
            request.max_content_length = 2 * 1024 * 1024

    @app.errorhandler(413)
    def _too_large(e):
        from flask import jsonify
        return jsonify(error='Слишком большой запрос'), 413

    # Normalize C620 interface fields in JSON, query strings and path arguments.
    # Credentials, descriptions and other opaque values must stay unchanged.
    iface_fields = frozenset({
        'onu', 'onu_addr', 'onu_iface', 'onu_port', 'olt_port', 'pon_port',
        'port', 'ports', 'selected_port', 'source_port', 'target_port', 'new_port',
    })

    @app.before_request
    def _canon_iface_names():
        from flask import request, jsonify
        from validators import canon_iface

        def walk(o, field=None, depth=0):
            if depth > 64:
                raise ValueError('json too deep')
            if isinstance(o, str):
                return canon_iface(o) if field in iface_fields else o
            if isinstance(o, list):
                for i, v in enumerate(o):
                    o[i] = walk(v, field, depth + 1)
            elif isinstance(o, dict):
                for k, v in o.items():
                    o[k] = walk(v, k, depth + 1)
            return o

        if request.view_args:
            for k in iface_fields.intersection(request.view_args):
                request.view_args[k] = canon_iface(request.view_args[k])
        if request.is_json:
            try:
                body = request.get_json(silent=True)
                if isinstance(body, (dict, list)):
                    walk(body)          # in place — get_json() result is cached
            except (RecursionError, ValueError):
                return jsonify(error='Некорректный JSON'), 400
        fields = iface_fields.intersection(request.args)
        if fields:
            args = request.args.copy()
            for k in fields:
                args.setlist(k, [canon_iface(v) for v in args.getlist(k)])
            request.args = args

    # Restrict users with role == 'installer' strictly to /installer and allowed APIs
    @app.before_request
    def _installer_role_guard():
        from flask import request, session, redirect, url_for, jsonify
        from auth import refresh_session
        path = request.path
        if path.startswith('/static/'):
            return
        refresh_session()           # удалённый пользователь / смена роли действуют сразу
        if session.get('role') != 'installer':
            return
        allowed_exact = {'/installer', '/myip', '/login', '/api/auth/login', '/api/auth/logout', '/api/auth/me',
                         '/api/auth/activity', '/api/v1/olt/unconfigured', '/api/v1/myip'}
        if path in allowed_exact:
            return
        if path.startswith('/api/v1/onu/') and (path.endswith('/register-auto') or path.endswith('/signal')):
            return
        if path.startswith('/api/'):
            return jsonify({'ok': False, 'error': 'Forbidden — доступ запрещён для роли installer'}), 403
        return redirect(url_for('pages.installer'))

    def _valid_api_key(key) -> bool:
        from flask import g
        key = (key or '').strip()
        if not key:
            return False
        cached = getattr(g, '_api_key_valid_cache', None)
        if cached is not None and cached[0] == key:
            return cached[1]
        try:
            from routes.api_v1 import _resolve_api_key
            res = bool(_resolve_api_key(key))
        except Exception:
            res = False
        g._api_key_valid_cache = (key, res)
        return res

    # API rate limiting
    @app.before_request
    def _rate_limit():
        from flask import request, jsonify, session
        # Exempt login and SSE streams
        exempt = ('/api/auth/login',)
        if request.path.startswith('/api/') and request.path not in exempt:
            # Valid integration keys and verified operator sessions use higher
            # quotas than unauthenticated IPs so multi-tab polling and batch
            # Socket.IO incident updates do not cause false 429 bursts.
            key = (request.headers.get('X-API-Key') or '').strip()
            ip = request.remote_addr or ''
            if key and _valid_api_key(key):
                import hashlib
                bucket = 'key:' + hashlib.sha256(key.encode()).hexdigest()
                allowed = check_api_rate_limit(bucket, limit=300)
            elif session.get('user'):
                bucket = f"user:{session.get('user')}:{ip}"
                allowed = check_api_rate_limit(bucket, limit=240)
            else:
                allowed = check_api_rate_limit(ip)
            if not allowed:
                return jsonify({'error': 'Слишком много запросов'}), 429

    @app.before_request
    def _csrf_check():
        """CSRF protection: browser requests must send X-Requested-With header."""
        from flask import request, jsonify
        if request.method not in ('POST', 'PUT', 'DELETE', 'PATCH'):
            return
        # Only check /api/ routes, not socket.io or other paths
        if not request.path.startswith('/api/'):
            return
        # Exempt login endpoint
        if request.path in ('/api/auth/login',):
            return
        # API key requests exempt — только с валидным ключом
        if request.headers.get('X-API-Key'):
            if _valid_api_key(request.headers.get('X-API-Key')):
                return
            return jsonify({'error': 'Invalid or disabled API key'}), 401
        # Browser requests must include X-Requested-With
        if request.headers.get('X-Requested-With') != 'XMLHttpRequest':
            return jsonify({'error': 'CSRF check failed'}), 403

    # Security headers
    @app.after_request
    def _security_headers(response):
        response.headers.setdefault('X-Frame-Options', 'SAMEORIGIN')
        response.headers.setdefault('X-Content-Type-Options', 'nosniff')
        response.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
        response.headers.setdefault('Content-Security-Policy',
            "default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
            "connect-src 'self' ws: wss:;")
        # Long-lived cache for versioned static assets (main.js?v=..., style.css?v=...)
        # The ?v=hash cache-buster ensures clients always get fresh content after deploys.
        from flask import request as _rq
        path = _rq.path
        if path.startswith('/static/') and _rq.args.get('v') and response.status_code == 200:
            response.headers['Cache-Control'] = 'public, max-age=31536000, immutable'
        return response
    # Upper bound for signed cookies. auth.refresh_session enforces the live
    # setting. A background response must never overwrite a newer activity cookie.
    from auth import LoginSessionInterface, MAX_SESSION_MINUTES
    app.session_interface = LoginSessionInterface()
    app.config['PERMANENT_SESSION_LIFETIME'] = __import__('datetime').timedelta(minutes=MAX_SESSION_MINUTES)
    app.config['SESSION_REFRESH_EACH_REQUEST'] = False
    app.config['MAX_CONTENT_LENGTH'] = 2 * 1024 * 1024    # по умолчанию 2 МБ; import Telegram — см. _body_limit

    cm._sio = socketio

    base = os.path.dirname(os.path.abspath(__file__))

    @app.context_processor
    def static_ver():
        return {
            'ver_js':  _file_hash(os.path.join(base, 'static', 'js',  'main.js')),
            'ver_session': _file_hash(os.path.join(base, 'static', 'js', 'session.js')),
            'ver_css': _file_hash(os.path.join(base, 'static', 'css', 'style.css')),
        }

    @app.get('/api/version')
    def _api_version():
        return {
            'js':   _file_hash(os.path.join(base, 'static', 'js', 'main.js')),
            'css':  _file_hash(os.path.join(base, 'static', 'css', 'style.css')),
            'html': _file_hash(os.path.join(base, 'templates', 'index.html')),
        }

    from routes.address     import address_bp
    from routes.esb         import esb_bp
    from routes.bras       import bras_bp
    from routes.diag       import diag_bp
    from routes.reg        import reg_bp
    from routes.copy_onu   import copy_bp
    from routes.rogue      import rogue_bp
    from routes.migrations import mig_bp
    from routes.settings   import settings_bp
    from routes.pages      import pages_bp
    from routes.api_v1     import api_v1
    from routes.zabbix     import zabbix_bp
    from routes.oxidized   import oxidized_bp
    from routes.incidents  import incidents_bp
    from routes.monitor    import monitor_bp
    from routes.signals    import signals_bp
    from auth import auth_bp

    for bp in (auth_bp, address_bp, esb_bp, bras_bp, diag_bp, reg_bp, copy_bp,
               rogue_bp, mig_bp, settings_bp, pages_bp, api_v1, zabbix_bp,
               oxidized_bp, incidents_bp, monitor_bp, signals_bp):
        app.register_blueprint(bp)

    # ── One-time background init (safe under gunicorn --preload or not) ──────
    app.extensions['olt_stop_background'] = _stop_background
    _do_background_init(cm, load_settings)

    # ── SocketIO — threading mode, compatible with CM asyncio loop ───────────
    from flask import jsonify as _jsonify
    from crypto import CryptoUnavailable

    @app.errorhandler(CryptoUnavailable)
    def err_crypto_unavailable(e):
        return _jsonify(error='Секреты не сохранены. Проверьте OLT_ENCRYPT_KEY и cryptography.'), 503

    @app.errorhandler(400)
    def err_400(e): return _jsonify(error=str(e.description)), 400

    @app.errorhandler(401)
    def err_401(e): return _jsonify(error='Unauthorized'), 401

    @app.errorhandler(403)
    def err_403(e): return _jsonify(error='Forbidden'), 403

    @app.errorhandler(404)
    def err_404(e): return _jsonify(error='Not found'), 404

    @app.errorhandler(500)
    def err_500(e):
        import logging as _logging
        _logging.getLogger(__name__).exception('Unhandled 500')
        return _jsonify(error='Внутренняя ошибка сервера'), 500

    # CORS: allow same origin + any origins configured via OLT_CORS_ORIGINS env
    _cors_origins = os.environ.get('OLT_CORS_ORIGINS', '').strip()
    _cors_list = [o.strip() for o in _cors_origins.split(',') if o.strip()] if _cors_origins else []
    socketio.init_app(
        app,
        cors_allowed_origins=_cors_list or None,  # None = same origin only
        async_mode='threading',   # must match gunicorn worker: gthread
        message_queue=os.environ.get('OLT_SOCKETIO_REDIS_URL') or None,
        channel=os.environ.get('OLT_SOCKETIO_CHANNEL', 'olt-manager'),
    )
    from socket_access import start_control_subscriber
    start_control_subscriber(socketio)

    # Redis Streams are consumed by the dedicated olt-event-bridge service;
    # do not start a competing consumer in each Gunicorn worker.

    @socketio.on('connect')
    def _sio_connect(auth_data=None):
        from auth import refresh_session
        from flask import session as _sess, request as _req
        from flask_socketio import join_room
        from socket_access import lock, clients, watch_session
        with lock:
            u = refresh_session()
            if u is None or u.get('role') not in ('admin', 'user'):
                return False
            uname = _sess.get('user')
            if not uname:
                return False
            join_room(f'user:{uname}')
            join_room('operators')
            clients[_req.sid] = uname
            watch_session(socketio, _req.sid, _sess)

    @socketio.on('disconnect')
    def _sio_disconnect(reason=None):
        from flask import request as _req
        from socket_access import forget_client
        forget_client(_req.sid)

    # Flask must not open OLT sessions when the standalone Connection Service
    # is the configured owner. BRAS and HTTP startup remain unaffected.
    from olt_service.ownership import flask_olt_warmup_enabled, flask_olt_health_enabled
    # Warm OLT Telnet pools after (re)start so reload doesn't slow the first request.
    # Disable with OLT_WARMUP=0.
    if flask_olt_warmup_enabled():
        import threading

        def _warmup():
            try:
                if _stopping.wait(2):
                    return
                from olt_driver import _get_olt_cfg_cache
                from connection_manager import cm
                seen, cfgs = set(), []
                for c in _get_olt_cfg_cache().values():
                    if c.get('host') and c.get('username') and c['host'] not in seen:
                        seen.add(c['host'])
                        cfgs.append(c)
                cm.warmup_olts(cfgs)
            except Exception as e:
                __import__("logging").getLogger(__name__).warning(f'OLT warmup skipped: {e!r}')

        threading.Thread(target=_warmup, name='olt-warmup', daemon=True).start()

    # Heartbeat: TCP/23 каждые 10с; dead после 2 неудач -> мгновенные отказы вместо зависаний.
    # Отключить: OLT_HEALTH=0.
    if os.environ.get('OLT_HEALTH', '1') != '0':
        from olt_service.ownership import flask_olt_health_enabled, olt_rpc_route_enabled
        if flask_olt_health_enabled() or not olt_rpc_route_enabled("OLT_RPC_ROUTING"):
            def _health_targets():
                from db import load_settings
                from olt_service.ownership import flask_olt_health_enabled, olt_rpc_route_enabled
                s = load_settings()
                # Never probe OLTs or BRAS from Flask once the standalone
                # Connection Service owns them.
                t = ([{'kind': 'olt', 'name': o.get('name'), 'host': (o.get('host') or '').strip()}
                      for o in s.get('olts', []) if o.get('host')]
                     if flask_olt_health_enabled() else [])
                if not olt_rpc_route_enabled("OLT_RPC_ROUTING"):
                    t += [{'kind': 'bras', 'name': b.get('name'), 'host': (b.get('host') or '').strip()}
                          for b in s.get('bras', []) if b.get('host')]
                return t
            from connection_manager import cm as _cm
            _cm.start_health(_health_targets)

    return app


_init_done = threading.Event()
_stopping = threading.Event()


def _stop_background(remaining):
    """Run after gthread drains requests, only in the exiting web process."""
    from cluster_state import stop_control_subscriber
    from connection_manager import cm
    from incidents import stop_background
    from routes.copy_onu import wait_for_local_copies
    from socket_access import stop_session_watcher
    from olt_service.signal_monitor import signal_monitor

    _stopping.set()
    # Local transfers return a task ID before they finish. cm.shutdown()
    # cancels background tasks, so let those writes finish first.
    if not wait_for_local_copies(remaining):
        log.warning('Web shutdown: local ONU transfer still active at deadline')
    if not _init_done.wait(1):
        log.warning('Web shutdown: background initialization still pending')
    for stop, timeout in ((stop_session_watcher, 1), (stop_control_subscriber, 1),
                          (stop_background, 3), (signal_monitor.stop, 3), (cm.shutdown, 5)):
        try:
            stop(timeout=timeout)
        except Exception:
            log.exception('Web shutdown: failed to stop %s', stop.__name__)


def _do_background_init(cm, load_settings):
    """
    Run DB init + BRAS/OLT warm-up in a daemon thread so gunicorn
    doesn't time out waiting for first worker request.
    Guard with Event so only one worker does it (under --preload it
    runs once in the master; without --preload each worker runs once —
    that's fine since they each have their own CM instance).
    """
    def _init():
        try:
            from db import init_db, migrate_db, ensure_default_users, schema_init_lock
            from incidents import ensure_tables, start_background
            from olt_service.signal_monitor import ensure_signal_tables, signal_monitor
            with schema_init_lock():
                init_db()
                migrate_db()
                ensure_default_users()
                ensure_tables()
                ensure_signal_tables()
            if _stopping.is_set():
                return
            start_background()

            s = load_settings()

            from olt_driver import get_olt_config
            from olt_service.ownership import (
                flask_owns_olt_connections, flask_olt_rogue_timer_enabled,
                olt_rpc_route_enabled,
            )
            if s.get('bras') and not olt_rpc_route_enabled("OLT_RPC_ROUTING"):
                try:
                    cm.init_bras(s['bras'])
                except Exception as e:
                    log.warning(f'BRAS init: {e}')

            # OLT pool warmup is already handled with bounded concurrency by
            # the 'olt-warmup' thread in create_app() when flask_olt_warmup_enabled().

            if s.get('rogue_enabled') and flask_olt_rogue_timer_enabled():
                cm.start_rogue_timer(
                    s.get('rogue_check_interval', 300),
                )

            if flask_owns_olt_connections():
                signal_monitor.configure_from_settings(s)
                oxd = s.get('oxidized', {})
                if oxd.get('auto_sync') and oxd.get('url'):
                    cm.start_oxidized_timer(
                        int(oxd.get('auto_sync_interval', 3600))
                    )
        except Exception as e:
            log.error(f'background_init: {e}')
        finally:
            _init_done.set()

    threading.Thread(target=_init, daemon=True, name='bg-init').start()


def main():
    """Direct run — development only."""
    app = create_app()
    _init_done.wait(timeout=30)
    socketio.run(app, host='0.0.0.0', port=5000, debug=False,
                 allow_unsafe_werkzeug=True)


if __name__ == '__main__':
    main()
