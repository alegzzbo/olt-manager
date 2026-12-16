import asyncio
import unittest
from unittest.mock import patch

from olt_rpc_state import _olt, _indices, _identity, state_all, port_state_time


class Delta4D4FTests(unittest.TestCase):
    def test_olt_name_rejects_control_and_cli_delimiters(self):
        for value in ("OLT-A; reboot", "OLT-A|show run", "OLT-A" + chr(10) + "show run", "   "):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _olt(value)

    def test_indices_are_bounded_and_canonical(self):
        self.assertEqual(_indices(["1/1/1:1", "1/1/1:2"]),
                         ["1/1/1:1", "1/1/1:2"])
        for value in (["1/1/1:1; reboot"], ["1/1/1:1" + chr(10) + "show"], ["1/1/1:1"] * 513):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _indices(value)

    def test_identity_accepts_only_canonical_gpon_onu(self):
        self.assertEqual(_identity({"olt": "OLT-A", "onu": "gpon-onu_1/1/1:7"}),
                         ("OLT-A", "gpon-onu_1/1/1:7"))
        with self.assertRaises(ValueError):
            _identity({"olt": "OLT-A", "onu": "gpon-onu_1/1/1:7;reboot"})

    def test_state_all_dispatches_validated_olt_to_worker(self):
        expected = {"states": [{"idx": "1/1/1:1"}]}
        with patch("olt_rpc_state._state_all_sync", return_value=expected) as run:
            result = asyncio.run(state_all({"olt": "OLT-A"}))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A")

    def test_port_state_time_dispatches_typed_fields(self):
        expected = {"times": {}, "source": "snmp"}
        with patch("olt_rpc_state._port_state_time_sync", return_value=expected) as run:
            result = asyncio.run(port_state_time({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
                "idx_list": ["1/1/1:1"],
            }))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "gpon-olt_1/1/1", ["1/1/1:1"])


    def test_adapter_uses_typed_state_rpc_methods(self):
        from olt_rpc_adapter import OltReadOnlyRpcAdapter
        adapter = OltReadOnlyRpcAdapter.__new__(OltReadOnlyRpcAdapter)
        with patch.object(OltReadOnlyRpcAdapter, "_call", return_value={"states": []}) as call:
            self.assertEqual(adapter.state_all("OLT-A"), {"states": []})
            call.assert_called_with("diagnostics.state_all", {"olt": "OLT-A"}, timeout=90.0)
        with patch.object(OltReadOnlyRpcAdapter, "_call", return_value={"raw": ""}) as call:
            self.assertEqual(adapter.onu_interface("OLT-A", "gpon-onu_1/1/1:1"), {"raw": ""})
            call.assert_called_with("diagnostics.onu_interface",
                                    {"olt": "OLT-A", "onu": "gpon-onu_1/1/1:1"},
                                    timeout=30.0)

    def test_rejects_noncanonical_port(self):
        with self.assertRaises(ValueError):
            asyncio.run(port_state_time({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1; reboot",
                "idx_list": [],
            }))


if __name__ == "__main__":
    unittest.main()
