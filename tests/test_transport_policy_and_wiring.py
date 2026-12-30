"""Consolidated AST transport policy, adversarial CLI, fail-closed ownership, and RPC integration tests."""
from __future__ import annotations

import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
BASELINE = ROOT / 'policy' / 'olt_transport_route_baseline.json'

def _install_minus_s_stubs() -> None:
    for mod in ('config', 'telnetlib3', 'werkzeug'):
        try:
            __import__(mod)
        except ImportError:
            if mod == 'config' and 'config' not in sys.modules:
                cfg = types.ModuleType('config')
                cfg.DB_HOST = ''
                cfg.DB_NAME = ''
                cfg.DB_PASSWORD = ''
                cfg.DB_PATH = '/tmp/olt-man-minus-s-test.sqlite'
                cfg.DB_PORT = 3306
                cfg.DB_TYPE = 'sqlite'
                cfg.DB_USER = ''
                cfg.DEFAULT_SETTINGS = {}
                cfg.SETTINGS_FILE = '/tmp/olt-man-minus-s-settings.json'
                cfg.USERS_FILE = '/tmp/olt-man-minus-s-users.json'
                sys.modules['config'] = cfg
            elif mod == 'telnetlib3' and 'telnetlib3' not in sys.modules:
                t = types.ModuleType('telnetlib3')
                t.open_connection = AsyncMock()
                sys.modules['telnetlib3'] = t
            elif mod == 'werkzeug' and 'werkzeug' not in sys.modules:
                w = types.ModuleType('werkzeug')
                sec = types.ModuleType('werkzeug.security')
                sec.generate_password_hash = lambda value, *a, **k: 'test-hash'
                sec.check_password_hash = lambda hashed, value: True
                w.security = sec
                sys.modules['werkzeug'] = w
                sys.modules['werkzeug.security'] = sec

_install_minus_s_stubs()

import importlib.util
import os
import unittest
from unittest.mock import Mock, patch
from olt_service.ownership import (
    OltOwnershipError,
    assert_flask_direct_olt_access_allowed,
    flask_direct_olt_access_allowed,
    olt_connection_process,
    olt_rpc_route_enabled,
)
import ast
import asyncio
import re
import olt_rpc.diag_extra as diag_rpc
from unittest.mock import AsyncMock, patch
from olt_rpc.adapter import OltReadOnlyRpcAdapter, OltRpcUnavailable
from olt_rpc.client import RpcError
from olt_service.ownership import (
    OltOwnershipError, flask_owns_olt_connections, olt_rpc_route_enabled,
)
from unittest.mock import AsyncMock, Mock, patch
from olt_service.ownership import incident_background_owner_allowed
import tempfile
from tools.olt_transport_ast import scan_file, scan_tree
import json
from tools.olt_transport_policy import (
    PROTECTED_CATEGORIES, _find_reflective_access, _guard_contracts,
    _handler_registry, _path_sensitive_contracts, _function_has_if_selector,
    check_policy, route_fingerprints,
)
import shutil
import subprocess
import threading
import time
from olt_connection_service import build_handlers
from olt_rpc.client import RpcClient, RpcError
from olt_rpc.server import RpcServer, ALLOWED_METHODS


# ══ From test_stage5b_delta4d5d_4d5e_a.py ═════════════════════════════════════════════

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
        source = (root / "routes/diag.py").read_text(encoding="utf-8")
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
            source = (root / relative).read_text(encoding="utf-8")
            self.assertIn("from olt_service.ownership import olt_rpc_route_enabled", source)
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



# ══ From test_stage5b_delta4d5d_4d5e_b2.py ═════════════════════════════════════════════

