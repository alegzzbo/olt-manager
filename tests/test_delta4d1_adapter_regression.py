import unittest
from unittest.mock import Mock
from olt_rpc_adapter import OltReadOnlyRpcAdapter

class Delta4D1AdapterRegressionTests(unittest.TestCase):
    def make_adapter(self):
        adapter = OltReadOnlyRpcAdapter.__new__(OltReadOnlyRpcAdapter)
        adapter._call = Mock(return_value={"state": "completed"})
        return adapter

    def test_registration_adapter_survives_d4d2_update(self):
        adapter = self.make_adapter()
        params = {"operation_id": "12345678abcdef00"}
        adapter.onu_register(params)
        adapter._call.assert_called_once_with("onu.register", params, timeout=150.0)

    def test_operation_status_adapter_survives_d4d2_update(self):
        adapter = self.make_adapter()
        adapter.onu_operation_status("12345678abcdef00")
        adapter._call.assert_called_once_with("onu.operation.status", {"operation_id": "12345678abcdef00"})

    def test_d4d2_detail_adapter_is_preserved(self):
        adapter = self.make_adapter()
        adapter.detail("OLT-A", "gpon-onu_1/1/1:1")
        adapter._call.assert_called_once_with("diagnostics.detail", {"olt": "OLT-A", "onu": "gpon-onu_1/1/1:1"}, timeout=60.0)

if __name__ == "__main__":
    unittest.main()
