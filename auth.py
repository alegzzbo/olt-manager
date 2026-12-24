"""
Authentication — Flask session-based, role decorators, user CRUD.
Roles:
  admin — full access (settings, user management + everything below)
  user  — BRAS search, diagnostics, registration, copy/migrate ONU, migrations log
"""
from datetime import datetime, timezone
from functools import wraps
from flask import Blueprint, g, has_request_context, jsonify, request, session, redirect, url_for
from flask.sessions import SecureCookieSessionInterface
from werkzeug.security import generate_password_hash, check_password_hash
from db import load_users, save_users
import time
import threading
import hashlib
import hmac
import secrets

auth_bp = Blueprint('auth', __name__, url_prefix='/api/auth')
DEFAULT_SESSION_MINUTES = 24 * 60
MAX_SESSION_MINUTES = 30 * DEFAULT_SESSION_MINUTES
SESSION_MODES = ('idle', 'absolute')


def session_policy():
    from db import load_settings
    settings = load_settings()
    mode = settings.get('session_timeout_mode', 'idle')
    minutes = settings.get('session_timeout_min', DEFAULT_SESSION_MINUTES)
    if type(minutes) is not int or not 1 <= minutes <= MAX_SESSION_MINUTES:
        minutes = DEFAULT_SESSION_MINUTES
    return (mode if mode in SESSION_MODES else 'idle'), minutes * 60


def session_deadline(login_at, active_at, policy):
    mode, seconds = policy
    return (login_at if mode == 'absolute' else active_at) + seconds


class LoginSessionInterface(SecureCookieSessionInterface):
    """Keep the browser cookie expiry aligned with the server-side deadline."""

    def get_expiration_time(self, app, session):
        if not session.permanent or 'login_at' not in session:
            return super().get_expiration_time(app, session)
        policy = getattr(g, 'session_policy', None) if has_request_context() else None
        deadline = session_deadline(session['login_at'], session['active_at'], policy or session_policy())
        return datetime.fromtimestamp(deadline, timezone.utc)


def _start_session_clock():
    session['login_id'] = secrets.token_hex(16)
    session['login_at'] = session['active_at'] = time.time()
    g.session_policy = session_policy()
    session['timeout_policy'] = list(g.session_policy)


def client_ip() -> str:
    """IP клиента. X-Forwarded-For учитывается только через ProxyFix (OLT_TRUSTED_PROXIES)."""
    return request.remote_addr or ''


def refresh_session():
    """Сверить сессию с БД: удалённый пользователь теряет доступ сразу, смена роли действует
    без перелогина. Возвращает запись пользователя или None.
    Пустой ответ БД (сбой) сессию не стирает — запрос просто отклоняется."""
    name = session.get('user')
    if not name:
        return None
    if has_request_context():
        cached = getattr(g, '_refreshed_session_cache', None)
        if cached is not None and cached[0] == name:
            return cached[1]
    if 'login_at' not in session:
        # A pre-upgrade persistent cookie has no trustworthy login timestamp.
        if session.permanent:
            session.clear()
            return None
        _start_session_clock()
    else:
        g.session_policy = session_policy()
    if time.time() >= session_deadline(session['login_at'], session['active_at'], g.session_policy):
        session.clear()
        return None
    users = load_users()
    if not users:
        return None
    u = users.get(name)
    if not u:
        session.clear()
        if has_request_context():
            g._refreshed_session_cache = (name, None)
        return None
    stamp = session.get('password_stamp')
    if u.get('password') and (not isinstance(stamp, str) or not hmac.compare_digest(stamp, _password_stamp(u))):
        session.clear()
        if has_request_context():
            g._refreshed_session_cache = (name, None)
        return None
    if session.get('role') != u.get('role'):
        session['role'] = u.get('role', 'user')
    if has_request_context():
        g._refreshed_session_cache = (name, u)
    return u


def _password_stamp(user: dict) -> str:
    from flask import current_app
    key = current_app.secret_key
    if isinstance(key, str):
        key = key.encode()
    return hmac.new(key, user.get('password', '').encode(), hashlib.sha256).hexdigest()


