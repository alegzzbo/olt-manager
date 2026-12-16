import asyncio
import threading
import unittest
from unittest.mock import Mock, patch

from olt_connection_service import build_handlers
from olt_rpc_server import ALLOWED_METHODS


class Delta4CUncfgTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.manager = Mock()
        self.manager.get_rogue.return_value = {"OLT-A": {
            "rogues": [{"sn": "ZTEG12345678"}], "checked_at": "2026-12-12T10:00:00Z"
        }}
        self.manager._rogue_lock = threading.Lock()
        self.manager._rogue = {"OLT-A": {
            "rogues": [{"sn": "ZTEG12345678"}, {"sn": "ZTEG87654321"}],
            "checked_at": "2026-12-12T10:00:00Z"
        }}
        self.manager._sio = Mock()
        self.settings = {"olts": [{"name": "OLT-A"}, {"name": "OLT-A-ALIAS"}], "bras": []}
        patcher = patch("db.load_settings", return_value=self.settings)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.handlers = build_handlers(self.manager)

    async def test_uncfg_methods_are_allowlisted(self):
        expected = {"uncfg.status", "uncfg.check", "uncfg.remove"}
        self.assertTrue(expected.issubset(ALLOWED_METHODS))
        self.assertTrue(expected.issubset(self.handlers))

    async def test_status_returns_service_owned_cache(self):
        self.assertEqual(await self.handlers["uncfg.status"]({}),
                         self.manager.get_rogue.return_value)

    async def test_check_builds_tasks_from_service_config_not_rpc_payload(self):
        cfg = {
            "name": "OLT-A", "host": "192.0.2.10", "community": "public",
            "vendor": "zte", "username": "u", "password": "p",
            "prompt": "#", "username_prompt": "U:", "password_prompt": "P:"
        }
        with patch("olt_driver.get_olt_config", return_value=cfg), patch(
                "olt_driver.cmd", return_value="show gpon onu uncfg"):
            result = await self.handlers["uncfg.check"]({
                "host": "198.51.100.1", "command": "evil"
            })
        self.assertEqual(result, {"ok": True, "olts": 1})
        self.manager.check_uncfg_tasks.assert_called_once()
        tasks = self.manager.check_uncfg_tasks.call_args.args[0]
        self.assertEqual(len(tasks), 1)
        self.assertEqual(tasks[0]["host"], "192.0.2.10")
        self.assertEqual(tasks[0]["password"], "p")
        self.assertNotIn("evil", str(tasks))

    async def test_remove_validates_serial_and_updates_cache(self):
        with self.assertRaises(ValueError):
            await self.handlers["uncfg.remove"]({"olt": "OLT-A", "sn": "bad\nserial"})
        with patch("db.db_conn") as db_conn, patch("db.execute") as execute:
            db_conn.return_value.__enter__.return_value = object()
            result = await self.handlers["uncfg.remove"]({"olt": "OLT-A", "sn": "zteg12345678"})
        self.assertTrue(result["removed"])
        self.assertEqual(self.manager._rogue["OLT-A"]["rogues"],
                         [{"sn": "ZTEG87654321"}])
        execute.assert_called_once()
        self.manager._sio.emit.assert_called_once()


if __name__ == "__main__":
    unittest.main()
