import unittest
from unittest.mock import AsyncMock, Mock, patch

from olt_connection_service import build_handlers
from olt_rpc_diagnostics import _identity
from olt_rpc_adapter import OltReadOnlyRpcAdapter, OltRpcUnavailable


class Stage5BDelta1Tests(unittest.IsolatedAsyncioTestCase):
    async def test_build_handlers_registers_typed_read_only_methods(self):
        manager = Mock()
        manager.status_snapshot.return_value = {"pools": {}, "health": {}}
        handlers = build_handlers(manager)
        self.assertIn("diagnostics.optical", handlers)
        self.assertIn("diagnostics.mac", handlers)
        self.assertIn("olt.status", handlers)
        self.assertEqual(await handlers["olt.status"]({}), {"pools": {}, "health": {}})

    async def test_olt_status_can_filter_host(self):
        manager = Mock()
        manager.status_snapshot.return_value = {
            "pools": {"192.0.2.1": {"sessions_total": 2}},
            "health": {"192.0.2.1": {"dead": False}},
        }
        result = await build_handlers(manager)["olt.status"]({"host": "192.0.2.1"})
        self.assertEqual(result["pool"]["sessions_total"], 2)
        self.assertFalse(result["health"]["dead"])

    async def test_diagnostics_reject_invalid_onu_before_io(self):
        from olt_rpc_diagnostics import optical
        with self.assertRaises(ValueError):
            await optical({"olt": "OLT-A", "onu": "show running-config"})

    async def test_diagnostics_reject_control_chars_in_olt_name(self):
        with self.assertRaises(ValueError):
            _identity({"olt": "OLT-A\n", "onu": "gpon-onu_1/1/1:1"})


class Stage5BDelta1AdapterTests(unittest.TestCase):
    def test_adapter_requires_token(self):
        with self.assertRaises(ValueError):
            OltReadOnlyRpcAdapter(token="short")

    def test_adapter_rejects_non_string_explicit_token(self):
        with self.assertRaises(ValueError):
            OltReadOnlyRpcAdapter(token=123)

    def test_adapter_missing_environment_token_is_unavailable(self):
        import os
        with patch.dict(os.environ, {"OLT_RPC_TOKEN": ""}, clear=False):
            with self.assertRaises(OltRpcUnavailable):
                OltReadOnlyRpcAdapter()

    def test_adapter_maps_only_read_methods(self):
        adapter = OltReadOnlyRpcAdapter(token="x" * 40)
        with patch.object(adapter, "_call", return_value={"source": "snmp"}) as call:
            self.assertEqual(adapter.optical("OLT-A", "gpon-onu_1/1/1:1"), {"source": "snmp"})
            call.assert_called_once_with("diagnostics.optical", {
                "olt": "OLT-A", "onu": "gpon-onu_1/1/1:1"})


if __name__ == "__main__":
    unittest.main()