class DiagnosticRpcValidationTests(unittest.TestCase):
    def test_olt_and_onu_identity_validation(self):
        self.assertEqual(diag_rpc._olt({"olt": "OLT-A"}), "OLT-A")
        self.assertEqual(diag_rpc._onu({"olt": "OLT-A", "onu": "gpon-onu_1/2/3:4"}),
                         ("OLT-A", "gpon-onu_1/2/3:4"))
        for bad in ("", "OLT\nA", "A" * 129):
            with self.assertRaises(ValueError):
                diag_rpc._olt({"olt": bad})
        with self.assertRaises(ValueError):
            diag_rpc._onu({"olt": "OLT-A", "onu": "gpon-onu_1/2/3:4; reload"})

    def test_port_and_oid_validation(self):
        self.assertEqual(diag_rpc._port({
            "olt": "OLT-A", "olt_port": "gpon-olt_1/2/3"
        }), ("OLT-A", "gpon-olt_1/2/3"))
        with self.assertRaises(ValueError):
            diag_rpc._port({"olt": "OLT-A", "olt_port": "gpon-olt_1/2/3;reload"})
        self.assertRegex("1.3.6.1.2.1", diag_rpc._OID_RE)
        self.assertIsNone(diag_rpc._OID_RE.fullmatch("1..3"))
        self.assertIsNone(diag_rpc._OID_RE.fullmatch("show version"))

    def test_apply_cfg_rejects_empty_commands_and_invalid_index_before_io(self):
        base = {"olt": "OLT-A", "onu": "gpon-onu_1/2/3:4"}
        with self.assertRaises(ValueError):
            asyncio.run(diag_rpc.apply_cfg(base))
        with self.assertRaises(ValueError):
            asyncio.run(diag_rpc.apply_cfg({
                **base, "iface_cmds": "description test", "vport_idx": 0
            }))

    def test_snmp_interval_is_clamped_and_type_checked(self):
        with self.assertRaises(ValueError):
            asyncio.run(diag_rpc.snmp_interfaces({"olt": "OLT-A", "interval": "fast"}))
        # Invalid OLT prevents transport/config lookup after interval validation.
        with self.assertRaises(ValueError):
            asyncio.run(diag_rpc.snmp_interfaces({"olt": "bad\nname", "interval": 2}))


class DiagnosticRpcWiringTests(unittest.TestCase):
    def test_service_registers_diagnostic_methods(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / "olt_connection_service.py").read_text(encoding="utf-8")
        required = (
            "diagnostics.onu_aggregate", "diagnostics.signal_poll",
            "diagnostics.onu_config", "diagnostics.iface_config",
            "diagnostics.apply_cfg", "diagnostics.olt_clock",
            "diagnostics.olt_uptime", "diagnostics.olt_vlan", "diagnostics.olt_signals_all",
            "diagnostics.snmp_sysinfo", "diagnostics.snmp_interfaces",
            "diagnostics.snmp_walk_debug",
        )
        for method in required:
            self.assertIn(f'"{method}"', source)

    def test_build_handlers_wires_all_methods_with_no_server_allowlist_mismatch(self):
        from types import SimpleNamespace
        from olt_connection_service import build_handlers
        from olt_rpc.server import ALLOWED_METHODS
        handlers = build_handlers(SimpleNamespace())
        required = {
            "diagnostics.onu_aggregate", "diagnostics.signal_poll",
            "diagnostics.onu_config", "diagnostics.iface_config",
            "diagnostics.apply_cfg", "diagnostics.olt_clock",
            "diagnostics.olt_uptime", "diagnostics.olt_vlan", "diagnostics.olt_signals_all",
            "diagnostics.snmp_sysinfo", "diagnostics.snmp_interfaces",
            "diagnostics.snmp_walk_debug",
        }
        self.assertTrue(required.issubset(handlers))
        self.assertFalse(set(handlers) - ALLOWED_METHODS)

    def test_rpc_server_allowlists_diagnostic_methods(self):
        from olt_rpc.server import ALLOWED_METHODS
        required = {
            "diagnostics.onu_aggregate", "diagnostics.signal_poll",
            "diagnostics.onu_config", "diagnostics.iface_config",
            "diagnostics.apply_cfg", "diagnostics.olt_clock",
            "diagnostics.olt_uptime", "diagnostics.olt_vlan", "diagnostics.olt_signals_all",
            "diagnostics.snmp_sysinfo", "diagnostics.snmp_interfaces",
            "diagnostics.snmp_walk_debug",
        }
        self.assertTrue(required.issubset(ALLOWED_METHODS))

    def test_adapter_exposes_diagnostic_methods(self):
        root = Path(__file__).resolve().parents[1]
        tree = ast.parse((root / "olt_rpc" / "adapter.py").read_text(encoding="utf-8"))
        methods = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        self.assertTrue({
            "onu_aggregate", "signal_poll", "onu_config", "iface_config",
            "apply_cfg", "olt_clock", "olt_uptime", "olt_vlan", "olt_signals_all",
            "snmp_sysinfo", "snmp_interfaces", "snmp_walk_debug",
        }.issubset(methods))

    def test_diag_preflight_does_not_probe_from_flask_in_service_owner_mode(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / "routes/diag.py").read_text(encoding="utf-8")
        start = source.index("def _fast_fail_dead_olt():")
        end = source.find("\n_RE_ONU", start)
        body = source[start:end]
        selector = body.index('olt_rpc_route_enabled("OLT_RPC_ROUTING")')
        network_probe = body.index("host_is_down")
        self.assertLess(selector, network_probe)

    def test_diagnostic_routes_use_service_owner_rpc_selector(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / "routes/diag.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        expected = {
            "onu", "signal_poll", "onu_config", "iface_config", "apply_cfg",
            "olt_clock", "olt_uptime", "olt_vlan", "olt_signals_all", "snmp_sysinfo",
            "snmp_interfaces", "snmp_walk_debug",
        }
        found = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in expected:
                body = ast.get_source_segment(source, node)
                self.assertIn('olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA")', body,
                              node.name)
                found.add(node.name)
        self.assertEqual(found, expected)



