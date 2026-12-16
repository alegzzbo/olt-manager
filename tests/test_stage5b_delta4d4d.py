import asyncio
import unittest
from unittest.mock import patch

from olt_rpc_diagnostics import _identity, eth


class Delta4D4DTests(unittest.TestCase):
    def test_identity_rejects_noncanonical_onu(self):
        for onu in ("gpon-onu_1/1/1:1;reboot", "gpon-onu_1/1/1:1\\nshow run",
                    "gpon-olt_1/1/1"):
            with self.subTest(onu=onu), self.assertRaises(ValueError):
                _identity({"olt": "OLT-A", "onu": onu})

    def test_eth_dispatches_only_validated_identity(self):
        expected = {"olt": "OLT-A", "onu": "gpon-onu_1/1/1:1",
                    "eth_ifaces": [], "raw": ""}
        with patch("olt_rpc_diagnostics._eth_sync", return_value=expected) as run:
            result = asyncio.run(eth({"olt": "OLT-A", "onu": "gpon-onu_1/1/1:1"}))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", "gpon-onu_1/1/1:1")

    def test_adapter_uses_typed_eth_rpc_method(self):
        from olt_rpc_adapter import OltReadOnlyRpcAdapter
        with patch.object(OltReadOnlyRpcAdapter, "_call", return_value={"eth_ifaces": []}) as call:
            adapter = OltReadOnlyRpcAdapter(token="x" * 32)
            result = adapter.eth("OLT-A", "gpon-onu_1/1/1:1")
        self.assertEqual(result, {"eth_ifaces": []})
        call.assert_called_once_with("diagnostics.eth",
                                     {"olt": "OLT-A", "onu": "gpon-onu_1/1/1:1"},
                                     timeout=30.0)


if __name__ == "__main__":
    unittest.main()
