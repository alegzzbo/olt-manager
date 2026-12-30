"""Bounded service-to-Flask event relay for the local OLT RPC bridge."""
from __future__ import annotations

import json
import threading
import uuid
from collections import deque


ALLOWED_EVENTS = frozenset({
    "rogue_update", "bad_signal", "copy_progress", "copy_read_progress",
    "incident_update", "incident_new", "incident_closed", "health_update",
    "signal_monitor_update", "signal_port_event",
})


class RpcEventRelay:
    """Thread-safe, bounded event buffer.

    ConnectionManager can keep using ``_sio.emit(event, data, to=...)``. The
    relay stores only allowlisted JSON events; a Flask-side poller can forward
    them to its own Socket.IO server. The instance id makes process restarts
    detectable so consumers can reset their cursor rather than silently miss
    all events after a sequence reset.
    """

    def __init__(self, max_events: int = 1000, max_event_bytes: int = 64 * 1024):
        if not isinstance(max_events, int) or not 1 <= max_events <= 10000:
            raise ValueError("max_events must be between 1 and 10000")
        if not isinstance(max_event_bytes, int) or not 256 <= max_event_bytes <= 1024 * 1024:
            raise ValueError("max_event_bytes must be between 256 and 1 MiB")
        self.instance_id = uuid.uuid4().hex
        self.max_event_bytes = max_event_bytes
        self._events = deque(maxlen=max_events)
        self._lock = threading.Lock()
        self._next_seq = 1
        self._dropped_total = 0

    def emit(self, event: str, data=None, **kwargs) -> None:
        if event not in ALLOWED_EVENTS:
            raise ValueError("event is not allowed for RPC relay")
        # Socket.IO's ``to``/``room`` routing is applied by the Flask consumer.
        try:
            payload = json.loads(json.dumps(data if data is not None else {},
                                            ensure_ascii=False, allow_nan=False))
            encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":" )).encode("utf-8")
        except (TypeError, ValueError, UnicodeError) as exc:
            raise ValueError("event payload must be JSON serializable") from exc
        if len(encoded) > self.max_event_bytes:
            raise ValueError("event payload is too large")
        with self._lock:
            if len(self._events) == self._events.maxlen:
                self._dropped_total += 1
            self._events.append({"seq": self._next_seq, "event": event,
                                 "data": payload, "room": kwargs.get("to") or kwargs.get("room")})
            self._next_seq += 1

    def poll(self, *, cursor: int = 0, instance_id: str | None = None, limit: int = 100) -> dict:
        if isinstance(cursor, bool) or not isinstance(cursor, int) or cursor < 0:
            raise ValueError("cursor must be a non-negative integer")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 200:
            raise ValueError("limit must be between 1 and 200")
        with self._lock:
            # A changed instance means the service restarted; old cursors no
            # longer refer to this process' sequence space.
            effective_cursor = cursor if instance_id == self.instance_id else 0
            events = [item for item in self._events if item["seq"] > effective_cursor][:limit]
            next_cursor = events[-1]["seq"] if events else effective_cursor
            return {"instance_id": self.instance_id, "events": list(events),
                    "next_cursor": next_cursor, "dropped_total": self._dropped_total}
