"""Delta 4D5E-D2 AST policy enforcement and negative regression tests."""
import json
import tempfile
import unittest
from pathlib import Path

from tools.olt_transport_policy import (
    PROTECTED_CATEGORIES, _find_reflective_access, _guard_contracts,
    _handler_registry, _path_sensitive_contracts, _function_has_if_selector,
    check_policy, route_fingerprints,
)

ROOT = Path(__file__).resolve().parents[1]
BASELINE = ROOT / "policy" / "olt_transport_route_baseline.json"


class RouteBaselineEnforcementTests(unittest.TestCase):
    def _fixture(self, source):
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        (root / "routes").mkdir()
        (root / "routes" / "sample.py").write_text(source, encoding="utf-8")
        return tmp, root

    def test_new_direct_olt_call_is_detected_even_inside_existing_handler(self):
        tmp, root = self._fixture(
            "from olt_driver import olt_run as run\n"
            "def endpoint():\n"
            "    run('OLT-A', [])\n"
        )
        self.addCleanup(tmp.cleanup)
        baseline = route_fingerprints(root)
        baseline_keys = {
            (x["path"], x["scope"], x["category"], x["symbol"], x["ordinal"])
            for x in baseline
        }
        (root / "routes" / "sample.py").write_text(
            "from olt_driver import olt_run as run, olt_run_write as write\n"
            "def endpoint():\n"
            "    run('OLT-A', [])\n"
            "    write('OLT-A', [])\n",
            encoding="utf-8",
        )
        current = route_fingerprints(root)
        current_keys = {
            (x["path"], x["scope"], x["category"], x["symbol"], x["ordinal"])
            for x in current
        }
        self.assertEqual(len(current_keys - baseline_keys), 1)
        self.assertIn("olt_write", {x["category"] for x in current})

    def test_nested_background_callback_call_is_separately_fingerprinted(self):
        tmp, root = self._fixture(
            "from olt_driver import olt_run\n"
            "def endpoint():\n"
            "    def callback():\n"
            "        olt_run('OLT-A', [])\n"
            "    return callback\n"
        )
        self.addCleanup(tmp.cleanup)
        calls = route_fingerprints(root)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["scope"], "endpoint.callback")

    def test_bras_calls_are_not_in_olt_transport_baseline(self):
        tmp, root = self._fixture(
            "from connection_manager import cm\n"
            "def endpoint():\n"
            "    cm.bras_status('bras-a')\n"
        )
        self.addCleanup(tmp.cleanup)
        self.assertEqual(route_fingerprints(root), [])

    def test_protected_categories_cover_writes_and_raw_transports(self):
        self.assertTrue({
            "olt_write", "snmp_transport_or_helper", "telnet_transport",
            "raw_tcp_transport", "connection_manager_olt_mutation",
        }.issubset(PROTECTED_CATEGORIES))


class DynamicAndRegistryEnforcementTests(unittest.TestCase):
    def test_reflective_transport_access_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "routes").mkdir()
            (root / "routes" / "sample.py").write_text(
                "def endpoint(cm):\n    return getattr(cm, 'olt_run')('OLT-A', [])\n",
                encoding="utf-8",
            )
            hits = _find_reflective_access(root)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["name"], "olt_run")

    def test_dynamic_import_of_snmp_transport_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "sample.py").write_text(
                "import importlib\ns = importlib.import_module('snmp')\n",
                encoding="utf-8",
            )
            hits = _find_reflective_access(root)
            self.assertEqual(hits[0]["kind"], "import_module")

    def test_rpc_handler_registry_is_checked_against_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "olt_connection_service.py").write_text(
                "def build_handlers(manager):\n    return {'known.method': fn, 'unknown.method': fn}\n",
                encoding="utf-8",
            )
            (root / "olt_rpc_server.py").write_text(
                "ALLOWED_METHODS = frozenset({'known.method'})\n",
                encoding="utf-8",
            )
            handlers, allowed = _handler_registry(root)
            self.assertEqual(handlers - allowed, {"unknown.method"})


class GuardAndRepositoryPolicyTests(unittest.TestCase):
    def test_repository_policy_passes_reviewed_baseline(self):
        result = check_policy(ROOT, BASELINE)
        self.assertTrue(result["ok"], result["errors"])
        self.assertEqual(result["summary"]["new_route_sites"], 0)
        self.assertEqual(result["summary"]["reflective_access_sites"], 0)
        self.assertEqual(result["summary"]["rpc_handlers_missing_allowlist"], 0)
        self.assertEqual(result["summary"]["guard_contract_errors"], 0)
        self.assertEqual(result["summary"]["path_sensitive_contract_errors"], 0)

    def test_raw_snmp_session_requires_guard_in_enclosing_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "olt_driver.py").write_text(
                "def olt_run():\n    assert_flask_direct_olt_access_allowed()\n"
                "def olt_run_write():\n    assert_flask_direct_olt_access_allowed()\n",
                encoding="utf-8",
            )
            (root / "snmp.py").write_text(
                "def _session():\n    assert_flask_direct_olt_access_allowed()\n",
                encoding="utf-8",
            )
            (root / "routes").mkdir()
            (root / "routes" / "diag.py").write_text(
                "def endpoint():\n"
                "    assert_flask_direct_olt_access_allowed()\n"
                "    async def walk():\n"
                "        SnmpSession()\n",
                encoding="utf-8",
            )
            self.assertEqual(_guard_contracts(root), [])

    def test_raw_snmp_session_without_guard_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "olt_driver.py").write_text(
                "def olt_run():\n    assert_flask_direct_olt_access_allowed()\n"
                "def olt_run_write():\n    assert_flask_direct_olt_access_allowed()\n",
                encoding="utf-8",
            )
            (root / "snmp.py").write_text(
                "def _session():\n    assert_flask_direct_olt_access_allowed()\n",
                encoding="utf-8",
            )
            (root / "routes").mkdir()
            (root / "routes" / "diag.py").write_text(
                "def endpoint():\n    async def walk():\n        SnmpSession()\n",
                encoding="utf-8",
            )
            self.assertTrue(any("raw SnmpSession" in e for e in _guard_contracts(root)))

    def test_known_local_manager_helpers_have_owner_selectors(self):
        self.assertEqual(_path_sensitive_contracts(ROOT), [])

    def test_owner_selector_must_control_a_conditional(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "routes").mkdir()
            (root / "routes" / "sample.py").write_text(
                "def endpoint():\n"
                "    flask_owns_olt_connections()\n"
                "    cm.reset_olt_pool('192.0.2.1')\n",
                encoding="utf-8",
            )
            self.assertFalse(_function_has_if_selector(
                root, "routes/sample.py", "endpoint", {"flask_owns_olt_connections"}
            ))


if __name__ == "__main__":
    unittest.main(verbosity=2)
