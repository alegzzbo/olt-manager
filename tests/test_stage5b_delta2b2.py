import sys
import types
import unittest
from unittest.mock import patch

from olt_rpc_migration import _vlan_rules, allocate_onu_ids, validate_migration_params


class Stage5BDelta2B2Tests(unittest.TestCase):
    def test_allocate_lowest_free_ids(self):
        self.assertEqual(allocate_onu_ids({1, 2, 4}, 4), [3, 5, 6, 7])

    def test_allocate_rejects_full_port(self):
        with self.assertRaises(ValueError):
            allocate_onu_ids(set(range(1, 129)), 1)

    def test_vlan_rules_validate_range_and_conflicts(self):
        self.assertEqual(_vlan_rules([
            {"from_vlan": "100", "to_vlan": "200"},
            {"from_vlan": "300", "to_vlan": "300"},
        ]), [{"from_vlan": "100", "to_vlan": "200"}])
        with self.assertRaises(ValueError):
            _vlan_rules([{"from_vlan": "0", "to_vlan": "200"}])
        with self.assertRaises(ValueError):
            _vlan_rules([
                {"from_vlan": "100", "to_vlan": "200"},
                {"from_vlan": "100", "to_vlan": "201"},
            ])

    def _stub_validator(self, data):
        module = types.ModuleType("validators")
        module.parse_copy_write = lambda params: dict(data)
        return module

    def test_migration_validation_requires_safe_operation_and_actor(self):
        data = {
            "olt": "OLT-A", "target_port": "gpon-olt_1/1/1",
            "onus": [{"sn": "ABCD1234", "type": "1ETH-bridge",
                      "interface_lines": [], "pon_mng_lines": [],
                      "vport_lines": [], "bind": {}}],
            "vlan_rules": [], "operator": "NOC", "notes": "",
        }
        params = {"operation_id": "migrate-op-0001", "user": "operator"}
        with patch.dict(sys.modules, {"validators": self._stub_validator(data)}):
            parsed, op_id, actor, rules = validate_migration_params(params)
        self.assertEqual(op_id, "migrate-op-0001")
        self.assertEqual(actor, "operator")
        self.assertEqual(rules, [])
        self.assertEqual(parsed["target_port"], "gpon-olt_1/1/1")

    def test_migration_rejects_invalid_bind_profile(self):
        data = {
            "olt": "OLT-A", "target_port": "gpon-olt_1/1/1",
            "onus": [{"sn": "ABCD1234", "type": "1ETH-bridge",
                      "interface_lines": [], "pon_mng_lines": [],
                      "vport_lines": [], "bind": {"line": "bad profile; reboot"}}],
            "vlan_rules": [], "operator": "NOC", "notes": "",
        }
        params = {"operation_id": "migrate-op-0001", "user": "operator"}
        with patch.dict(sys.modules, {"validators": self._stub_validator(data)}):
            with self.assertRaises(ValueError):
                validate_migration_params(params)

    def test_service_registers_migration_rpc_handler(self):
        from olt_connection_service import build_handlers
        class Manager:
            pass
        handlers = build_handlers(Manager())
        self.assertIn("onu.migrate", handlers)

    def test_migration_rejects_duplicate_serials(self):
        data = {
            "olt": "OLT-A", "target_port": "gpon-olt_1/1/1",
            "onus": [
                {"sn": "ABCD1234", "type": "1ETH-bridge", "bind": {}},
                {"sn": "ABCD1234", "type": "1ETH-bridge", "bind": {}},
            ],
            "vlan_rules": [], "operator": "NOC", "notes": "",
        }
        params = {"operation_id": "migrate-op-0001", "user": "operator"}
        with patch.dict(sys.modules, {"validators": self._stub_validator(data)}):
            with self.assertRaises(ValueError):
                validate_migration_params(params)


if __name__ == "__main__":
    unittest.main()
