"""Shared multi-worker coordination primitives backed by Redis.

When Redis state is not configured (legacy single-worker mode, SQLite, Podman
without Redis, or isolated unit tests), helpers return None / behave as no-ops
so callers fall back seamlessly to existing in-process state.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Callable

log = logging.getLogger(__name__)

_PREFIX = "oltman:state:"
_CONTROL_CHANNEL = "oltman:state:ctrl"
_SENDER_PID: int | None = None
_SENDER_UID: str = ""


def _sender_id() -> str:
    """PID-safe sender token (regenerated after fork / gunicorn --preload)."""
    global _SENDER_PID, _SENDER_UID
    pid = os.getpid()
    if _SENDER_PID != pid or not _SENDER_UID:
        _SENDER_PID = pid
        _SENDER_UID = f"{pid}-{uuid.uuid4().hex[:8]}"
    return _SENDER_UID

_client_lock = threading.Lock()
_client_url: str | None = None
_client: Any = None

_sub_lock = threading.Lock()
_sub_thread: threading.Thread | None = None
_sub_url: str | None = None
_sub_stop = threading.Event()

_UNLOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""

_SLIDING_RL_LUA = """
local rl_key = KEYS[1]
local blk_key = KEYS[2]
local now = tonumber(ARGV[1])
local window = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local block_sec = tonumber(ARGV[4])
local member = ARGV[5]

if block_sec > 0 then
    local ttl = redis.call('ttl', blk_key)
    if ttl and ttl > 0 then
        return {0, ttl}
    end
end

redis.call('zremrangebyscore', rl_key, '-inf', now - window)
local count = redis.call('zcard', rl_key)
if count >= limit then
    local oldest = redis.call('zrange', rl_key, 0, 0, 'WITHSCORES')
    local oldest_ts = tonumber(oldest[2]) or now
    local span = (block_sec > 0) and block_sec or window
    local retry = math.floor(span - (now - oldest_ts))
    if retry < 1 then retry = 1 end
    if block_sec > 0 then
        redis.call('set', blk_key, '1', 'EX', retry)
    end
    return {0, retry}
end

redis.call('zadd', rl_key, now, member)
redis.call('expire', rl_key, math.max(1, math.ceil(window) + 5))
return {1, 0}
"""

_COOLDOWN_LUA = """
local key = KEYS[1]
local ttl_sec = tonumber(ARGV[1])
local ok = redis.call('set', key, '1', 'NX', 'EX', ttl_sec)
if ok then
    return {1, 0}
