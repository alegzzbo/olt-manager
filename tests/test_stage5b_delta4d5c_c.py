import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import unittest
from unittest.mock import patch

from olt_rpc_copy_oxidized import _validate, read_port_oxidized
from olt_rpc_adapter import OltReadOnlyRpcAdapter
from olt_rpc_server import ALLOWED_METHODS
from olt_connection_service import build_handlers


class Delta4D5CCopyOxidizedTests(unittest.TestCase):
    def test_validate_accepts_canonical_read_request(self):
        self.assertEqual(_validate({
            "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
            "phase_filter": "not_working",
        }), ("OLT-A", "gpon-olt_1/1/1", "not_working"))

    def test_validate_rejects_command_injection_and_invalid_filter(self):
        bad = [
            {"olt": "OLT-A; reboot", "olt_port": "gpon-olt_1/1/1"},
            {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/1; reboot"},
            {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/1", "phase_filter": "working"},
            {"olt": "OLT-A" + chr(10) + "show", "olt_port": "gpon-olt_1/1/1"},
        ]
        for params in bad:
            with self.subTest(params=params), self.assertRaises(ValueError):
                _validate(params)

    def test_rpc_dispatches_only_validated_business_parameters(self):
        expected = {"onus": [], "errors": [], "source": "oxidized"}
        with patch("olt_rpc_copy_oxidized._read_port_oxidized_sync",
                   return_value=expected) as run:
            result = asyncio.run(read_port_oxidized({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
                "phase_filter": "all",
            }))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "gpon-olt_1/1/1", "all")

    def test_rpc_method_is_allowlisted(self):
        self.assertIn("onu.copy.read_port_oxidized", ALLOWED_METHODS)


    def test_service_registers_rpc_handler_and_every_handler_is_allowlisted(self):
        async def run():
            expected = {"onus": [], "errors": [], "source": "oxidized"}
            with patch("olt_rpc_copy_oxidized.read_port_oxidized",
                       new=AsyncMock(return_value=expected)):
                handlers = build_handlers(SimpleNamespace())
                self.assertIn("onu.copy.read_port_oxidized", handlers)
                self.assertTrue(set(handlers).issubset(ALLOWED_METHODS))
                result = await handlers["onu.copy.read_port_oxidized"]({
                    "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
                    "phase_filter": "all",
                })
                self.assertEqual(result, expected)
        asyncio.run(run())

    def test_adapter_uses_typed_rpc_method(self):
        with patch.object(OltReadOnlyRpcAdapter, "_call",
                          return_value={"onus": [], "errors": [], "source": "oxidized"}) as call:
            adapter = OltReadOnlyRpcAdapter(token="x" * 32)
            adapter.onu_read_port_oxidized("OLT-A", "gpon-olt_1/1/1", "not_working")
        call.assert_called_once_with(
            "onu.copy.read_port_oxidized",
            {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
             "phase_filter": "not_working"},
            timeout=150.0,
        )


if __name__ == "__main__":
    unittest.main()
