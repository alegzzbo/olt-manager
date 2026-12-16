import asyncio
import unittest
from unittest.mock import patch

from olt_rpc_copy_read import _validate, read_by_sn


class Delta4D4ATests(unittest.TestCase):
    def test_validation_normalizes_serial_numbers(self):
        olt, sns, force_iface = _validate({
            "olt": "OLT-A", "sns": ["zteg1234"], "force_iface": ""
        })
        self.assertEqual(olt, "OLT-A")
        self.assertEqual(sns, ["ZTEG1234"])
        self.assertEqual(force_iface, "")

    def test_validation_rejects_cli_injection_and_invalid_interface(self):
        with self.assertRaises(ValueError):
            _validate({"olt": "OLT-A", "sns": ["SN1; reboot"]})
        with self.assertRaises(ValueError):
            _validate({"olt": "OLT-A", "sns": ["ZTEG1234"],
                       "force_iface": "gpon-onu_1/1/1:1\nshow run"})

    def test_read_by_sn_runs_in_worker_and_preserves_response_shape(self):
        expected = {"onus": [{"sn": "ZTEG1234"}], "errors": [], "conflicts": []}
        with patch("olt_rpc_copy_read._read_by_sn_sync", return_value=expected) as run:
            result = asyncio.run(read_by_sn({
                "olt": "OLT-A", "sns": ["ZTEG1234"], "force_iface": ""
            }))
        self.assertEqual(result, expected)
        run.assert_called_once_with("OLT-A", ["ZTEG1234"], "")


if __name__ == "__main__":
    unittest.main()
