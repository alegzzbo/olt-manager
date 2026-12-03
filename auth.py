"""
Authentication — Flask session-based, role decorators, user CRUD.
Roles:
  admin — full access (settings, user management + everything below)
  user  — BRAS search, diagnostics, registration, copy/migrate ONU, migrations log
"""
from functools import wraps
from flask import Blueprint, jsonify, request, session, redirect, url_for
from werkzeug.security import generate_password_hash, check_password_hash
from db import load_users, save_users
import time
import threading

auth_bp = Blueprint('auth', __name__, url_prefix='/api/auth')


# ─── LOGIN RATE LIMITER ───────────────────────────────────────────────────────
# In-memory: {ip: [timestamp, ...]}  — no Redis needed for a single-instance app

_login_attempts: dict[str, list[float]] = {}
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
    _last_cleanup = now

LOGIN_MAX_ATTEMPTS = 10   # per window
LOGIN_WINDOW_SEC   = 300  # 5 minutes
LOGIN_BLOCK_SEC    = 600  # block for 10 minutes after exceeding


def _check_rate_limit(ip: str) -> tuple[bool, int]:
    """Returns (allowed, retry_after_seconds)."""
    _cleanup_rate_limit()
    now = time.time()
    with _login_lock:
        attempts = _login_attempts.get(ip, [])
        # Keep only attempts within the window
        attempts = [t for t in attempts if now - t < LOGIN_WINDOW_SEC]

        if len(attempts) >= LOGIN_MAX_ATTEMPTS:
            # Still within block window?
            oldest = attempts[0]
            retry_after = int(LOGIN_BLOCK_SEC - (now - oldest))
            if retry_after > 0:
                _login_attempts[ip] = attempts
                return False, retry_after

        attempts.append(now)
        _login_attempts[ip] = attempts
        return True, 0


def _clear_rate_limit(ip: str) -> None:
    with _login_lock:
        _login_attempts.pop(ip, None)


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
        if 'user' not in session:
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
        if 'user' not in session:
            return jsonify({'error': 'Unauthorized'}), 401
        u = load_users().get(session['user'], {})
        if u.get('role') != 'admin':
            return jsonify({'error': 'Forbidden — требуются права администратора'}), 403
        return f(*args, **kwargs)
    return decorated


# ─── ROUTES ───────────────────────────────────────────────────────────────────

@auth_bp.post('/login')
@csrf_protected
def login():
    ip = request.headers.get('X-Forwarded-For', request.remote_addr or '').split(',')[0].strip()

    allowed, retry_after = _check_rate_limit(ip)
    if not allowed:
        return jsonify({
            'error': f'Слишком много попыток входа. Попробуйте через {retry_after} сек.'
        }), 429

    d = request.json or {}
    username = d.get('username', '').strip()
    password = d.get('password', '')
    users = load_users()
    user = users.get(username)
    if not user or not check_password_hash(user['password'], password):
        return jsonify({'error': 'Неверный логин или пароль'}), 401

    # Successful login — prevent session fixation, clear rate limit
    _clear_rate_limit(ip)
    session.clear()   # invalidate any pre-existing session
    session.permanent = True
    session['user'] = username
    session['role'] = user['role']
    redir = '/installer' if user['role'] == 'installer' else '/'
    return jsonify({'ok': True, 'user': username, 'role': user['role'], 'redirect': redir})

@auth_bp.post('/logout')
def logout():
    session.clear()
    return jsonify({'ok': True})


@auth_bp.get('/me')
def me():
    if 'user' not in session:
        return jsonify({'error': 'not logged in'}), 401
    return jsonify({'user': session['user'], 'role': session['role']})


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
    d = request.json or {}
    action = d.get('action')
    target = d.get('username', '').strip()
    if not target:
        return jsonify({'error': 'Пустое имя пользователя'}), 400

    users = load_users()

    if action == 'add':
        if target in users:
            return jsonify({'error': 'Пользователь уже существует'}), 400
        pw = d.get('password', '')
        if not pw:
            return jsonify({'error': 'Пароль обязателен'}), 400
        if len(pw) < 6:
            return jsonify({'error': 'Пароль минимум 6 символов'}), 400
        users[target] = {
            'password': generate_password_hash(pw),
            #'role': d.get('role', 'user'),
            'role': d.get('role') if d.get('role') in ('admin', 'user', 'installer') else 'user',
        }

    elif action == 'change_password':
        if target not in users:
            return jsonify({'error': 'Пользователь не найден'}), 404
        pw = d.get('password', '')
        if len(pw) < 6:
            return jsonify({'error': 'Пароль минимум 6 символов'}), 400
        users[target]['password'] = generate_password_hash(pw)

    elif action == 'change_role':
        if target not in users:
            return jsonify({'error': 'Пользователь не найден'}), 404
        if target == 'admin' and d.get('role') != 'admin':
            return jsonify({'error': 'Нельзя снять роль у admin'}), 400
        new_role = d.get('role', 'user')
        if new_role not in ('admin', 'user', 'installer'):
            return jsonify({'error': 'Недопустимая роль'}), 400
        users[target]['role'] = new_role

    elif action == 'delete':
        if target == 'admin':
            return jsonify({'error': 'Нельзя удалить admin'}), 400
        users.pop(target, None)

    else:
        return jsonify({'error': f'Неизвестное действие: {action}'}), 400

    save_users(users)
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
    d    = request.json or {}
    key  = d.get('key', '').strip()
    val  = d.get('value')
    if not key:
        return jsonify({'error': 'key required'}), 400
    # Whitelist of allowed pref keys
    allowed = {'theme', 'notify_uncfg'}
    if key not in allowed:
        return jsonify({'error': f'Unknown pref key: {key}'}), 400
    set_user_pref(session['user'], key, val)
    return jsonify({'ok': True})
