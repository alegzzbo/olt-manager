import asyncio
import unittest
from unittest.mock import Mock, AsyncMock

from olt_connection_service import build_handlers


class Stage5BBetaTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_reports_attached_manager(self):
        handlers = build_handlers(Mock())
        result = await handlers["health.ping"]({})
        self.assertEqual(result["state"], "beta-ready")
        self.assertEqual(result["equipment_manager"], "attached")

    async def test_status_is_read_only_and_offloaded(self):
        manager = Mock()
        manager.status_snapshot.return_value = {"olt_pool_count": 2, "pools": {}}
        result = await build_handlers(manager)["manager.status"]({})
        self.assertEqual(result["olt_pool_count"], 2)
        manager.status_snapshot.assert_called_once_with()

    async def test_telnet_stats_endpoint(self):
        manager = Mock()
        manager.telnet_read_stats.return_value = {"hits": 4, "misses": 2}
        result = await build_handlers(manager)["diagnostics.telnet_stats"]({})
        self.assertEqual(result["hits"], 4)

    async def test_close_pool_requires_host(self):
        manager = Mock()
        handler = build_handlers(manager)["olt.pool.close"]
        with self.assertRaises(ValueError):
            await handler({})
        manager.close_pool_sync.assert_not_called()

    async def test_close_pool_waits_for_manager_close(self):
        manager = Mock()
        result = await build_handlers(manager)["olt.pool.close"]({"host": "192.0.2.10"})
        self.assertEqual(result, {"host": "192.0.2.10", "state": "closed"})
        manager.close_pool_sync.assert_called_once_with("192.0.2.10")


if __name__ == "__main__":
    unittest.main()
