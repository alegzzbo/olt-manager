import asyncio
import unittest
from unittest.mock import patch

from olt_rpc_copy_port import validate_read_port, read_port


class Delta4D4BTests(unittest.TestCase):
    def test_validate_port_request(self):
        self.assertEqual(
            validate_read_port({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
                "phase_filter": "not_working", "user": "operator",
                "task_id": "1234abcd",
            }),
            ("OLT-A", "gpon-olt_1/1/1", "not_working", "operator", "1234abcd"),
        )

    def test_rejects_cli_injection_and_invalid_filters(self):
        for params in (
            {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/1; reboot"},
            {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/1", "phase_filter": "all; show"},
            {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/1", "user": "operator\\n"},
        ):
            with self.assertRaises(ValueError):
                validate_read_port(params)

    def test_handler_runs_device_read_in_worker_thread(self):
        expected = {"task_id": "1234abcd", "onus": [], "errors": []}
        with patch("olt_rpc_copy_port._read_port_sync", return_value=expected) as run:
            result = asyncio.run(read_port({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
                "phase_filter": "all", "user": "operator", "task_id": "1234abcd",
            }))
        self.assertEqual(result, expected)
        run.assert_called_once()

if __name__ == "__main__":
    unittest.main()