def _json_dict() -> dict | None:
    d = request.get_json(silent=True)
    return d if isinstance(d, dict) else None


_DUMMY_HASH = None


def _dummy_check(password: str) -> None:
    """Выравнивает время ответа для несуществующего логина (защита от перебора имён)."""
    global _DUMMY_HASH
    if _DUMMY_HASH is None:
        _DUMMY_HASH = generate_password_hash('dummy-password')
    check_password_hash(_DUMMY_HASH, password)


# ─── LOGIN RATE LIMITER ───────────────────────────────────────────────────────
# In-memory: {ip: [timestamp, ...]}  — no Redis needed for a single-instance app

_login_attempts: dict[str, list[float]] = {}
_login_blocked_until: dict[str, float] = {}
_login_lock = threading.Lock()
_last_cleanup = 0.0


def _cleanup_rate_limit() -> None:
    """Remove entries older than LOGIN_WINDOW_SEC. Called occasionally."""
    global _last_cleanup
    now = time.time()
    if now - _last_cleanup < 60:
        return
    with _login_lock:
        cutoff = now - LOGIN_WINDOW_SEC
        stale = [ip for ip, ts in _login_attempts.items() if not ts or ts[-1] < cutoff]
        for ip in stale:
            del _login_attempts[ip]
        expired = [ip for ip, until in _login_blocked_until.items() if until <= now]
        for ip in expired:
            del _login_blocked_until[ip]
    _last_cleanup = now

LOGIN_MAX_ATTEMPTS = 10   # per window
LOGIN_WINDOW_SEC   = 300  # 5 minutes
LOGIN_BLOCK_SEC    = 600  # block for 10 minutes after exceeding


def _check_rate_limit(ip: str) -> tuple[bool, int]:
    """Returns (allowed, retry_after_seconds)."""
    from cluster_state import check_sliding_rate_limit
    shared = check_sliding_rate_limit(
        f'login:{ip}', LOGIN_MAX_ATTEMPTS, LOGIN_WINDOW_SEC, block_sec=LOGIN_BLOCK_SEC
    )
    if shared is not None:
        return shared
    _cleanup_rate_limit()
    now = time.time()
    with _login_lock:
        blocked_until = _login_blocked_until.get(ip, 0.0)
        if blocked_until > now:
            return False, max(1, int(blocked_until - now))
        elif blocked_until:
            _login_blocked_until.pop(ip, None)

        attempts = _login_attempts.get(ip, [])
        # Keep only attempts within the window
        attempts = [t for t in attempts if now - t < LOGIN_WINDOW_SEC]

        if len(attempts) >= LOGIN_MAX_ATTEMPTS:
            oldest = attempts[0]
            retry_after = max(1, int(LOGIN_BLOCK_SEC - (now - oldest)))
            _login_blocked_until[ip] = now + retry_after
            _login_attempts[ip] = attempts
            return False, retry_after

        attempts.append(now)
        _login_attempts[ip] = attempts
        return True, 0


def _clear_rate_limit(ip: str) -> None:
    from cluster_state import clear_rate_limit
    clear_rate_limit(f'login:{ip}')
    with _login_lock:
        _login_attempts.pop(ip, None)
        _login_blocked_until.pop(ip, None)


# ─── CSRF CHECK ───────────────────────────────────────────────────────────────
# All state-changing API calls must come with Content-Type: application/json
# (browsers cannot send cross-origin JSON without CORS pre-flight).
# Additionally check X-Requested-With for extra safety.

def _is_safe_request() -> bool:
    ct = request.content_type or ''
    return 'application/json' in ct or request.headers.get('X-Requested-With') == 'XMLHttpRequest'


def csrf_protected(f):
    """Decorator — reject state-changing requests without JSON content-type."""
    @wraps(f)
    def decorated(*args, **kwargs):
        if request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
            if not _is_safe_request():
                return jsonify({'error': 'CSRF check failed'}), 403
        return f(*args, **kwargs)
    return decorated


