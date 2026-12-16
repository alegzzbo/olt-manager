"""Coalesce concurrent read operations only; never cache completed results."""
from concurrent.futures import Future
from copy import deepcopy
from threading import Lock

_lock = Lock()
_pending = {}


def read_once(key, operation):
    with _lock:
        future = _pending.get(key)
        leader = future is None
        if leader:
            future = _pending[key] = Future()
    if not leader:
        return deepcopy(future.result())
    try:
        result = operation()
        future.set_result(deepcopy(result))
        return result
    except BaseException as exc:
        future.set_exception(exc)
        raise
    finally:
        with _lock:
            _pending.pop(key, None)
