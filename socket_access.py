"""Single-worker socket registry. Revocation is serialized with room admission."""
from threading import RLock

lock = RLock()
clients = {}


def revoke_user(socketio, username):
    with lock:
        for sid, name in list(clients.items()):
            if name == username:
                socketio.server.disconnect(sid, namespace='/')
                clients.pop(sid, None)
