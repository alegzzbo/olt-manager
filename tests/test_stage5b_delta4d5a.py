import asyncio
import unittest
from unittest.mock import patch

from olt_rpc_reg import _olt, _port, _sn, free_lead, check_replace


class Delta4D5ATests(unittest.TestCase):
    def test_olt_name_rejects_control_and_command_delimiters(self):
        for value in ("OLT-A; reboot", "OLT-A|show run", "OLT-A" + chr(10) + "show", " "):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _olt(value)

    def test_port_and_serial_are_canonical(self):
        self.assertEqual(_port("gpon-olt_1/1/1"), "gpon-olt_1/1/1")
        self.assertEqual(_sn("ZTEG12345678"), "ZTEG12345678")
        for value in ("gpon-olt_1/1/1;reboot", "gpon-olt_1/1/1" + chr(10) + "show"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                _port(value)
        with self.assertRaises(ValueError):
            _sn("ZTEG12345678;reboot")

    def test_free_lead_dispatches_only_validated_inputs(self):
        expected = {"lead": 7, "source": "snmp"}
        with patch("olt_rpc_reg._free_lead_sync", return_value=expected) as run:
            result = asyncio.run(free_lead({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1"}))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "gpon-olt_1/1/1")

    def test_check_replace_rejects_invalid_vlan_and_port(self):
        base = {"olt": "OLT-A", "replace_sn": "ZTEG12345678"}
        for extra in ({"target_vlan": "4095"}, {"selected_port": "gpon-olt_1/1/1;reboot"}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                asyncio.run(check_replace({**base, **extra}))

    def test_check_replace_dispatches_validated_payload(self):
        expected = {"found": [], "config_vlans": [], "vlan_match": True}
        params = {"olt": "OLT-A", "replace_sn": "ZTEG12345678",
                  "target_vlan": "100", "selected_port": "gpon-olt_1/1/1"}
        with patch("olt_rpc_reg._check_replace_sync", return_value=expected) as run:
            result = asyncio.run(check_replace(params))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "ZTEG12345678", "100",
                                    "gpon-olt_1/1/1")

    def test_adapter_uses_typed_registration_read_methods(self):
        from olt_rpc_adapter import OltReadOnlyRpcAdapter
        adapter = OltReadOnlyRpcAdapter.__new__(OltReadOnlyRpcAdapter)
        with patch.object(OltReadOnlyRpcAdapter, "_call", return_value={"lead": 1}) as call:
            self.assertEqual(adapter.reg_free_lead("OLT-A", "gpon-olt_1/1/1"),
                             {"lead": 1})
            call.assert_called_with("reg.free_lead",
                                    {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/1"},
                                    timeout=30.0)
        with patch.object(OltReadOnlyRpcAdapter, "_call", return_value={"found": []}) as call:
            self.assertEqual(adapter.reg_check_replace(
                "OLT-A", "ZTEG12345678", "100", "gpon-olt_1/1/1"), {"found": []})
            call.assert_called_with("reg.check_replace", {
                "olt": "OLT-A", "replace_sn": "ZTEG12345678",
                "target_vlan": "100", "selected_port": "gpon-olt_1/1/1",
            }, timeout=60.0)


if __name__ == "__main__":
    unittest.main()
