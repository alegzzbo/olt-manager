"""Redis Streams-backed Socket.IO event relay for the OLT connection service.

Synchronous by design: ConnectionManager exposes a synchronous ``_sio.emit``
interface. Redis failures are logged and counted, never allowed to break OLT
monitoring or equipment operations.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any

from olt_rpc_events import ALLOWED_EVENTS

log = logging.getLogger(__name__)


class RedisStreamEventRelay:
    def __init__(self, redis_client: Any | None = None, *,
                 redis_url: str | None = None,
                 stream: str | None = None,
                 max_event_bytes: int = 64 * 1024):
        if not 256 <= max_event_bytes <= 1024 * 1024:
            raise ValueError("max_event_bytes must be between 256 and 1 MiB")
        owns_redis = redis_client is None
        if redis_client is None:
            try:
                import redis
            except ImportError as exc:
                raise RuntimeError("install redis package to enable durable event relay") from exc
            redis_client = redis.Redis.from_url(
                redis_url or os.environ.get("OLT_REDIS_STREAM_URL", "redis://127.0.0.1:6379/2"),
                decode_responses=True, socket_connect_timeout=1.0, socket_timeout=1.0,
                health_check_interval=30,
            )
        self.redis = redis_client
        self._owns_redis = owns_redis
        self.stream = stream or os.environ.get("OLT_REDIS_EVENT_STREAM", "olt:events:v1")
        self.max_event_bytes = max_event_bytes
        self._dropped_total = 0
        self._lock = threading.Lock()
        self._lifecycle = threading.Condition()
        self._active_emits = 0
        self._closing = False
        self._closed = False

    @property
    def dropped_total(self) -> int:
        with self._lock:
            return self._dropped_total

    @property
    def closed(self) -> bool:
        with self._lifecycle:
            return self._closed

    def close(self, timeout: float = 5.0) -> None:
        """Reject new emits, drain active XADD calls, then close an owned client.

        Injected Redis clients remain caller-owned. A timed-out close remains in
        CLOSING and may be resumed by calling close() again.
        """
        deadline = time.monotonic() + max(0.0, float(timeout))
        with self._lifecycle:
            if self._closed:
                return
            self._closing = True
            while self._active_emits:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Redis event relay still has active emits")
                self._lifecycle.wait(remaining)
        if self._owns_redis:
            close = getattr(self.redis, "close", None)
            if callable(close):
                close()
        with self._lifecycle:
            self._closed = True
            self._lifecycle.notify_all()

    def emit(self, event: str, data=None, **kwargs) -> str | None:
        if event not in ALLOWED_EVENTS:
            raise ValueError("event is not allowed for Redis relay")
        try:
            payload = json.dumps(data if data is not None else {}, ensure_ascii=False,
                                 allow_nan=False, separators=(",", ":"))
            encoded = payload.encode("utf-8")
            if len(encoded) > self.max_event_bytes:
                raise ValueError("event payload is too large")
            room = kwargs.get("to") or kwargs.get("room")
            if room is not None and (
                    not isinstance(room, str) or len(room) > 128
                    or any(ord(c) < 32 for c in room)
                    or not (room == "operators" or
                            (room.startswith("user:") and len(room) > 5))):
                raise ValueError("invalid Socket.IO room")
        except (TypeError, UnicodeError) as exc:
            raise ValueError("event payload must be JSON serializable") from exc

        fields = {"event": event, "data": payload, "room": room or "",
                  "created_at": str(time.time())}
        with self._lifecycle:
            if self._closing or self._closed:
                return None
            self._active_emits += 1
        try:
            try:
                return self.redis.xadd(self.stream, fields, maxlen=10000, approximate=True)
            except Exception as exc:
                # Never let a Redis outage break an OLT poll/command. Operators can
                # alert on this counter/log; events are not falsely reported durable.
                with self._lock:
                    self._dropped_total += 1
                    dropped = self._dropped_total
                log.error("Redis event enqueue failed (event=%s, dropped_total=%d): %s",
                          event, dropped, type(exc).__name__)
                return None
        finally:
            with self._lifecycle:
                self._active_emits -= 1
                self._lifecycle.notify_all()

    def poll(self, *, cursor: str | int = "0-0", instance_id: str | None = None,
             limit: int = 100) -> dict:
        """Read persisted events after a Redis Stream ID for Flask-side fan-out."""
        if isinstance(cursor, bool) or not isinstance(cursor, (str, int)):
            raise ValueError("cursor must be a Redis stream ID")
        cursor = str(cursor)
        if cursor == "0":
            cursor = "0-0"
        if len(cursor) > 64 or not __import__("re").fullmatch(r"\d+-\d+", cursor):
            raise ValueError("invalid Redis stream cursor")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("limit must be between 1 and 200")
        try:
            batches = self.redis.xread({self.stream: cursor}, count=limit, block=1)
        except Exception as exc:
            log.error("Redis event poll failed: %s", type(exc).__name__)
            return {"instance_id": self.stream, "events": [],
                    "next_cursor": cursor, "dropped_total": self.dropped_total,
                    "unavailable": True}
        events = []
        next_cursor = cursor
        for _stream, entries in batches or []:
            for event_id, fields in entries:
                try:
                    payload = json.loads(fields.get("data") or "{}")
                except (TypeError, ValueError):
                    payload = {}
                events.append({"seq": str(event_id), "event": fields.get("event"),
                               "data": payload, "room": fields.get("room") or None})
                next_cursor = str(event_id)
        return {"instance_id": self.stream, "events": events,
                "next_cursor": next_cursor, "dropped_total": self.dropped_total}
