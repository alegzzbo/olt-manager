import asyncio
import unittest
from unittest.mock import Mock, patch, AsyncMock

from olt_connection_service import build_handlers
from olt_rpc_server import ALLOWED_METHODS


class Delta4BHandlersTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.manager = Mock()
        self.manager.bras_status.return_value = {"BRAS-A": True}
        self.manager.init_bras.return_value = {"BRAS-A": True}
        self.manager.bras_search.return_value = ([{"user": "u1"}], [])
        self.manager.bras_cmd.return_value = "ok"
        self.manager.bras_clear_all.return_value = (2, 0)
        self.manager.monitor_snapshot.return_value = {"olts": [], "bras": []}
        self.manager.reset_olt_pool.return_value = None
        self.settings = {
            "bras": [{"name": "BRAS-A", "host": "192.0.2.20"}],
            "olts": [{"name": "OLT-A", "host": "192.0.2.10"}],
        }
        patcher = patch("db.load_settings", return_value=self.settings)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.handlers = build_handlers(self.manager)

    async def test_rpc_methods_are_allowlisted(self):
        expected = {
            "bras.status", "bras.connect", "bras.search", "bras.clear",
            "bras.clear_all", "bras.traffic", "monitor.snapshot", "monitor.reset_olt",
        }
        self.assertTrue(expected.issubset(ALLOWED_METHODS))
        self.assertTrue(expected.issubset(self.handlers))

    async def test_bras_status_and_connect(self):
        self.assertEqual(await self.handlers["bras.status"]({}), {"BRAS-A": True})
        self.assertEqual(await self.handlers["bras.connect"]({}), {"BRAS-A": True})
        self.manager.init_bras.assert_called_once_with(self.settings["bras"])

    async def test_bras_search_rejects_control_chars(self):
        with self.assertRaises(ValueError):
            await self.handlers["bras.search"]({"query": "user\nshow version"})
        self.manager.bras_search.assert_not_called()

    async def test_bras_search_accepts_username_and_mac(self):
        result = await self.handlers["bras.search"]({"query": "alice@example"})
        self.assertEqual(result["sessions"], [{"user": "u1"}])
        await self.handlers["bras.search"]({"query": "aabb.ccdd.eeff"})
        self.assertEqual(self.manager.bras_search.call_count, 2)

    async def test_bras_clear_constructs_command_server_side(self):
        result = await self.handlers["bras.clear"]({
            "bras": "BRAS-A", "interface": "ge-0/0/0"
        })
        self.assertEqual(result, {"result": "ok"})
        self.manager.bras_cmd.assert_called_once_with(
            "BRAS-A", "clear subscriber session identifier interface ge-0/0/0", 30
        )

    async def test_bras_clear_all_validates_each_target(self):
        result = await self.handlers["bras.clear_all"]({
            "sessions": [{"bras": "BRAS-A", "interface": "ge-0/0/0"}] * 2
        })
        self.assertEqual(result, {"ok": 2, "fail": 0})
        with self.assertRaises(ValueError):
            await self.handlers["bras.clear_all"]({
                "sessions": [{"bras": "NOT-CONFIGURED", "interface": "ge-0/0/0"}]
            })

    async def test_monitor_uses_service_inventory_and_reset_validates_host(self):
        await self.handlers["monitor.snapshot"]({"probe": False})
        self.manager.monitor_snapshot.assert_called_once_with(
            self.settings["olts"], self.settings["bras"], False
        )
        with self.assertRaises(ValueError):
            await self.handlers["monitor.reset_olt"]({"host": "192.0.2.99"})
        result = await self.handlers["monitor.reset_olt"]({"host": "192.0.2.10"})
        self.assertEqual(result, {"host": "192.0.2.10", "state": "accepted"})
        self.manager.reset_olt_pool.assert_called_once_with("192.0.2.10", restore=True)

    async def test_monitor_rejects_non_boolean_probe(self):
        with self.assertRaises(ValueError):
            await self.handlers["monitor.snapshot"]({"probe": "1"})


if __name__ == "__main__":
    unittest.main()
