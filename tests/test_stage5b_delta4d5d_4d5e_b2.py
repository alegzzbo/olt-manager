"""Delta 4D5E-B2 tests for service-owned diagnostic RPC routing."""
import ast
import asyncio
import re
import unittest
from pathlib import Path

import olt_rpc_diag_extra as diag_rpc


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
    def test_service_registers_all_eleven_diagnostic_methods(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / "olt_connection_service.py").read_text()
        required = (
            "diagnostics.onu_aggregate", "diagnostics.signal_poll",
            "diagnostics.onu_config", "diagnostics.iface_config",
            "diagnostics.apply_cfg", "diagnostics.olt_clock",
            "diagnostics.olt_uptime", "diagnostics.olt_signals_all",
            "diagnostics.snmp_sysinfo", "diagnostics.snmp_interfaces",
            "diagnostics.snmp_walk_debug",
        )
        for method in required:
            self.assertIn(f'"{method}"', source)

    def test_build_handlers_wires_all_methods_with_no_server_allowlist_mismatch(self):
        from types import SimpleNamespace
        from olt_connection_service import build_handlers
        from olt_rpc_server import ALLOWED_METHODS
        handlers = build_handlers(SimpleNamespace())
        required = {
            "diagnostics.onu_aggregate", "diagnostics.signal_poll",
            "diagnostics.onu_config", "diagnostics.iface_config",
            "diagnostics.apply_cfg", "diagnostics.olt_clock",
            "diagnostics.olt_uptime", "diagnostics.olt_signals_all",
            "diagnostics.snmp_sysinfo", "diagnostics.snmp_interfaces",
            "diagnostics.snmp_walk_debug",
        }
        self.assertTrue(required.issubset(handlers))
        self.assertFalse(set(handlers) - ALLOWED_METHODS)

    def test_rpc_server_allowlists_all_eleven_methods(self):
        from olt_rpc_server import ALLOWED_METHODS
        required = {
            "diagnostics.onu_aggregate", "diagnostics.signal_poll",
            "diagnostics.onu_config", "diagnostics.iface_config",
            "diagnostics.apply_cfg", "diagnostics.olt_clock",
            "diagnostics.olt_uptime", "diagnostics.olt_signals_all",
            "diagnostics.snmp_sysinfo", "diagnostics.snmp_interfaces",
            "diagnostics.snmp_walk_debug",
        }
        self.assertTrue(required.issubset(ALLOWED_METHODS))

    def test_adapter_exposes_all_eleven_methods(self):
        root = Path(__file__).resolve().parents[1]
        tree = ast.parse((root / "olt_rpc_adapter.py").read_text())
        methods = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
        self.assertTrue({
            "onu_aggregate", "signal_poll", "onu_config", "iface_config",
            "apply_cfg", "olt_clock", "olt_uptime", "olt_signals_all",
            "snmp_sysinfo", "snmp_interfaces", "snmp_walk_debug",
        }.issubset(methods))

    def test_diag_preflight_does_not_probe_from_flask_in_service_owner_mode(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / "routes/diag.py").read_text()
        start = source.index("def _fast_fail_dead_olt():")
        end = source.find("\n_RE_ONU", start)
        body = source[start:end]
        selector = body.index('olt_rpc_route_enabled("OLT_RPC_ROUTING")')
        network_probe = body.index("host_is_down")
        self.assertLess(selector, network_probe)

    def test_all_eleven_routes_use_service_owner_rpc_selector(self):
        root = Path(__file__).resolve().parents[1]
        source = (root / "routes/diag.py").read_text()
        tree = ast.parse(source)
        expected = {
            "onu", "signal_poll", "onu_config", "iface_config", "apply_cfg",
            "olt_clock", "olt_uptime", "olt_signals_all", "snmp_sysinfo",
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


if __name__ == "__main__":
    unittest.main()
