import asyncio
import unittest
from unittest.mock import Mock

from olt_redis_events import RedisStreamEventRelay
from olt_rpc_migration import _MIGRATION_PROGRESS, _report_progress


class _FakeRedis:
    def __init__(self):
        self.rows = []

    def xadd(self, stream, fields, **kwargs):
        event_id = f"{len(self.rows) + 1}-0"
        self.rows.append((event_id, dict(fields)))
        return event_id

    def xread(self, streams, count=100, block=None):
        stream, cursor = next(iter(streams.items()))
        def key(value):
            a, b = value.split("-", 1)
            return int(a), int(b)
        rows = [(event_id, fields) for event_id, fields in self.rows
                if key(event_id) > key(cursor)]
        return [(stream, rows[:count])] if rows else []


class Delta4D3BTests(unittest.TestCase):
    def test_redis_event_relay_publishes_and_polls_room_routed_event(self):
        redis = _FakeRedis()
        relay = RedisStreamEventRelay(redis_client=redis)
        relay.emit("copy_progress", {"task_id": "abc", "msg": "registering"},
                   to="user:operator")
        result = relay.poll(cursor="0-0", limit=10)
        self.assertEqual(result["next_cursor"], "1-0")
        self.assertEqual(result["events"][0]["event"], "copy_progress")
        self.assertEqual(result["events"][0]["room"], "user:operator")
        self.assertEqual(result["events"][0]["data"]["task_id"], "abc")

    def test_progress_callback_is_context_local_and_receives_stage(self):
        seen = []
        async def callback(progress):
            seen.append(progress)
        token = _MIGRATION_PROGRESS.set(callback)
        try:
            asyncio.run(_report_progress("register", "Registering ONU", current=0, total=2))
        finally:
            _MIGRATION_PROGRESS.reset(token)
        self.assertEqual(seen[0]["stage"], "register")
        self.assertEqual(seen[0]["total"], 2)


if __name__ == "__main__":
    unittest.main()
