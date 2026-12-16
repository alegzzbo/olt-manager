import unittest
from unittest.mock import Mock

from olt_rpc_adapter import OltReadOnlyRpcAdapter


class Delta4D1AdapterTests(unittest.TestCase):
    def make_adapter(self):
        adapter = OltReadOnlyRpcAdapter.__new__(OltReadOnlyRpcAdapter)
        adapter._call = Mock(return_value={"state": "completed"})
        return adapter

    def test_registration_uses_typed_rpc_method(self):
        adapter = self.make_adapter()
        params = {
            "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
            "sn": "ZTEG12345678", "user": "operator",
            "operation_id": "12345678abcdef00",
        }
        result = adapter.onu_register(params)
        self.assertEqual(result["state"], "completed")
        adapter._call.assert_called_once_with("onu.register", params, timeout=150.0)

    def test_operation_status_uses_only_operation_id(self):
        adapter = self.make_adapter()
        adapter.onu_operation_status("12345678abcdef00")
        adapter._call.assert_called_once_with(
            "onu.operation.status", {"operation_id": "12345678abcdef00"}
        )


if __name__ == "__main__":
    unittest.main()
