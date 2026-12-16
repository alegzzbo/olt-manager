"""Socket registry with local and cross-worker Redis Pub/Sub revocation."""
from threading import RLock

lock = RLock()
clients = {}


def revoke_local_user(socketio, username):
    with lock:
        server = getattr(socketio, "server", None)
        for sid, name in list(clients.items()):
            if name == username:
                if server is not None:
                    server.disconnect(sid, namespace='/')
                clients.pop(sid, None)


def revoke_user(socketio, username, *, broadcast: bool = True):
    revoke_local_user(socketio, username)
    if broadcast and username:
        from cluster_state import publish_control
        publish_control("revoke_user", {"username": username})


def start_control_subscriber(socketio) -> bool:
    """Subscribe this worker to Redis socket revocation broadcasts."""
    from cluster_state import start_control_subscriber as _start_sub
    return _start_sub({
        "revoke_user": lambda payload: revoke_local_user(
            socketio, str((payload or {}).get("username") or "")
        ),
    })
