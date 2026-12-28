"""Socket registry with local and cross-worker Redis Pub/Sub revocation."""
import logging
import time
from threading import Event, RLock, Thread

lock = RLock()
clients = {}
_clocks = {}
_watcher = None
_stop = Event()


def forget_client(sid):
    with lock:
        clients.pop(sid, None)
        _clocks.pop(sid, None)


def _update_activity(payload):
    with lock:
        for sid, (login_id, started, active) in _clocks.items():
            if login_id == payload['login_id']:
                _clocks[sid] = login_id, started, max(active, payload['at'])


def note_activity(login_id, at):
    from cluster_state import publish_control
    data = {'login_id': login_id, 'at': at}
    _update_activity(data)
    publish_control('session_activity', data)


def _expire_sessions(socketio):
    from auth import session_deadline, session_policy
    policy = session_policy()
    now = time.time()
    with lock:
        for sid, (_, started, active) in list(_clocks.items()):
            if now >= session_deadline(started, active, policy):
                socketio.server.disconnect(sid, namespace='/')
                forget_client(sid)


def _watch_sessions(socketio):
    global _watcher
    while not _stop.wait(2):
        with lock:
            if not _clocks:
                _watcher = None
                return
        try:
            _expire_sessions(socketio)
        except Exception:
            logging.getLogger(__name__).exception('Socket.IO session expiry check failed')


def stop_session_watcher(timeout):
    _stop.set()
    watcher = _watcher
    if watcher is not None:
        watcher.join(timeout)
        if watcher.is_alive():
            raise TimeoutError('session watcher did not stop')


def watch_session(socketio, sid, session):
    """Track logins independently even when one user has multiple devices."""
    global _watcher
    with lock:
        _clocks[sid] = session['login_id'], session['login_at'], session['active_at']
        if _watcher is None or not _watcher.is_alive():
            _watcher = Thread(target=_watch_sessions, args=(socketio,), name='session-expiry', daemon=True)
            _watcher.start()


def revoke_local_user(socketio, username):
    with lock:
        server = getattr(socketio, "server", None)
        for sid, name in list(clients.items()):
            if name == username:
                if server is not None:
                    server.disconnect(sid, namespace='/')
                forget_client(sid)


def revoke_user(socketio, username, *, broadcast: bool = True):
    revoke_local_user(socketio, username)
    if broadcast and username:
        from cluster_state import publish_control
        publish_control("revoke_user", {"username": username})


def start_control_subscriber(socketio) -> bool:
    """Subscribe this worker to Redis socket revocation broadcasts."""
    from cluster_state import start_control_subscriber as _start_sub
    return _start_sub({
        "session_activity": _update_activity,
        "revoke_user": lambda payload: revoke_local_user(
            socketio, str((payload or {}).get("username") or "")
        ),
    })
