import asyncio
import unittest
from unittest.mock import patch

from olt_rpc_diagnostics import detail, _identity


class Stage5BDelta4D2Tests(unittest.TestCase):
    def test_detail_rejects_noncanonical_onu(self):
        with self.assertRaises(ValueError):
            _identity({"olt": "OLT-A", "onu": "gpon-onu_1/1/1:1;show version"})

    def test_detail_dispatches_only_validated_identity(self):
        async def run():
            with patch("olt_rpc_diagnostics._detail_sync", return_value={
                "olt": "OLT-A", "onu": "gpon-onu_1/1/1:1", "info": {},
                "history": [], "last_offline_at": None, "signals": {}, "macs": [],
            }) as sync:
                result = await detail({"olt": "OLT-A", "onu": "gpon-onu_1/1/1:1"})
                self.assertEqual(result["olt"], "OLT-A")
                sync.assert_called_once_with("OLT-A", "gpon-onu_1/1/1:1")
        asyncio.run(run())

    def test_detail_rejects_control_chars_in_olt_name(self):
        with self.assertRaises(ValueError):
            _identity({"olt": "OLT-A\n", "onu": "gpon-onu_1/1/1:1"})


if __name__ == "__main__":
    unittest.main()
