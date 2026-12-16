import asyncio
import unittest
from unittest.mock import patch

from olt_rpc_oxidized import _validate_locations, check_duplicates, delete_duplicates


class Delta4D4CTests(unittest.TestCase):
    def test_validate_normalizes_and_deduplicates_locations(self):
        rows = _validate_locations([
            {"olt_name": "OLT-A", "onu_iface": "GPON-ONU_1/1/1:7", "sn": "zteg1234"},
            {"olt_name": "OLT-A", "onu_iface": "gpon-onu_1/1/1:7", "sn": "ZTEG1234"},
        ])
        self.assertEqual(rows, [{
            "olt_name": "OLT-A", "onu_iface": "gpon-onu_1/1/1:7", "sn": "ZTEG1234"
        }])

    def test_rejects_cli_injection_and_invalid_interfaces(self):
        invalid = [
            [{"olt_name": "OLT-A; reboot", "onu_iface": "gpon-onu_1/1/1:1"}],
            [{"olt_name": "OLT-A", "onu_iface": "gpon-onu_1/1/1:1; reboot"}],
            [{"olt_name": "OLT-A", "onu_iface": "gpon-onu_1/1/1:1\\nshow run"}],
            [{"olt_name": "OLT-A", "onu_iface": "gpon-onu_1/1/1:1", "sn": "bad\\nvalue"}],
        ]
        for value in invalid:
            with self.subTest(value=value), self.assertRaises(ValueError):
                _validate_locations(value)

    def test_limits_batch_size(self):
        with self.assertRaises(ValueError):
            _validate_locations([])

    def test_check_dispatches_validated_locations_to_worker(self):
        expected = {"results": []}
        with patch("olt_rpc_oxidized._check_sync", return_value=expected) as run:
            result = asyncio.run(check_duplicates({
                "locations": [{"olt_name": "OLT-A", "onu_iface": "gpon-onu_1/1/1:1"}]
            }))
        self.assertEqual(result, expected)
        run.assert_called_once()

    def test_delete_dispatches_validated_items_to_worker(self):
        expected = {"results": [], "ok": 0, "failed": 0}
        with patch("olt_rpc_oxidized._delete_sync", return_value=expected) as run:
            result = asyncio.run(delete_duplicates({
                "items": [{"olt_name": "OLT-A", "onu_iface": "gpon-onu_1/1/1:1"}]
            }))
        self.assertEqual(result, expected)
        run.assert_called_once()


if __name__ == "__main__":
    unittest.main()
