import asyncio
import sys
import threading
import time
import types
import unittest
from unittest.mock import Mock, patch

sys.modules.setdefault("telnetlib3", types.ModuleType("telnetlib3"))

from connection_manager import ConnectionManager
from olt_redis_events import RedisStreamEventRelay
from olt_event_bridge import EventBridge


class BlockingRedis:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.xadd_calls = 0
        self.closed = False

    def xadd(self, *args, **kwargs):
        self.xadd_calls += 1
        self.entered.set()
        self.release.wait(3)
        return "1-0"

    def close(self):
        self.closed = True


class RelayLifecycleTests(unittest.TestCase):
    def test_close_drains_inflight_emit_and_rejects_new_events(self):
        redis = BlockingRedis()
        relay = RedisStreamEventRelay(redis)
        emitted = []
        worker = threading.Thread(
            target=lambda: emitted.append(relay.emit("incident_new", {"id": 1})))
        worker.start()
        self.assertTrue(redis.entered.wait(1))

        with self.assertRaises(TimeoutError):
            relay.close(timeout=0.02)
        self.assertFalse(relay.closed)
        self.assertIsNone(relay.emit("incident_new", {"id": 2}))
        self.assertEqual(redis.xadd_calls, 1)

        redis.release.set()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(emitted, ["1-0"])
        relay.close(timeout=1)
        self.assertTrue(relay.closed)
        self.assertFalse(redis.closed)  # injected clients remain caller-owned

    def test_owned_redis_client_is_closed_once(self):
        client = Mock()
        fake_redis_module = types.SimpleNamespace(
            Redis=types.SimpleNamespace(from_url=Mock(return_value=client)))
        with patch.dict(sys.modules, {"redis": fake_redis_module}):
            relay = RedisStreamEventRelay()
        relay.close()
        relay.close()
        client.close.assert_called_once_with()
        self.assertTrue(relay.closed)

    def test_manager_retries_after_owned_redis_close_failure(self):
        client = Mock()
        client.close.side_effect = [OSError("temporary close failure"), None]
        fake_redis_module = types.SimpleNamespace(
            Redis=types.SimpleNamespace(from_url=Mock(return_value=client)))
        with patch.dict(sys.modules, {"redis": fake_redis_module}):
            relay = RedisStreamEventRelay()
        manager = ConnectionManager()
        manager._sio = relay
        with self.assertLogs("connection_manager", level="ERROR") as captured:
            with self.assertRaises(OSError):
                manager.shutdown(timeout=3)
        self.assertTrue(any(
            "Redis event relay shutdown failed" in message
            and "temporary close failure" in message
            for message in captured.output
        ))
        self.assertEqual(manager.lifecycle_state, "STOPPING")
        self.assertFalse(relay.closed)
        self.assertTrue(manager._thread.is_alive())

        manager.shutdown(timeout=3)
        self.assertEqual(manager.lifecycle_state, "STOPPED")
        self.assertTrue(relay.closed)
        self.assertEqual(client.close.call_count, 2)

    def test_manager_closes_shared_relay_once_after_shutdown(self):
        redis = Mock()
        relay = RedisStreamEventRelay(redis)
        manager = ConnectionManager()
        manager._sio = relay
        manager._rpc_event_relay = relay
        manager.shutdown(timeout=3)
        self.assertTrue(relay.closed)
        redis.close.assert_not_called()


class BridgeLifecycleTests(unittest.TestCase):
    def test_stop_during_batch_leaves_remaining_messages_pending(self):
        redis = Mock()
        sio = Mock()
        bridge = EventBridge(redis, sio)
        sio.emit.side_effect = lambda *a, **k: bridge.stop()
        batches = [("stream", [
            ("1-0", {"event": "incident_new", "data": '{"id":1}', "room": ""}),
            ("2-0", {"event": "incident_new", "data": '{"id":2}', "room": ""}),
        ])]
        processed = bridge._process_batch(batches)
        self.assertEqual(processed, 1)
        sio.emit.assert_called_once()
        self.assertEqual(redis.pipeline.call_count, 1)

    def test_start_is_idempotent(self):
        redis = Mock()
        bridge = EventBridge(redis, Mock())
        bridge.start()
        bridge.start()
        redis.xgroup_create.assert_called_once_with(
            bridge.stream, bridge.group, id="0-0", mkstream=True)


if __name__ == "__main__":
    unittest.main()
