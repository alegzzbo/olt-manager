import json
import unittest
from unittest.mock import Mock

from olt_redis_events import RedisStreamEventRelay
from olt_event_bridge import EventBridge


class FakePipeline:
    def __init__(self, redis): self.redis = redis; self.calls = []
    def xack(self, *args): self.calls.append(("xack", args)); return self
    def xdel(self, *args): self.calls.append(("xdel", args)); return self
    def execute(self): self.redis.pipeline_calls.append(self.calls); return [1, 1]


class FakeRedis:
    def __init__(self): self.entries = []; self.pipeline_calls = []; self.dead = []
    def xadd(self, stream, fields, **kwargs):
        if stream.endswith(":dead:v1"): self.dead.append((stream, fields)); return "dead-1"
        self.entries.append((f"{len(self.entries)+1}-0", fields)); return self.entries[-1][0]
    def pipeline(self, transaction=True): return FakePipeline(self)
    def xgroup_create(self, *args, **kwargs): return None
    def xautoclaim(self, *args, **kwargs): return ["0-0", [], []]
    def xpending_range(self, *args, **kwargs): return []
    def xclaim(self, *args, **kwargs): return []


class Delta3BTests(unittest.TestCase):
    def test_relay_writes_allowlisted_event_to_stream(self):
        r = FakeRedis(); relay = RedisStreamEventRelay(r)
        event_id = relay.emit("rogue_update", {"total": 3}, to="operators")
        self.assertEqual(event_id, "1-0")
        self.assertEqual(r.entries[0][1]["room"], "operators")
        self.assertEqual(json.loads(r.entries[0][1]["data"]), {"total": 3})

    def test_relay_rejects_unapproved_event(self):
        relay = RedisStreamEventRelay(FakeRedis())
        with self.assertRaises(ValueError): relay.emit("shell", {})

    def test_relay_does_not_break_callers_when_redis_is_down(self):
        r = Mock(); r.xadd.side_effect = OSError("offline")
        relay = RedisStreamEventRelay(r)
        self.assertIsNone(relay.emit("incident_new", {"id": 1}))
        self.assertEqual(relay.dropped_total, 1)

    def test_bridge_emits_and_acknowledges(self):
        r = FakeRedis(); sio = Mock()
        bridge = EventBridge(r, sio)
        ok = bridge.process("1-0", {"event": "incident_new", "data": '{"id":1}', "room": "operators"})
        self.assertTrue(ok)
        sio.emit.assert_called_once_with("incident_new", {
            "id": 1, "_relay_event_id": "1-0"}, to="operators")
        self.assertEqual([x[0] for x in r.pipeline_calls[0]], ["xack", "xdel"])

    def test_bridge_emits_without_room(self):
        r = FakeRedis(); sio = Mock(); bridge = EventBridge(r, sio)
        bridge.process("2-0", {"event": "bad_signal", "data": '{"sn":"abc"}', "room": ""})
        sio.emit.assert_called_once_with("bad_signal", {
            "sn": "abc", "_relay_event_id": "2-0"})

    def test_bridge_dead_letters_unknown_event(self):
        r = FakeRedis(); sio = Mock(); bridge = EventBridge(r, sio)
        ok = bridge.process("3-0", {"event": "dangerous", "data": '{}', "room": ''})
        self.assertFalse(ok); sio.emit.assert_not_called(); self.assertEqual(len(r.dead), 1)

    def test_bridge_rejects_arbitrary_socketio_room(self):
        r = FakeRedis(); sio = Mock(); bridge = EventBridge(r, sio)
        ok = bridge.process("5-0", {
            "event": "copy_progress", "data": '{"msg":"x"}', "room": "admin"
        })
        self.assertFalse(ok)
        sio.emit.assert_not_called()
        self.assertEqual(len(r.dead), 1)

    def test_old_redis_pending_recovery_uses_xpending_and_xclaim(self):
        class OldRedis(FakeRedis):
            def __init__(self):
                super().__init__()
                self.claimed = []
            def xautoclaim(self, *args, **kwargs):
                raise RuntimeError("unknown command 'XAUTOCLAIM'")
            def xpending_range(self, *args, **kwargs):
                return [{"message_id": "7-0"}]
            def xclaim(self, *args):
                self.claimed.append(args[-1])
                return [("7-0", {"event": "incident_new", "data": '{"id":7}', "room": "operators"})]
        r = OldRedis()
        bridge = EventBridge(r, Mock())
        claimed = bridge._claim_pending()
        self.assertEqual([x[0] for x in claimed], ["7-0"])
        self.assertEqual(r.claimed, [["7-0"]])

    def test_bridge_keeps_pending_if_socketio_publish_fails(self):
        r = FakeRedis(); sio = Mock(); sio.emit.side_effect = OSError("redis pubsub down")
        bridge = EventBridge(r, sio)
        with self.assertRaises(OSError):
            bridge.process("4-0", {"event": "rogue_update", "data": '{}', "room": ''})
        self.assertEqual(r.pipeline_calls, [])


if __name__ == "__main__": unittest.main()
