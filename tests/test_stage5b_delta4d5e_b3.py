"""Delta 4D5E-B3: zero silent-fallback and service-owner enforcement tests."""
from __future__ import annotations

import ast
import os
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from olt_rpc_adapter import OltReadOnlyRpcAdapter, OltRpcUnavailable
from olt_rpc_client import RpcError
from olt_service_ownership import (
    OltOwnershipError, flask_owns_olt_connections, olt_rpc_route_enabled,
)

ROOT = Path(__file__).resolve().parents[1]


class RpcFailureClassificationTests(unittest.TestCase):
    def _flask_stub(self):
        flask = types.ModuleType("flask")
        flask.g = types.SimpleNamespace()
        flask.has_request_context = lambda: True
        return flask

    def test_transport_failure_is_terminal_and_marks_http_request(self):
        flask = self._flask_stub()
        with patch.dict(sys.modules, {"flask": flask}), \
             patch("olt_rpc_adapter.RpcClient.call",
                   new=AsyncMock(side_effect=OSError("socket unavailable"))):
            adapter = OltReadOnlyRpcAdapter(token="t" * 40)
            with self.assertRaises(OltRpcUnavailable):
                adapter._call("diagnostics.optical", {"olt": "OLT-A", "onu": "gpon-onu_1/1/1:1"})
        self.assertTrue(flask.g.olt_rpc_unavailable)

    def test_rpc_timeout_is_terminal_and_marks_http_request(self):
        flask = self._flask_stub()
        with patch.dict(sys.modules, {"flask": flask}), \
             patch("olt_rpc_adapter.RpcClient.call",
                   new=AsyncMock(side_effect=TimeoutError("deadline"))):
            adapter = OltReadOnlyRpcAdapter(token="t" * 40)
            with self.assertRaises(OltRpcUnavailable):
                adapter._call("diagnostics.optical", {})
        self.assertTrue(flask.g.olt_rpc_unavailable)

    def test_remote_internal_error_is_terminal(self):
        flask = self._flask_stub()
        with patch.dict(sys.modules, {"flask": flask}), \
             patch("olt_rpc_adapter.RpcClient.call",
                   new=AsyncMock(side_effect=RpcError("internal", "failed"))):
            adapter = OltReadOnlyRpcAdapter(token="t" * 40)
            with self.assertRaises(OltRpcUnavailable):
                adapter._call("diagnostics.optical", {})
        self.assertTrue(flask.g.olt_rpc_unavailable)

    def test_remote_bad_request_remains_a_client_error_not_an_outage(self):
        flask = self._flask_stub()
        with patch.dict(sys.modules, {"flask": flask}), \
             patch("olt_rpc_adapter.RpcClient.call",
                   new=AsyncMock(side_effect=RpcError("bad_request", "invalid params"))):
            adapter = OltReadOnlyRpcAdapter(token="t" * 40)
            with self.assertRaisesRegex(ValueError, "invalid params"):
                adapter._call("diagnostics.optical", {})
        self.assertFalse(getattr(flask.g, "olt_rpc_unavailable", False))

    def test_missing_rpc_token_is_terminal_and_marks_request(self):
        flask = self._flask_stub()
        with patch.dict(sys.modules, {"flask": flask}):
            with self.assertRaises(OltRpcUnavailable):
                OltReadOnlyRpcAdapter(token="short")
        self.assertTrue(flask.g.olt_rpc_unavailable)


