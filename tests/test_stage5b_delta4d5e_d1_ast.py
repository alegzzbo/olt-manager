"""Delta 4D5E-D1 AST inventory and policy-design regression tests."""
from pathlib import Path
import tempfile
import unittest

from tools.olt_transport_ast import scan_file, scan_tree

ROOT = Path(__file__).resolve().parents[1]


class TransportAstAliasResolutionTests(unittest.TestCase):
    def _scan(self, source: str):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "routes" / "sample.py"
            path.parent.mkdir()
            path.write_text(source, encoding="utf-8")
            return scan_file(path, root)

    def test_resolves_from_import_function_alias(self):
        _, calls = self._scan(
            "from olt_driver import olt_run as run\nrun('OLT-A', [])\n"
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["symbol"], "olt_driver.olt_run")
        self.assertEqual(calls[0]["category"], "olt_cli_read_or_write")

    def test_resolves_imported_module_alias_for_snmp(self):
        _, calls = self._scan(
            "import snmp as s\ns.snmp_sys_info_sync('192.0.2.1', 'public')\n"
        )
        self.assertEqual(calls[0]["symbol"], "snmp.snmp_sys_info_sync")
        self.assertEqual(calls[0]["category"], "snmp_transport_or_helper")

    def test_write_calls_are_critical(self):
        _, calls = self._scan(
            "from olt_driver import olt_run_write as write\nwrite('OLT-A', [])\n"
        )
        self.assertEqual(calls[0]["category"], "olt_write")
        self.assertEqual(calls[0]["severity"], "critical")

    def test_detects_raw_gufo_snmp_session(self):
        _, calls = self._scan(
            "from gufo.snmp.aio import SnmpSession\nSnmpSession(addr='192.0.2.1')\n"
        )
        self.assertEqual(calls[0]["category"], "snmp_transport_or_helper")

    def test_bras_manager_calls_are_not_misclassified_as_olt(self):
        _, calls = self._scan(
            "from connection_manager import cm\ncm.bras_status('bras-a')\n"
        )
        self.assertEqual(calls[0]["category"], "bras_manager_api")
        self.assertEqual(calls[0]["severity"], "low")

    def test_olt_pool_mutations_are_separately_identified(self):
        _, calls = self._scan(
            "from connection_manager import cm\ncm.reset_olt_pool('OLT-A')\n"
        )
        self.assertEqual(calls[0]["category"], "connection_manager_olt_mutation")
        self.assertEqual(calls[0]["severity"], "critical")


class TransportAstRepositoryInventoryTests(unittest.TestCase):
    def test_repository_inventory_is_syntax_clean_and_covers_route_families(self):
        inventory = scan_tree(ROOT)
        self.assertEqual(inventory["syntax_errors"], [])
        route_calls = [x for x in inventory["calls"] if x["context"] == "flask_route"]
        self.assertGreaterEqual(len(route_calls), 100)
        route_files = {x["path"] for x in route_calls}
        self.assertTrue({
            "routes/api_v1.py", "routes/copy_onu.py", "routes/diag.py",
            "routes/reg.py", "routes/oxidized.py",
        }.issubset(route_files))

    def test_inventory_keeps_bras_and_olt_mutations_distinct(self):
        inventory = scan_tree(ROOT)
        categories = {x["category"] for x in inventory["calls"]}
        self.assertIn("bras_manager_api", categories)
        self.assertIn("connection_manager_olt_mutation", categories)
        self.assertIn("olt_write", categories)


if __name__ == "__main__":
    unittest.main()