end
local rem = redis.call('ttl', key)
if not rem or rem < 1 then rem = 1 end
return {0, rem}
"""


def _state_redis_url() -> str:
    return (
        os.environ.get("OLT_REDIS_STATE_URL")
        or os.environ.get("OLT_REDIS_STREAM_URL")
        or ""
    ).strip()


def get_redis():
    """Return a shared Redis client when Redis coordination is configured."""
    global _client_url, _client
    url = _state_redis_url()
    if not url:
        return None
    with _client_lock:
        if _client is not None and _client_url == url:
            return _client
        try:
            import redis
        except ImportError:
            return None
        _client = redis.Redis.from_url(
            url,
            decode_responses=True,
            socket_connect_timeout=1.5,
            socket_timeout=2.0,
        )
        _client_url = url
        return _client


def get_epoch(name: str) -> int | None:
    """Return shared monotonic counter for *name*, or None if Redis is unused."""
    r = get_redis()
    if r is None:
        return None
    try:
        raw = r.get(f"{_PREFIX}epoch:{name}")
        return int(raw) if raw is not None else 0
    except Exception as exc:
        log.debug("cluster_state.get_epoch(%s) failed: %s", name, exc)
        return None


def bump_epoch(name: str) -> int | None:
    """Increment shared counter for *name*, returning new value or None."""
    r = get_redis()
    if r is None:
        return None
    try:
        return int(r.incr(f"{_PREFIX}epoch:{name}"))
    except Exception as exc:
        log.debug("cluster_state.bump_epoch(%s) failed: %s", name, exc)
        return None


def try_dist_lock(name: str, *, ttl_sec: int = 300) -> tuple[bool, str | None]:
    """Acquire a non-blocking Redis lock; returns (True, None) when Redis is absent."""
    r = get_redis()
    if r is None:
        return True, None
    token = f"{_sender_id()}:{uuid.uuid4().hex}"
    try:
        acquired = r.set(f"{_PREFIX}lock:{name}", token, nx=True, ex=max(1, int(ttl_sec)))
        return (True, token) if acquired else (False, None)
    except Exception as exc:
        log.warning("cluster_state.try_dist_lock(%s) failed: %s", name, exc)
        return False, None


def release_dist_lock(name: str, token: str | None) -> None:
    """Release lock only if still owned by *token*."""
    if not token:
        return
    r = get_redis()
    if r is None:
        return
    try:
        r.eval(_UNLOCK_LUA, 1, f"{_PREFIX}lock:{name}", token)
    except Exception as exc:
        log.debug("cluster_state.release_dist_lock(%s) failed: %s", name, exc)


@contextmanager
def dist_lock(name: str, *, ttl_sec: int = 30, wait_sec: float = 10.0):
    """Best-effort blocking Redis lock; yields cleanly without blocking single-worker mode."""
    r = get_redis()
    if r is None:
        yield False
        return
    token = f"{_sender_id()}:{uuid.uuid4().hex}"
    key = f"{_PREFIX}lock:{name}"
    deadline = time.monotonic() + max(0.0, wait_sec)
    acquired = False
    while True:
        try:
            if r.set(key, token, nx=True, ex=max(1, int(ttl_sec))):
                acquired = True
                break
        except Exception as exc:
            log.warning("cluster_state.dist_lock(%s) failed: %s", name, exc)
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)
    try:
        yield acquired
    finally:
        if acquired:
            release_dist_lock(name, token)


def check_sliding_rate_limit(
    bucket: str, limit: int, window_sec: int, *, block_sec: int = 0
) -> tuple[bool, int] | None:
    """Atomic sliding-window check in Redis, or None if Redis is unused/unavailable."""
    r = get_redis()
    if r is None:
        return None
    try:
        member = f"{time.time():.6f}:{uuid.uuid4().hex[:8]}"
        res = r.eval(
            _SLIDING_RL_LUA,
            2,
            f"{_PREFIX}rl:{bucket}",
            f"{_PREFIX}rlblk:{bucket}",
            f"{time.time():.6f}",
            str(window_sec),
            str(limit),
            str(block_sec),
            member,
        )
        return bool(int(res[0])), int(res[1])
    except Exception as exc:
        log.debug("cluster_state.rate_limit(%s) failed: %s", bucket, exc)
        return None


def clear_rate_limit(bucket: str) -> None:
    r = get_redis()
    if r is None:
        return
    try:
        r.delete(f"{_PREFIX}rl:{bucket}", f"{_PREFIX}rlblk:{bucket}")
    except Exception as exc:
        log.debug("cluster_state.clear_rate_limit(%s) failed: %s", bucket, exc)


def claim_cooldown(key: str, cooldown_sec: int) -> tuple[bool, int] | None:
    """Atomically claim a per-key cooldown in Redis, or None if Redis is unused."""
    r = get_redis()
    if r is None:
        return None
    if cooldown_sec <= 0:
        return True, 0
    try:
        res = r.eval(_COOLDOWN_LUA, 1, f"{_PREFIX}cd:{key}", str(int(cooldown_sec)))
        return bool(int(res[0])), int(res[1])
    except Exception as exc:
        log.debug("cluster_state.claim_cooldown(%s) failed: %s", key, exc)
        return None


def release_cooldown(key: str) -> None:
    r = get_redis()
    if r is None:
        return
    try:
        r.delete(f"{_PREFIX}cd:{key}")
    except Exception as exc:
        log.debug("cluster_state.release_cooldown(%s) failed: %s", key, exc)


def publish_control(event: str, payload: dict) -> bool:
    """Publish a lightweight control message to all web workers via Redis Pub/Sub."""
    r = get_redis()
    if r is None:
        return False
    try:
        msg = json.dumps({"event": event, "payload": payload, "sender": _sender_id()},
                         ensure_ascii=False)
        r.publish(_CONTROL_CHANNEL, msg)
        return True
    except Exception as exc:
        log.debug("cluster_state.publish_control(%s) failed: %s", event, exc)
        return False


def _new_pubsub_redis(url: str):
    """Dedicated Redis client for blocking Pub/Sub without a short socket_timeout."""
    try:
        import redis
    except ImportError:
        return None
    return redis.Redis.from_url(
        url,
        decode_responses=True,
        socket_connect_timeout=2.0,
        socket_timeout=None,
        health_check_interval=30,
    )


def stop_control_subscriber(timeout: float) -> None:
    _sub_stop.set()
    thread = _sub_thread
    if thread is not None:
        thread.join(timeout)
        if thread.is_alive():
            raise TimeoutError('Redis control subscriber did not stop')


def start_control_subscriber(handlers: dict[str, Callable[[dict], None]]) -> bool:
    """Start a background daemon listener on Redis control Pub/Sub if configured."""
    global _sub_thread, _sub_url
    url = _state_redis_url()
    r = get_redis()
    if r is None or not url:
        return False
    with _sub_lock:
        if _sub_thread is not None and _sub_thread.is_alive() and _sub_url == url:
            return True

        def _loop():
            while not _sub_stop.is_set():
                sub_url = _state_redis_url()
                if not sub_url:
                    return
                sub_client = None
                ps = None
                try:
                    sub_client = _new_pubsub_redis(sub_url)
                    if sub_client is None:
                        return
                    ps = sub_client.pubsub(ignore_subscribe_messages=True)
                    ps.subscribe(_CONTROL_CHANNEL)
                    while not _sub_stop.is_set():
                        raw = ps.get_message(timeout=0.25)
                        if not isinstance(raw, dict) or raw.get("type") != "message":
                            continue
                        try:
                            data = json.loads(raw.get("data") or "{}")
                        except ValueError:
                            continue
                        if data.get("sender") == _sender_id():
                            continue
                        fn = handlers.get(data.get("event"))
                        if fn:
                            try:
                                fn(data.get("payload") or {})
                            except Exception:
                                log.exception("control handler failed for %s", data.get("event"))
                except Exception as exc:
                    log.debug("cluster_state subscriber reconnect: %s", exc)
                    _sub_stop.wait(1.0)
                finally:
                    if ps is not None:
                        try:
                            ps.close()
                        except Exception:
                            pass
                    if sub_client is not None:
                        try:
                            sub_client.close()
                        except Exception:
                            pass

        _sub_thread = threading.Thread(target=_loop, daemon=True, name="cluster-ctrl")
        _sub_url = url
        _sub_thread.start()
        return True