# ─── DECORATORS ───────────────────────────────────────────────────────────────

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if refresh_session() is None:
            if request.is_json or request.method in ('POST', 'PUT', 'PATCH', 'DELETE'):
                return jsonify({'error': 'Unauthorized', 'login_required': True}), 401
            if request.method == 'GET':
                nxt = request.full_path.rstrip('?')   # keep ?module=...&q=... across login
                return redirect(url_for('pages.login_page', next=nxt))
            return redirect(url_for('pages.login_page'))
        return f(*args, **kwargs)
    return decorated


def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        u = refresh_session()
        if u is None:
            return jsonify({'error': 'Unauthorized'}), 401
        if u.get('role') != 'admin':
            return jsonify({'error': 'Forbidden — требуются права администратора'}), 403
        return f(*args, **kwargs)
    return decorated


# ─── ROUTES ───────────────────────────────────────────────────────────────────

@auth_bp.post('/login')
@csrf_protected
def login():
    ip = client_ip()

    allowed, retry_after = _check_rate_limit(ip)
    if not allowed:
        return jsonify({
            'error': f'Слишком много попыток входа. Попробуйте через {retry_after} сек.'
        }), 429

    d = _json_dict()
    if d is None:
        return jsonify({'error': 'Некорректный запрос'}), 400
    username, password = d.get('username', ''), d.get('password', '')
    if not isinstance(username, str) or not isinstance(password, str):
        return jsonify({'error': 'Некорректный запрос'}), 400
    username = username.strip()
    if len(username) > 128 or len(password) > 1024:      # не хэшировать мегабайты
        return jsonify({'error': 'Неверный логин или пароль'}), 401
    users = load_users()
    user = users.get(username)
    if not user:
        _dummy_check(password)
        return jsonify({'error': 'Неверный логин или пароль'}), 401
    if not check_password_hash(user['password'], password):
        return jsonify({'error': 'Неверный логин или пароль'}), 401

    # Successful login — prevent session fixation, clear rate limit
    _clear_rate_limit(ip)
    session.clear()   # invalidate any pre-existing session
    session.permanent = True
    session['user'] = username
    session['role'] = user['role']
    session['password_stamp'] = _password_stamp(user)
    _start_session_clock()
    if has_request_context():
        g._refreshed_session_cache = (username, user)
    redir = '/installer' if user['role'] == 'installer' else '/'
    return jsonify({'ok': True, 'user': username, 'role': user['role'], 'redirect': redir})

def _admin_count(users: dict) -> int:
    return sum(1 for u in users.values() if u.get('role') == 'admin')


def _revoke_sockets(name):
    from socket_access import clients, revoke_user
    from cluster_state import get_redis
    if not clients and get_redis() is None:
        return
    from app import socketio
    revoke_user(socketio, name)


@auth_bp.post('/logout')
def logout():
    name = session.get('user')
    session.clear()
    if has_request_context():
        g._refreshed_session_cache = None
    if name:
        _revoke_sockets(name)
    return jsonify({'ok': True})


@auth_bp.get('/me')
@auth_bp.post('/activity')
@csrf_protected
def me():
    if refresh_session() is None:
        return jsonify({'error': 'not logged in'}), 401
    if session.get('timeout_policy') != list(g.session_policy):
        session['timeout_policy'] = list(g.session_policy)
    if request.method == 'POST' and g.session_policy[0] == 'idle':
        from socket_access import note_activity
        session['active_at'] = time.time()
        note_activity(session['login_id'], session['active_at'])
    expires = session_deadline(session['login_at'], session['active_at'], g.session_policy)
    return jsonify(user=session['user'], role=session['role'], expires_in=max(0, expires - time.time()),
                   timeout_mode=g.session_policy[0])


@auth_bp.get('/users')
@login_required
@admin_required
def users_get():
    users = load_users()
    return jsonify({'users': [
        {'username': k, 'role': v['role']}
        for k, v in users.items()
    ]})


