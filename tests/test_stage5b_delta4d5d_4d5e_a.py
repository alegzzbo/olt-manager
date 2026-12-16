"""Delta 4D5E-A: fail-closed direct OLT ownership guards."""
import importlib.util
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from olt_service_ownership import (
    OltOwnershipError,
    assert_flask_direct_olt_access_allowed,
    flask_direct_olt_access_allowed,
    olt_connection_process,
    olt_rpc_route_enabled,
)


class DirectOltOwnershipPolicyTests(unittest.TestCase):
    def test_legacy_flask_owner_preserves_direct_access(self):
        env = {"OLT_CONNECTION_OWNER": "flask", "OLT_CONNECTION_PROCESS": "flask"}
        self.assertTrue(flask_direct_olt_access_allowed(env))
        assert_flask_direct_olt_access_allowed(env)

    def test_service_owner_blocks_flask_process(self):
        env = {"OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "flask"}
        self.assertFalse(flask_direct_olt_access_allowed(env))
        with self.assertRaises(OltOwnershipError):
            assert_flask_direct_olt_access_allowed(env)

    def test_service_owner_allows_service_process(self):
        env = {"OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "service"}
        self.assertTrue(flask_direct_olt_access_allowed(env))
        assert_flask_direct_olt_access_allowed(env)

    def test_unknown_process_role_fails_closed(self):
        env = {"OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "unexpected"}
        self.assertEqual(olt_connection_process(env), "flask")
        self.assertFalse(flask_direct_olt_access_allowed(env))

    def test_service_owner_defaults_to_flask_role(self):
        self.assertFalse(flask_direct_olt_access_allowed({"OLT_CONNECTION_OWNER": "service"}))

    def test_service_owner_forces_every_feature_rpc_route(self):
        for flag in ("OLT_RPC_ROUTING", "OLT_RPC_REG_READS", "OLT_RPC_COPY_READ",
                     "OLT_RPC_COPY_WRITE", "OLT_RPC_STATE_DIAGNOSTICS",
                     "OLT_RPC_DIAGNOSTICS_SEARCH", "OLT_RPC_DIAGNOSTICS_CARDS",
                     "OLT_RPC_OXIDIZED_DUPLICATES_CHECK",
                     "OLT_RPC_OXIDIZED_DUPLICATES_DELETE"):
            self.assertTrue(olt_rpc_route_enabled(flag, {
                "OLT_CONNECTION_OWNER": "service",
                flag: "0",
            }), flag)

    def test_flask_owner_keeps_feature_flags_opt_in(self):
        self.assertFalse(olt_rpc_route_enabled("OLT_RPC_REG_READS", {
            "OLT_CONNECTION_OWNER": "flask",
        }))
        self.assertTrue(olt_rpc_route_enabled("OLT_RPC_REG_READS", {
            "OLT_CONNECTION_OWNER": "flask",
            "OLT_RPC_REG_READS": "1",
        }))

    def test_direct_snmp_debug_endpoint_checks_ownership_before_session(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / "routes/diag.py").read_text()
        start = source.index("def snmp_walk_debug():")
        end = source.find("\n@diag_bp.", start)
        body = source[start:end if end >= 0 else None]
        guard = body.index("assert_flask_direct_olt_access_allowed()")
        session = body.index("SnmpSession(")
        self.assertLess(guard, session)

    def test_route_modules_use_shared_rpc_selection_policy(self):
        root = Path(__file__).resolve().parents[1]
        route_files = ("routes/reg.py", "routes/copy_onu.py", "routes/diag.py",
                       "routes/api_v1.py", "routes/oxidized.py", "routes/rogue.py")
        for relative in route_files:
            source = (root / relative).read_text()
            self.assertIn("from olt_service_ownership import olt_rpc_route_enabled", source)
            self.assertNotIn("os.environ.get(\"OLT_RPC_", source)
            self.assertNotIn("os.environ.get(\'OLT_RPC_", source)

    def test_blocked_request_is_marked_for_global_503_response(self):
        flask_stub = types.ModuleType("flask")
        flask_stub.g = types.SimpleNamespace()
        flask_stub.has_request_context = lambda: True
        with patch.dict(os.environ, {
            "OLT_CONNECTION_OWNER": "service",
            "OLT_CONNECTION_PROCESS": "flask",
        }, clear=False), patch.dict(sys.modules, {"flask": flask_stub}):
            with self.assertRaises(OltOwnershipError):
                assert_flask_direct_olt_access_allowed()
        self.assertTrue(flask_stub.g.olt_ownership_violation)


class DirectTransportGuardTests(unittest.TestCase):
    def test_snmp_session_is_blocked_before_transport_construction(self):
        import snmp
        with patch.dict(os.environ, {
            "OLT_CONNECTION_OWNER": "service",
            "OLT_CONNECTION_PROCESS": "flask",
        }, clear=False):
            with self.assertRaises(OltOwnershipError):
                snmp._session("192.0.2.1", "public", timeout=1.0)

    def _load_driver_with_stubs(self):
        root = Path(__file__).resolve().parents[1]
        db_stub = types.ModuleType("db")
        db_stub.load_settings = lambda: {}
        db_stub.load_settings_with_version = lambda: ({}, 0)
        db_stub.settings_version = lambda: 0
        cm_stub = types.SimpleNamespace(olt_run=Mock(return_value=["ok"]),
                                       olt_run_write=Mock(return_value=["ok"]))
        manager_stub = types.ModuleType("connection_manager")
        manager_stub.cm = cm_stub
        with patch.dict(sys.modules, {"db": db_stub,
                                      "connection_manager": manager_stub}):
            spec = importlib.util.spec_from_file_location(
                "olt_driver_guard_test_module", root / "olt_driver.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        return module, cm_stub

    def test_olt_driver_read_and_write_are_blocked_before_manager_call(self):
        olt_driver, manager = self._load_driver_with_stubs()
        cfg = {
            "host": "192.0.2.1", "username": "u", "password": "p",
            "username_prompt": "login:", "password_prompt": "password:",
            "prompt": "#",
        }
        with patch.dict(os.environ, {
            "OLT_CONNECTION_OWNER": "service",
            "OLT_CONNECTION_PROCESS": "flask",
        }, clear=False):
            with self.assertRaises(OltOwnershipError):
                olt_driver.olt_run("OLT-A", [("show version", "#")], cfg=cfg)
            with self.assertRaises(OltOwnershipError):
                olt_driver.olt_run_write("OLT-A", [("write", "#")], cfg=cfg)
            with self.assertRaises(OltOwnershipError):
                olt_driver.olt_cmd("OLT-A", "version")
        manager.olt_run.assert_not_called()
        manager.olt_run_write.assert_not_called()

    def test_olt_driver_allows_service_process(self):
        olt_driver, manager = self._load_driver_with_stubs()
        cfg = {
            "host": "192.0.2.1", "username": "u", "password": "p",
            "username_prompt": "login:", "password_prompt": "password:",
            "prompt": "#",
        }
        with patch.dict(os.environ, {
            "OLT_CONNECTION_OWNER": "service",
            "OLT_CONNECTION_PROCESS": "service",
        }, clear=False):
            result = olt_driver.olt_run("OLT-A", [("show version", "#")], cfg=cfg)
        self.assertEqual(result, ["ok"])
        manager.olt_run.assert_called_once()



if __name__ == "__main__":
    unittest.main()