# ══ From test_stage5b_delta4d5e_b3.py ═════════════════════════════════════════════

class RpcFailureClassificationTests(unittest.TestCase):
    def _flask_stub(self):
        flask = types.ModuleType("flask")
        flask.g = types.SimpleNamespace()
        flask.has_request_context = lambda: True
        return flask

    def test_transport_failure_is_terminal_and_marks_http_request(self):
        flask = self._flask_stub()
        with patch.dict(sys.modules, {"flask": flask}), \
             patch("olt_rpc.adapter.RpcClient.call",
                   new=AsyncMock(side_effect=OSError("socket unavailable"))):
            adapter = OltReadOnlyRpcAdapter(token="t" * 40)
            with self.assertRaises(OltRpcUnavailable):
                adapter._call("diagnostics.optical", {"olt": "OLT-A", "onu": "gpon-onu_1/1/1:1"})
        self.assertTrue(flask.g.olt_rpc_unavailable)

    def test_rpc_timeout_is_terminal_and_marks_http_request(self):
        flask = self._flask_stub()
        with patch.dict(sys.modules, {"flask": flask}), \
             patch("olt_rpc.adapter.RpcClient.call",
                   new=AsyncMock(side_effect=TimeoutError("deadline"))):
            adapter = OltReadOnlyRpcAdapter(token="t" * 40)
            with self.assertRaises(OltRpcUnavailable):
                adapter._call("diagnostics.optical", {})
        self.assertTrue(flask.g.olt_rpc_unavailable)

    def test_remote_internal_error_is_terminal(self):
        flask = self._flask_stub()
        with patch.dict(sys.modules, {"flask": flask}), \
             patch("olt_rpc.adapter.RpcClient.call",
                   new=AsyncMock(side_effect=RpcError("internal", "failed"))):
            adapter = OltReadOnlyRpcAdapter(token="t" * 40)
            with self.assertRaises(OltRpcUnavailable):
                adapter._call("diagnostics.optical", {})
        self.assertTrue(flask.g.olt_rpc_unavailable)

    def test_remote_bad_request_remains_a_client_error_not_an_outage(self):
        flask = self._flask_stub()
        with patch.dict(sys.modules, {"flask": flask}), \
             patch("olt_rpc.adapter.RpcClient.call",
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
        source = (ROOT / "routes/monitor.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_rpc_enabled")
        body = ast.get_source_segment(source, fn)
        self.assertIn('olt_rpc_route_enabled("OLT_RPC_ROUTING")', body)
        self.assertNotIn("os.environ", body)
        self.assertTrue(olt_rpc_route_enabled("OLT_RPC_ROUTING", {
            "OLT_CONNECTION_OWNER": "service", "OLT_RPC_ROUTING": "0"
        }))

    def test_oxidized_pool_resets_are_owner_gated(self):
        source = (ROOT / "routes/oxidized.py").read_text(encoding="utf-8")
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
        source = (ROOT / "app.py").read_text(encoding="utf-8")
        self.assertIn('getattr(g, "olt_rpc_unavailable", False)', source)
        self.assertIn("OLT Connection Service is unavailable; no local fallback was attempted", source)
        self.assertIn("return make_response(jsonify({", source)
        self.assertIn("}), 503)", source)

    def test_api_v1_safe_error_maps_rpc_unavailable_to_503(self):
        source = (ROOT / "routes/api_v1.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_safe_err")
        body = ast.get_source_segment(source, fn)
        self.assertIn("OltRpcUnavailable", body)
        self.assertIn("return err(str(e), 503)", body)

    def test_register_auto_uses_typed_rpc_for_all_preflight_reads(self):
        source = (ROOT / "routes/api_v1.py").read_text(encoding="utf-8")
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
            ("routes/copy_onu.py", "generate"),
        }
        found = set()
        for path in (ROOT / "routes").glob("*.py"):
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source)
            for node in ast.walk(tree):
                if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) or not node.decorator_list:
                    continue
                body = ast.get_source_segment(source, node) or ""
                if not any(marker in body for marker in direct_markers):
                    continue
                key = (path.relative_to(ROOT).as_posix(), node.name)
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
        self.assertIn(("routes/diag.py", "snmp_port_admin"), found)
        self.assertEqual(len(found), 61)

    def test_registration_save_signal_uses_service_owned_signal_rpc(self):
        source = (ROOT / "routes/reg.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                  and n.name == "save_signal")
        body = ast.get_source_segment(source, fn)
        self.assertIn('olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA")', body)
        self.assertIn(".signal_poll(olt_name, onu_iface)", body)
        self.assertIn("_poll_onu_signals(olt_name, cfg, onu_iface)", body)

    def test_direct_transport_boundaries_remain_guarded(self):
        driver = (ROOT / "olt_driver.py").read_text(encoding="utf-8")
        snmp = (ROOT / "snmp.py").read_text(encoding="utf-8")
        incidents = (ROOT / "incidents.py").read_text(encoding="utf-8")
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
        source = (ROOT / "routes/oxidized.py").read_text(encoding="utf-8")
        self.assertIn("flask_owns_olt_connections()", source)

    def test_oxidized_rpc_failure_is_terminal_for_duplicate_endpoints(self):
        source = (ROOT / "routes/oxidized.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        for name in ("duplicates_check", "duplicates_delete"):
            fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)
            body = ast.get_source_segment(source, fn)
            self.assertIn("OLT service unavailable", body)
            self.assertIn(", 503", body)



# ══ From test_stage5b_delta4d5e_c.py ═════════════════════════════════════════════

class IncidentWorkerOwnershipTests(unittest.TestCase):
    def test_worker_owner_is_flask_in_legacy_mode(self):
        self.assertTrue(incident_background_owner_allowed({
            "OLT_CONNECTION_OWNER": "flask", "OLT_CONNECTION_PROCESS": "flask"
        }))
        self.assertFalse(incident_background_owner_allowed({
            "OLT_CONNECTION_OWNER": "flask", "OLT_CONNECTION_PROCESS": "service"
        }))

    def test_worker_owner_is_service_when_service_owns_connections(self):
        self.assertTrue(incident_background_owner_allowed({
            "OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "service"
        }))
        self.assertFalse(incident_background_owner_allowed({
            "OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "flask"
        }))

    def test_start_background_does_not_spawn_in_non_owner_process(self):
        import incidents
        with patch.dict(os.environ, {
            "OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "flask"
        }, clear=False), patch.object(incidents.threading, "Thread") as thread:
            self.assertFalse(incidents.start_background())
        thread.assert_not_called()

    def test_worker_has_cooperative_stop_and_join(self):
        import incidents
        fake_thread = Mock()
        fake_thread.is_alive.return_value = False
        with patch.dict(os.environ, {
            "OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "service"
        }, clear=False), patch.object(incidents.threading, "Thread", return_value=fake_thread):
            # Avoid duplicate global state from another test/process.
            incidents._bg_thread = None
            incidents._bg_started = False
            self.assertTrue(incidents.start_background())
            fake_thread.start.assert_called_once()
            self.assertTrue(incidents.stop_background(timeout=0.1))
            fake_thread.join.assert_called_once()


class RcaReachabilityTests(unittest.TestCase):
    def test_service_owner_routes_switch_probe_through_rpc(self):
        import incident_rca
        adapter = Mock()
        adapter.incidents_host_alive.return_value = {"host": "192.0.2.10", "alive": True}
        with patch("olt_service.ownership.flask_owns_olt_connections", return_value=False), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter", return_value=adapter), \
             patch("incidents.host_alive") as local_probe:
            incident_rca._alive_cache.clear()
            self.assertTrue(incident_rca._alive("192.0.2.10"))
        adapter.incidents_host_alive.assert_called_once_with("192.0.2.10")
        local_probe.assert_not_called()

    def test_rpc_failure_means_unknown_not_down(self):
        import incident_rca
        adapter = Mock()
        adapter.incidents_host_alive.side_effect = OSError("rpc down")
        with patch("olt_service.ownership.flask_owns_olt_connections", return_value=False), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter", return_value=adapter):
            incident_rca._alive_cache.clear()
            self.assertIsNone(incident_rca._alive("192.0.2.11"))


class IncidentHostRpcTests(unittest.IsolatedAsyncioTestCase):
    async def test_host_probe_is_allowlisted_to_olt_and_switch_hosts(self):
        import olt_rpc.incidents as olt_rpc_incidents
        db_stub = types.ModuleType("db")
        db_stub.load_settings = lambda: {
            "olts": [{"name": "OLT-A", "host": "192.0.2.1"}],
            "incidents": {"topology": {"switches": {
                "SW-A": {"ip": "192.0.2.2"}
            }}}
        }
        with patch.dict(sys.modules, {"db": db_stub}), \
             patch.object(olt_rpc_incidents, "_host_alive", return_value=True) as probe:
            self.assertTrue((await olt_rpc_incidents.host_alive({
                "host": "192.0.2.2", "timeout": 1.0
            }))["alive"])
            with self.assertRaises(ValueError):
                await olt_rpc_incidents.host_alive({"host": "198.51.100.99"})
        probe.assert_called_once_with("192.0.2.2", 1.0)

    async def test_invalid_host_or_timeout_is_rejected(self):
        import olt_rpc.incidents as olt_rpc_incidents
        with self.assertRaises(ValueError):
            await olt_rpc_incidents.host_alive({"host": "bad;host"})
        with self.assertRaises(ValueError):
            await olt_rpc_incidents.host_alive({"host": "192.0.2.1", "timeout": True})


class HealthProbeOwnershipTests(unittest.IsolatedAsyncioTestCase):
    async def test_bras_probe_remains_available_in_service_owner_flask(self):
        import connection_manager
        with patch.dict(os.environ, {
            "OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "flask"
        }, clear=False), patch.object(connection_manager.asyncio, "open_connection",
                                      new=AsyncMock(return_value=(None, Mock()))) as open_conn:
            result = await connection_manager._probe_tcp(
                "192.0.2.20", resource_kind="bras")
        self.assertIsNone(result)
        open_conn.assert_awaited_once()

    async def test_olt_probe_remains_blocked_in_service_owner_flask(self):
        import connection_manager
        from olt_service.ownership import OltOwnershipError
        with patch.dict(os.environ, {
            "OLT_CONNECTION_OWNER": "service", "OLT_CONNECTION_PROCESS": "flask"
        }, clear=False), patch.object(connection_manager.asyncio, "open_connection",
                                      new=AsyncMock()) as open_conn:
            with self.assertRaises(OltOwnershipError):
                await connection_manager._probe_tcp("192.0.2.1")
        open_conn.assert_not_awaited()

    async def test_health_probe_selects_bras_kind_only_for_bras_targets(self):
        import connection_manager
        manager = connection_manager.ConnectionManager.__new__(
            connection_manager.ConnectionManager)
        manager._olt_pools = {}
        manager._pool_locks = {}
        probe = AsyncMock(return_value=None)
        with patch.object(connection_manager, "_probe_tcp", new=probe):
            await manager._health_probe("192.0.2.20", [{"kind": "bras"}])
            probe.assert_awaited_with("192.0.2.20", resource_kind="bras")
            probe.reset_mock()
            await manager._health_probe("192.0.2.1", [{"kind": "olt"}])
            probe.assert_awaited_with("192.0.2.1", resource_kind="olt")
            probe.reset_mock()
            await manager._health_probe("192.0.2.30", [
                {"kind": "bras"}, {"kind": "olt"}
            ])
            probe.assert_awaited_with("192.0.2.30", resource_kind="olt")


class ServiceWiringTests(unittest.TestCase):
    def test_incident_host_rpc_is_registered_and_allowlisted(self):
        from olt_connection_service import build_handlers
        from olt_rpc.server import ALLOWED_METHODS
        handlers = build_handlers(types.SimpleNamespace())
        self.assertIn("incidents.host_alive", handlers)
        self.assertIn("incidents.host_alive", ALLOWED_METHODS)

    def test_service_starts_and_stops_incident_worker(self):
        source = (ROOT / "olt_connection_service.py").read_text(encoding="utf-8")
        self.assertIn("start_incident_background", source)
        self.assertIn("stop_incident_background", source)
        self.assertLess(source.index("start_incident_background"),
                        source.index("start_service_monitors"))



# ══ From test_stage5b_delta4d5e_d1_ast.py ═════════════════════════════════════════════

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



# ══ From test_stage5b_delta4d5e_d2_policy.py ═════════════════════════════════════════════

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
            (root / "olt_rpc").mkdir(exist_ok=True)
            (root / "olt_rpc" / "server.py").write_text(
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



# ══ From test_stage5b_delta4d5e_d3_adversarial_cli.py ═════════════════════════════════════════════

class PolicyCliAdversarialTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "olt-man"
        shutil.copytree(
            ROOT, self.root,
            ignore=shutil.ignore_patterns(
                ".git", "__pycache__", ".pytest_cache", ".venv", "venv",
                "node_modules", "*.pyc", "*.pyo",
            ),
        )

    def run_policy(self):
        env = os.environ.copy()
        env["PYTHONPATH"] = "."
        return subprocess.run(
            [sys.executable, "-S", "-m", "tools.olt_transport_policy", "."],
            cwd=self.root, env=env, text=True, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, timeout=30,
        )

    def test_clean_checkout_and_bras_only_route_pass_real_cli(self):
        route = self.root / "routes" / "d3_bras_only.py"
        route.write_text(
            "from connection_manager import cm\n"
            "def endpoint():\n"
            "    return cm.bras_status('bras-a')\n",
            encoding="utf-8",
        )
        result = self.run_policy()
        self.assertEqual(result.returncode, 0, result.stdout)
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["summary"]["new_route_sites"], 0)

    def test_combined_adversarial_bypasses_fail_real_cli(self):
        route = self.root / "routes" / "d3_adversarial.py"
        route.write_text(
            "from olt_driver import olt_run as direct_run\n"
            "def endpoint(manager):\n"
            "    direct_run('OLT-A', [])\n"
            "    return getattr(manager, 'olt_run')('OLT-A', [])\n",
            encoding="utf-8",
        )

        service = self.root / "olt_connection_service.py"
        source = service.read_text(encoding="utf-8")
        needle = '"health.ping": health_ping,'
        self.assertIn(needle, source)
        service.write_text(
            source.replace(needle, needle + '\n        "d3.unauthorized": health_ping,', 1),
            encoding="utf-8",
        )

        driver = self.root / "olt_driver.py"
        source = driver.read_text(encoding="utf-8")
        guard = "    assert_flask_direct_olt_access_allowed()\n"
        self.assertIn(guard, source)
        driver.write_text(source.replace(guard, "", 1), encoding="utf-8")

        result = self.run_policy()
        self.assertEqual(result.returncode, 1, result.stdout)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertGreater(payload["summary"]["new_route_sites"], 0)
        self.assertGreater(payload["summary"]["reflective_access_sites"], 0)
        self.assertIn("d3.unauthorized", payload["rpc_handlers_missing_allowlist"])
        self.assertTrue(any("olt_run" in e for e in payload["guard_contract_errors"]))

    def test_syntax_error_fails_real_cli(self):
        route = self.root / "routes" / "d3_syntax_error.py"
        route.write_text("def broken(:\n    pass\n", encoding="utf-8")
        result = self.run_policy()
        self.assertEqual(result.returncode, 1, result.stdout)
        payload = json.loads(result.stdout)
        self.assertGreater(payload["summary"]["syntax_errors"], 0)



# ══ From test_stage5b_delta4d5e_d4_runtime_integration.py ═════════════════════════════════════════════

class RpcRuntimeHarness:
    def __init__(self, socket_path, token, handlers):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.server = RpcServer(str(socket_path), token, handlers)

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def submit(self, coroutine, timeout=5):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(timeout)

    def start(self):
        self.submit(self.server.start())
        return self

    def close(self, timeout=5):
        try:
            self.submit(self.server.close(timeout=timeout), timeout=timeout + 2)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(3)
            if self.thread.is_alive():
                raise AssertionError("RPC event-loop thread did not stop")

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.close()


@unittest.skipUnless(hasattr(asyncio, "start_unix_server"), "AF_UNIX server requires POSIX")
class Delta4D5ERuntimeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.socket_path = Path(self.tmp.name) / "olt-connection.sock"
        self.token = "D4-integration-test-token-" + ("x" * 40)
        self.manager = Mock()
        self.manager.status_snapshot.return_value = {
            "pools": {"192.0.2.10": {"sessions_total": 2}},
            "health": {"192.0.2.10": {"dead": False}},
        }
        self.handlers = build_handlers(self.manager)

    def test_production_handler_registry_is_allowlisted(self):
        self.assertIn("olt.status", self.handlers)
        self.assertTrue(set(self.handlers).issubset(ALLOWED_METHODS))
        self.assertEqual(len(self.handlers), 77)

    def test_flask_adapter_round_trips_through_real_service_socket(self):
        with RpcRuntimeHarness(self.socket_path, self.token, self.handlers):
            adapter = OltReadOnlyRpcAdapter(
                socket_path=str(self.socket_path), token=self.token, timeout=2
            )
            result = adapter.status("192.0.2.10")
        self.assertEqual(result["pool"]["sessions_total"], 2)
        self.assertFalse(result["health"]["dead"])
        self.manager.status_snapshot.assert_called()

    def test_wrong_token_fails_authentication_without_invoking_handler(self):
        with RpcRuntimeHarness(self.socket_path, self.token, self.handlers):
            client = RpcClient(str(self.socket_path), "wrong-token-" + ("z" * 40))
            with self.assertRaises(RpcError) as ctx:
                asyncio.run(client.call("manager.status"))
        self.assertEqual(ctx.exception.code, "unauthorized")
        self.manager.status_snapshot.assert_not_called()

    def test_unavailable_socket_is_terminal_and_does_not_fallback(self):
        adapter = OltReadOnlyRpcAdapter(
            socket_path=str(self.socket_path), token=self.token, timeout=0.2
        )
        with self.assertRaises(OltRpcUnavailable):
            adapter.status("192.0.2.10")
        self.manager.status_snapshot.assert_not_called()

    def test_unavailable_socket_marks_flask_request_for_503_handling(self):
        request_state = types.SimpleNamespace()
        flask_stub = types.SimpleNamespace(
            g=request_state, has_request_context=lambda: True
        )
        adapter = OltReadOnlyRpcAdapter(
            socket_path=str(self.socket_path), token=self.token, timeout=0.2
        )
        with patch.dict(sys.modules, {"flask": flask_stub}):
            with self.assertRaises(OltRpcUnavailable):
                adapter.status("192.0.2.10")
        self.assertTrue(getattr(request_state, "olt_rpc_unavailable", False))
        self.manager.status_snapshot.assert_not_called()

    def test_server_close_stops_accepting_and_drains_inflight_request(self):
        entered = threading.Event()
        release = threading.Event()

        async def slow(params):
            entered.set()
            await asyncio.to_thread(release.wait)
            return {"completed": True}

        harness = RpcRuntimeHarness(
            self.socket_path, self.token, {"health.ping": slow}
        ).start()
        result = []
        errors = []

        def invoke():
            try:
                result.append(asyncio.run(
                    RpcClient(str(self.socket_path), self.token, timeout=4)
                    .call("health.ping")
                ))
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=invoke)
        worker.start()
        try:
            self.assertTrue(entered.wait(2), "RPC handler was not entered")
            with self.assertRaises(TimeoutError):
                harness.submit(harness.server.close(timeout=0.02))
            self.assertEqual(harness.server.state, "STOPPING")
            self.assertFalse(self.socket_path.exists())
            release.set()
            worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(result, [{"completed": True}])
            harness.submit(harness.server.close(timeout=2))
            self.assertEqual(harness.server.state, "STOPPED")
        finally:
            release.set()
            if worker.is_alive():
                worker.join(3)
            harness.loop.call_soon_threadsafe(harness.loop.stop)
            harness.thread.join(3)



if __name__ == '__main__':
    unittest.main()
