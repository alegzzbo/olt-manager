import asyncio
import unittest
from pathlib import Path
from unittest.mock import patch

from olt_rpc_copy_oxidized import _validate, discover_port


class Delta4D5CTests(unittest.TestCase):
    def test_validate_accepts_canonical_request(self):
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

    def test_discovery_dispatches_only_validated_typed_values(self):
        expected = {
            "sn_map": {"1": {"type": "F620", "sn": "ZTEG12345678"}},
            "profile_map": {"1": "CDATA"},
            "allowed_ids": ["1"],
            "vendor": "zte",
        }
        with patch("olt_rpc_copy_oxidized._discover_port_sync",
                   return_value=expected) as run:
            result = asyncio.run(discover_port({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
                "phase_filter": "all",
            }))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "gpon-olt_1/1/1", "all")
        self.assertNotIn("raw", result)
        self.assertNotIn("commands", result)

    def test_adapter_uses_typed_rpc_method(self):
        from olt_rpc_adapter import OltReadOnlyRpcAdapter
        adapter = OltReadOnlyRpcAdapter.__new__(OltReadOnlyRpcAdapter)
        with patch.object(OltReadOnlyRpcAdapter, "_call",
                          return_value={"sn_map": {}, "profile_map": {},
                                        "allowed_ids": []}) as call:
            adapter.onu_copy_discover_oxidized_port(
                "OLT-A", "gpon-olt_1/1/1", "not_working")
        call.assert_called_once_with("onu.copy.discover_oxidized_port", {
            "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
            "phase_filter": "not_working",
        }, timeout=90.0)

    def test_service_registers_handler(self):
        source = Path("olt_connection_service.py").read_text(encoding="utf-8")
        self.assertIn("from olt_rpc_copy_oxidized import discover_port as onu_copy_discover_oxidized_port", source)
        self.assertIn('"onu.copy.discover_oxidized_port": onu_copy_discover_oxidized_port', source)


if __name__ == "__main__":
    unittest.main()
