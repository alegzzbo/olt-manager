"""Single-consumer Redis Streams -> Flask-SocketIO event bridge."""
from __future__ import annotations

import json
import logging
import os
import signal
import socket
import time
import uuid
from typing import Any

from olt_rpc.events import ALLOWED_EVENTS

log = logging.getLogger("olt_event_bridge")


class EventBridge:
    def __init__(self, redis_client: Any, socketio: Any, *,
                 stream: str = "olt:events:v1", group: str = "olt:event-bridge:v1",
                 consumer: str | None = None, dead_letter_stream: str = "olt:events:dead:v1",
                 batch_size: int = 50, block_ms: int = 5000,
                 reclaim_idle_ms: int = 30000):
        self.redis = redis_client
        self.socketio = socketio
        self.stream = stream
        self.group = group
        self.consumer = consumer or f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self.dead_letter_stream = dead_letter_stream
        self.batch_size = batch_size
        self.block_ms = block_ms
        self.reclaim_idle_ms = reclaim_idle_ms
        self._stop = False
        self._last_claim = "0-0"
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        try:
            self.redis.xgroup_create(self.stream, self.group, id="0-0", mkstream=True)
        except Exception as exc:
            if "BUSYGROUP" not in str(exc):
                raise
        self._started = True

    def stop(self, *_args) -> None:
        # Signal only: the current emit/ack transaction is allowed to finish.
        # run_forever returns after the blocking XREADGROUP call wakes.
        self._stop = True

    def _ack_delete(self, message_id: str) -> None:
        pipe = self.redis.pipeline(transaction=True)
        pipe.xack(self.stream, self.group, message_id)
        pipe.xdel(self.stream, message_id)
        pipe.execute()

    def _dead_letter(self, message_id: str, fields: dict, reason: str) -> None:
        self.redis.xadd(self.dead_letter_stream, {
            "source_id": message_id,
            "reason": reason[:160],
            "fields": json.dumps(fields, ensure_ascii=False, default=str)[:8192],
            "created_at": str(time.time()),
        }, maxlen=1000, approximate=True)
        self._ack_delete(message_id)

    def process(self, message_id: str, fields: dict) -> bool:
        event = fields.get("event")
        raw_data = fields.get("data", "{}")
        room = fields.get("room") or None
        if event not in ALLOWED_EVENTS:
            self._dead_letter(message_id, fields, "event_not_allowlisted")
            return False
        try:
            data = json.loads(raw_data)
            if not isinstance(data, (dict, list, str, int, float, bool)) and data is not None:
                raise ValueError("unsupported JSON payload")
            if room is not None and (
                    not isinstance(room, str) or len(room) > 128
                    or any(ord(c) < 32 for c in room)
                    or not (room == "operators" or
                            (room.startswith("user:") and len(room) > 5))):
                raise ValueError("invalid room")
        except (TypeError, ValueError, json.JSONDecodeError):
            self._dead_letter(message_id, fields, "invalid_payload")
            return False

        # A crash between emit and XACK can cause redelivery. This is deliberately
        # at-least-once; expose the stream ID so clients can ignore duplicate updates.
        if isinstance(data, dict):
            data = dict(data)
            data.setdefault("_relay_event_id", str(message_id))
        self.socketio.emit(event, data, to=room) if room else self.socketio.emit(event, data)
        self._ack_delete(message_id)
        return True

    def _process_batch(self, batches) -> int:
        done = 0
        for _stream, messages in batches or []:
            for message_id, fields in messages:
                if self._stop:
                    return done
                if self.process(message_id, fields):
                    done += 1
        return done

    def _claim_pending(self):
        try:
            claimed = self.redis.xautoclaim(
                self.stream, self.group, self.consumer,
                min_idle_time=self.reclaim_idle_ms,
                start_id=self._last_claim, count=self.batch_size,
            )
            self._last_claim = claimed[0]
            return claimed[1]
        except Exception as exc:
            # XAUTOCLAIM was added in Redis 6.2. XPENDING + XCLAIM provides
            # equivalent recovery on older supported Redis deployments.
            if "unknown command" not in str(exc).lower() and "syntax" not in str(exc).lower():
                raise
            pending = self.redis.xpending_range(
                self.stream, self.group, min="-", max="+",
                count=self.batch_size, idle=self.reclaim_idle_ms,
            )
            ids = [row.get("message_id") for row in pending
                   if isinstance(row, dict) and row.get("message_id")]
            if not ids:
                return []
            return self.redis.xclaim(
                self.stream, self.group, self.consumer,
                self.reclaim_idle_ms, ids,
            ) or []

    def run_forever(self) -> None:
        self.start()
        # Recover messages left pending by a previous bridge process.
        while not self._stop:
            try:
                messages = self._claim_pending()
                if messages:
                    self._process_batch([(self.stream, messages)])
                    continue
                batches = self.redis.xreadgroup(
                    self.group, self.consumer, {self.stream: ">"},
                    count=self.batch_size, block=self.block_ms,
                )
                self._process_batch(batches)
            except Exception as exc:
                if "NOGROUP" in str(exc):
                    log.warning("event bridge stream/group missing after Redis restart; recreating group")
                    self._started = False
                    try:
                        self.start()
                    except Exception:
                        log.exception("event bridge group recreation failed")
                        time.sleep(1.0)
                    continue
                log.exception("event bridge iteration failed; pending events retained")
                time.sleep(1.0)


def main() -> None:
    import redis
    from flask_socketio import SocketIO

    redis_url = os.environ.get("OLT_REDIS_STREAM_URL", "redis://127.0.0.1:6379/2")
    socketio_url = os.environ.get("OLT_SOCKETIO_REDIS_URL", "redis://127.0.0.1:6379/1")
    channel = os.environ.get("OLT_SOCKETIO_CHANNEL", "olt-manager")
    stream = os.environ.get("OLT_REDIS_EVENT_STREAM", "olt:events:v1")
    client = redis.Redis.from_url(redis_url, decode_responses=True,
                                  socket_connect_timeout=2, socket_timeout=10,
                                  health_check_interval=30)
    sio = None
    bridge = None
    try:
        client.ping()
        sio = SocketIO(message_queue=socketio_url, channel=channel)
        bridge = EventBridge(client, sio, stream=stream)
        signal.signal(signal.SIGTERM, bridge.stop)
        signal.signal(signal.SIGINT, bridge.stop)
        log.info("starting event bridge: stream=%s group=%s consumer=%s", stream,
                 bridge.group, bridge.consumer)
        bridge.run_forever()
    finally:
        if bridge is not None:
            bridge.stop()
        # Socket.IO's Redis manager owns a separate queue connection. Close it
        # through its public close() hook when the installed backend exposes one.
        if sio is not None:
            manager = getattr(getattr(sio, "server", None), "manager", None)
            manager_close = getattr(manager, "close", None)
            if callable(manager_close):
                try:
                    manager_close()
                except Exception:
                    log.exception("Socket.IO manager close failed")
        try:
            client.close()
        except Exception:
            log.exception("Redis Streams client close failed")


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("OLT_LOG_LEVEL", "INFO"))
    main()
