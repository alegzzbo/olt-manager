import asyncio
import unittest
from unittest.mock import patch

from olt_rpc_diag_search import search_by_sn, search_by_mac


class Delta4D4ETests(unittest.TestCase):
    def test_search_by_sn_rejects_command_injection(self):
        with self.assertRaises(ValueError):
            asyncio.run(search_by_sn({"olt": "OLT-A", "sn": "ABC; reboot"}))

    def test_search_by_sn_dispatches_validated_parameters(self):
        expected = {"found": ["gpon-onu_1/1/1:3"], "raw": "gpon-onu_1/1/1:3"}
        with patch("olt_rpc_diag_search._search_by_sn_sync", return_value=expected) as run:
            result = asyncio.run(search_by_sn({"olt": "OLT-A", "sn": "ZTEG12345678"}))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "ZTEG12345678")

    def test_search_by_mac_rejects_invalid_mac(self):
        with self.assertRaises(ValueError):
            asyncio.run(search_by_mac({"olt": "OLT-A", "mac": "aa:bb:cc;reboot"}))

    def test_search_by_mac_normalizes_and_dispatches(self):
        expected = {"found": [], "rows": [], "mac": "aabb.ccdd.eeff"}
        with patch("olt_rpc_diag_search._search_by_mac_sync", return_value=expected) as run:
            result = asyncio.run(search_by_mac({"olt": "OLT-A", "mac": "AA:BB:CC:DD:EE:FF"}))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "aabbccddeeff")

    def test_adapter_uses_typed_search_methods(self):
        from olt_rpc_adapter import OltReadOnlyRpcAdapter
        with patch.object(OltReadOnlyRpcAdapter, "_call", side_effect=[{"found": []}, {"rows": []}]) as call:
            adapter = OltReadOnlyRpcAdapter(token="x" * 32)
            adapter.search_by_sn("OLT-A", "ZTEG12345678")
            adapter.search_by_mac("OLT-A", "aabbccddeeff")
        self.assertEqual(call.call_args_list[0].args[:2],
                         ("diagnostics.search_by_sn", {"olt": "OLT-A", "sn": "ZTEG12345678"}))
        self.assertEqual(call.call_args_list[1].args[:2],
                         ("diagnostics.search_by_mac", {"olt": "OLT-A", "mac": "aabbccddeeff"}))


if __name__ == "__main__":
    unittest.main()