class ServiceOwnerRouteAuditTests(unittest.TestCase):
    def test_monitor_routes_use_shared_owner_policy_not_feature_flag_only(self):
        source = (ROOT / "routes/monitor.py").read_text()
        tree = ast.parse(source)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_rpc_enabled")
        body = ast.get_source_segment(source, fn)
        self.assertIn('olt_rpc_route_enabled("OLT_RPC_ROUTING")', body)
        self.assertNotIn("os.environ", body)
        self.assertTrue(olt_rpc_route_enabled("OLT_RPC_ROUTING", {
            "OLT_CONNECTION_OWNER": "service", "OLT_RPC_ROUTING": "0"
        }))

    def test_oxidized_pool_resets_are_owner_gated(self):
        source = (ROOT / "routes/oxidized.py").read_text()
        tree = ast.parse(source)
        for name in ("_sync_olts_from_nodes", "sync_ips_from_oxidized"):
            fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
            body = ast.get_source_segment(source, fn)
            if name == "_sync_olts_from_nodes":
                self.assertIn("if flask_owns_olt_connections()", body)
            else:
                self.assertIn("if not flask_owns_olt_connections()", body)
            self.assertIn("monitor_reconcile_pools", body)
            self.assertIn("cm.reset_olt_pool", body)

    def test_app_after_request_promotes_rpc_failure_to_503(self):
        source = (ROOT / "app.py").read_text()
        self.assertIn('getattr(g, "olt_rpc_unavailable", False)', source)
        self.assertIn("OLT Connection Service is unavailable; no local fallback was attempted", source)
        self.assertIn("return make_response(jsonify({", source)
        self.assertIn("}), 503)", source)

    def test_api_v1_safe_error_maps_rpc_unavailable_to_503(self):
        source = (ROOT / "routes/api_v1.py").read_text()
        tree = ast.parse(source)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_safe_err")
        body = ast.get_source_segment(source, fn)
        self.assertIn("OltRpcUnavailable", body)
        self.assertIn("return err(str(e), 503)", body)

    def test_register_auto_uses_typed_rpc_for_all_preflight_reads(self):
        source = (ROOT / "routes/api_v1.py").read_text()
        tree = ast.parse(source)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                  and n.name == "v1_onu_register_auto")
        body = ast.get_source_segment(source, fn)
        self.assertIn('olt_rpc_route_enabled("OLT_RPC_ROUTING")', body)
        self.assertIn("rpc.reg_unconfigured", body)
        self.assertIn("rpc.reg_free_lead", body)
        self.assertIn("rpc.reg_detect", body)
        self.assertIn("_uncfg_list(olt_name)", body)  # Flask-owner branch only
        self.assertIn("_free_lead(olt_name, olt_port)", body)
        self.assertIn("_detect_core(olt_name, sn)", body)

    def test_decorated_olt_routes_are_owner_gated_or_metadata_only(self):
        direct_markers = (
            "get_olt_config", "olt_run(", "olt_run_write(", "snmp_",
            "SnmpSession(", "host_is_down(", "_port_states_any",
            "_olt_states_any", "_uncfg_list", "_free_lead(",
            "_detect_core(", "_poll_onu_signals(", "cm.get_rogue",
            "reset_olt_pool", "check_uncfg_tasks", "monitor_snapshot(",
        )
        metadata_only = {
            ("routes/api_v1.py", "v1_onu_search_global"),
            ("routes/copy_onu.py", "generate"),
        }
        found = set()
        for path in (ROOT / "routes").glob("*.py"):
            source = path.read_text()
            tree = ast.parse(source)
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not node.decorator_list:
                    continue
                body = ast.get_source_segment(source, node) or ""
                if not any(marker in body for marker in direct_markers):
                    continue
                key = (str(path.relative_to(ROOT)), node.name)
                found.add(key)
                owner_gated = any(marker in body for marker in (
                    "olt_rpc_route_enabled", "flask_owns_olt_connections", "_rpc_enabled()"
                ))
                if key in metadata_only:
                    self.assertNotIn("olt_run(", body)
                    self.assertNotIn("olt_run_write(", body)
                    self.assertNotIn("SnmpSession(", body)
                    self.assertNotIn("snmp_", body)
                else:
                    self.assertTrue(owner_gated, key)
        self.assertEqual(found & metadata_only, metadata_only)
        self.assertEqual(len(found), 61)

    def test_registration_save_signal_uses_service_owned_signal_rpc(self):
        source = (ROOT / "routes/reg.py").read_text()
        tree = ast.parse(source)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                  and n.name == "save_signal")
        body = ast.get_source_segment(source, fn)
        self.assertIn('olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA")', body)
        self.assertIn(".signal_poll(olt_name, onu_iface)", body)
        self.assertIn("_poll_onu_signals(olt_name, cfg, onu_iface)", body)

    def test_direct_transport_boundaries_remain_guarded(self):
        driver = (ROOT / "olt_driver.py").read_text()
        snmp = (ROOT / "snmp.py").read_text()
        incidents = (ROOT / "incidents.py").read_text()
        for name in ("def olt_run(", "def olt_run_write("):
            start = driver.index(name)
            body = driver[start:driver.find("\ndef ", start + 5)]
            self.assertIn("assert_flask_direct_olt_access_allowed()", body)
        start = snmp.index("def _session(")
        body = snmp[start:snmp.find("\ndef ", start + 5)]
        self.assertIn("assert_flask_direct_olt_access_allowed()", body)
        start = incidents.index("def host_alive(")
        body = incidents[start:incidents.find("\ndef ", start + 5)]
        self.assertIn("assert_flask_direct_olt_access_allowed()", body)
        self.assertLess(body.index("assert_flask_direct_olt_access_allowed()"),
                        body.index("asyncio.open_connection"))

    def test_connection_manager_tcp_probe_is_blocked_before_socket_creation(self):
        import asyncio
        telnet_stub = types.ModuleType("telnetlib3")
        with patch.dict(sys.modules, {"telnetlib3": telnet_stub}):
            from connection_manager import _probe_tcp
        with patch.dict(os.environ, {
            "OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "flask"
        }, clear=False), patch("asyncio.open_connection") as open_connection:
            with self.assertRaises(OltOwnershipError):
                asyncio.run(_probe_tcp("192.0.2.10", timeout=0.1))
        open_connection.assert_not_called()

    def test_connection_manager_pool_creation_is_blocked_before_telnet_creation(self):
        import asyncio
        telnet_stub = types.ModuleType("telnetlib3")
        with patch.dict(sys.modules, {"telnetlib3": telnet_stub}):
            from connection_manager import ConnectionManager
        manager = object.__new__(ConnectionManager)
        with patch.dict(os.environ, {
            "OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "flask"
        }, clear=False):
            with self.assertRaises(OltOwnershipError):
                asyncio.run(manager._ensure_pool(
                    "192.0.2.10", "u", "p", "Username:", "Password:", "#", "terminal length 0"))

    def test_oxidized_pool_lifecycle_uses_owner_not_route_feature_flag(self):
        self.assertTrue(flask_owns_olt_connections({
            "OLT_CONNECTION_OWNER": "flask", "OLT_RPC_ROUTING": "1"
        }))
        self.assertFalse(flask_owns_olt_connections({
            "OLT_CONNECTION_OWNER": "service", "OLT_RPC_ROUTING": "0"
        }))
        source = (ROOT / "routes/oxidized.py").read_text()
        self.assertIn("flask_owns_olt_connections()", source)

    def test_oxidized_rpc_failure_is_terminal_for_duplicate_endpoints(self):
        source = (ROOT / "routes/oxidized.py").read_text()
        tree = ast.parse(source)
        for name in ("duplicates_check", "duplicates_delete"):
            fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
            body = ast.get_source_segment(source, fn)
            self.assertIn("OLT service unavailable", body)
            self.assertIn(", 503", body)


if __name__ == "__main__":
    unittest.main()
