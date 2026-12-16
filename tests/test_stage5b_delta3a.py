import asyncio
import unittest
from unittest.mock import Mock, patch

from olt_rpc_events import RpcEventRelay
from olt_connection_service import build_handlers
from olt_rpc_adapter import OltReadOnlyRpcAdapter


class RpcEventRelayTests(unittest.TestCase):
    def test_only_allowlisted_json_events_are_accepted(self):
        relay = RpcEventRelay()
        relay.emit("rogue_update", {"total": 2}, to="operators")
        with self.assertRaises(ValueError):
            relay.emit("arbitrary_event", {})
        with self.assertRaises(ValueError):
            relay.emit("bad_signal", {"value": object()})

    def test_poll_cursor_and_room_are_preserved(self):
        relay = RpcEventRelay()
        relay.emit("incident_new", {"id": 7}, to="operators")
        first = relay.poll()
        self.assertEqual(first["events"][0]["room"], "operators")
        self.assertEqual(first["next_cursor"], 1)
        second = relay.poll(cursor=first["next_cursor"], instance_id=first["instance_id"])
        self.assertEqual(second["events"], [])

    def test_restart_instance_resets_old_cursor(self):
        relay = RpcEventRelay()
        relay.emit("rogue_update", {"total": 1})
        result = relay.poll(cursor=999, instance_id="old-process")
        self.assertEqual(len(result["events"]), 1)
        self.assertEqual(result["next_cursor"], 1)

    def test_bounded_buffer_reports_dropped_events(self):
        relay = RpcEventRelay(max_events=2)
        for n in range(3):
            relay.emit("bad_signal", {"n": n})
        result = relay.poll()
        self.assertEqual([x["data"]["n"] for x in result["events"]], [1, 2])
        self.assertEqual(result["dropped_total"], 1)

    def test_poll_rejects_invalid_limits(self):
        relay = RpcEventRelay()
        with self.assertRaises(ValueError):
            relay.poll(limit=1000)
        with self.assertRaises(ValueError):
            relay.poll(cursor=-1)


class Stage5BDelta3AHandlersTests(unittest.IsolatedAsyncioTestCase):
    async def test_rpc_handler_exposes_event_poll(self):
        manager = Mock()
        relay = RpcEventRelay()
        relay.emit("copy_progress", {"percent": 50}, to="operators")
        handlers = build_handlers(manager, event_relay=relay)
        result = await handlers["events.poll"]({})
        self.assertEqual(result["events"][0]["event"], "copy_progress")


class Stage5BDelta3AAdapterTests(unittest.TestCase):
    def test_adapter_maps_event_poll(self):
        adapter = OltReadOnlyRpcAdapter(token="x" * 40)
        with patch.object(adapter, "_call", return_value={"events": []}) as call:
            self.assertEqual(adapter.poll_events(cursor=4, instance_id="abc", limit=10),
                             {"events": []})
            call.assert_called_once_with("events.poll", {
                "cursor": 4, "instance_id": "abc", "limit": 10})


if __name__ == "__main__":
    unittest.main()