@auth_bp.post('/users')
@login_required
@admin_required
@csrf_protected
def users_post():
    d = _json_dict()
    if d is None or not isinstance(d.get('username', ''), str):
        return jsonify({'error': 'Некорректный запрос'}), 400
    action = d.get('action')
    target = d.get('username', '').strip()
    if not target or len(target) > 128:
        return jsonify({'error': 'Пустое или слишком длинное имя пользователя'}), 400
    if not isinstance(d.get('password', ''), str):
        return jsonify({'error': 'Некорректный пароль'}), 400

    users = load_users()
    me_name = session.get('user')

    if action == 'add':
        if target in users:
            return jsonify({'error': 'Пользователь уже существует'}), 400
        pw = d.get('password', '')
        if not pw:
            return jsonify({'error': 'Пароль обязателен'}), 400
        if len(pw) < 6 or len(pw) > 1024:
            return jsonify({'error': 'Пароль: от 6 до 1024 символов'}), 400
        users[target] = {
            'password': generate_password_hash(pw),
            #'role': d.get('role', 'user'),
            'role': d.get('role') if d.get('role') in ('admin', 'user', 'installer') else 'user',
        }

    elif action == 'change_password':
        if target not in users:
            return jsonify({'error': 'Пользователь не найден'}), 404
        pw = d.get('password', '')
        if len(pw) < 6 or len(pw) > 1024:
            return jsonify({'error': 'Пароль: от 6 до 1024 символов'}), 400
        users[target]['password'] = generate_password_hash(pw)

    elif action == 'change_role':
        if target not in users:
            return jsonify({'error': 'Пользователь не найден'}), 404
        if target == 'admin' and d.get('role') != 'admin':
            return jsonify({'error': 'Нельзя снять роль у admin'}), 400
        new_role = d.get('role', 'user')
        if new_role not in ('admin', 'user', 'installer'):
            return jsonify({'error': 'Недопустимая роль'}), 400
        if (users[target].get('role') == 'admin' and new_role != 'admin'
                and _admin_count(users) <= 1):
            return jsonify({'error': 'Нельзя снять роль у последнего администратора'}), 400
        users[target]['role'] = new_role

    elif action == 'delete':
        if target == 'admin':
            return jsonify({'error': 'Нельзя удалить admin'}), 400
        if target == me_name:
            return jsonify({'error': 'Нельзя удалить самого себя'}), 400
        if users.get(target, {}).get('role') == 'admin' and _admin_count(users) <= 1:
            return jsonify({'error': 'Нельзя удалить последнего администратора'}), 400
        users.pop(target, None)

    else:
        return jsonify({'error': f'Неизвестное действие: {action}'}), 400

    from socket_access import lock
    with lock:
        save_users(users)
        if action in ('change_password', 'change_role', 'delete'):
            _revoke_sockets(target)
    return jsonify({'ok': True})


@auth_bp.get('/prefs')
@login_required
def prefs_get():
    """Return current user preferences (theme, etc.)."""
    from db import get_user_pref
    username = session['user']
    return jsonify({
        'theme': get_user_pref(username, 'theme', 'dark'),
    })


@auth_bp.post('/prefs')
@login_required
@csrf_protected
def prefs_set():
    """Save a user preference. Body: {key, value}"""
    from db import set_user_pref
    d = _json_dict()
    if d is None or not isinstance(d.get('key'), str):
        return jsonify({'error': 'Некорректный запрос'}), 400
    key = d['key'].strip()
    val = d.get('value')
    if not key:
        return jsonify({'error': 'key required'}), 400
    # Whitelist of allowed pref keys and values
    allowed = {'theme'}
    if key not in allowed:
        return jsonify({'error': f'Unknown pref key: {key}'}), 400
    if key == 'theme' and (not isinstance(val, str) or val not in ('dark', 'marine', 'light', 'amber')):
        return jsonify({'error': 'Invalid theme value'}), 400
    set_user_pref(session['user'], key, val)
    return jsonify({'ok': True})
