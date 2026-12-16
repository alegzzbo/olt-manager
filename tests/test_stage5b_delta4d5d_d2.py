import asyncio
import importlib.machinery
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if "config" not in sys.modules:
    try:
        import config  # noqa: F401
    except ModuleNotFoundError:
        path = ROOT / "config.py.example"
        loader = importlib.machinery.SourceFileLoader("config", str(path))
        spec = importlib.util.spec_from_loader("config", loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        sys.modules["config"] = module

from flask import Flask
from olt_rpc_port_reads import _olt_ports_sync, olt_ports
from olt_connection_service import build_handlers
from olt_rpc_server import ALLOWED_METHODS
from routes.api_v1 import api_v1


class Delta4D5DD2ServiceTests(unittest.TestCase):
    def test_olt_ports_requires_valid_name(self):
        async def run():
            for value in ("", "OLT-A;write", None):
                with self.subTest(value=value), self.assertRaises(ValueError):
                    await olt_ports({"olt": value})
        asyncio.run(run())

    def test_olt_ports_runs_snmp_inside_service(self):
        with patch("olt_driver.get_olt_config", return_value={
            "host": "192.0.2.1", "community": "public"
        }), patch("snmp.get_gpon_ports_sync",
                  return_value=["gpon-olt_1/1/1", "gpon-olt_1/1/2"]) as snmp:
            result = _olt_ports_sync("OLT-A")
        self.assertEqual(result["source"], "snmp")
        self.assertEqual(len(result["ports"]), 2)
        snmp.assert_called_once_with("192.0.2.1", "public")

    def test_olt_ports_rejects_missing_community(self):
        with patch("olt_driver.get_olt_config", return_value={
            "host": "192.0.2.1", "community": ""
        }), patch("snmp.get_gpon_ports_sync",
                  side_effect=AssertionError("SNMP must not run without community")):
            with self.assertRaisesRegex(ValueError, "community"):
                _olt_ports_sync("OLT-A")

    def test_handler_is_registered_and_allowlisted(self):
        handlers = build_handlers(object())
        self.assertIn("diagnostics.olt_ports", handlers)
        self.assertIn("diagnostics.olt_ports", ALLOWED_METHODS)


class Delta4D5DD2ApiRoutesTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(api_v1)
        self.client = app.test_client()
        self.headers = {"X-API-Key": "test"}
        self.enterContext(patch(
            "routes.api_v1._resolve_api_key",
            return_value={"role": "user", "name": "test-key"}))

    def test_port_signals_routes_through_typed_rpc(self):
        entries = [{"onu_iface": "gpon-onu_1/2/3:1", "onu_rx": "-20"}]
        with patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}), \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.port_signals",
                   return_value={"entries": entries, "source": "snmp"}) as rpc, \
             patch("olt_driver.get_olt_config",
                   side_effect=AssertionError("Flask must not resolve OLT config") ):
            response = self.client.get(
                "/api/v1/port/OLT-A/signals?port=gpon-olt_1/2/3",
                headers=self.headers)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.json["data"]["entries"], entries)
        rpc.assert_called_once_with("OLT-A", "gpon-olt_1/2/3")

    def test_port_state_uses_port_specific_rpc_not_olt_wide_state(self):
        states = [{"idx": "1/2/3:1", "phase": "working"},
                  {"idx": "1/2/3:2", "phase": "LOS"}]
        with patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}), \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.port_state",
                   return_value={"states": states, "source": "snmp"}) as port_rpc, \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.state_all",
                   side_effect=AssertionError("must request only selected port")):
            response = self.client.get(
                "/api/v1/port/OLT-A/state?port=gpon-olt_1/2/3&phase=working",
                headers=self.headers)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.json["data"]["port"], "gpon-olt_1/2/3")
        self.assertEqual(response.json["data"]["count"], 1)
        self.assertEqual(len(response.json["data"]["states"]), 1)
        port_rpc.assert_called_once_with("OLT-A", "gpon-olt_1/2/3")

    def test_olt_ports_routes_through_typed_rpc(self):
        ports = ["gpon-olt_1/1/1", "gpon-olt_1/1/2"]
        with patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}), \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.olt_ports",
                   return_value={"ports": ports, "source": "snmp"}) as rpc, \
             patch("olt_driver.get_olt_config",
                   side_effect=AssertionError("Flask must not resolve OLT config") ):
            response = self.client.get("/api/v1/olt/OLT-A/ports", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.json["data"]["ports"], ports)
        rpc.assert_called_once_with("OLT-A")

    def test_port_signals_keeps_direct_path_when_routing_disabled(self):
        entries = [{"onu_iface": "gpon-onu_1/2/3:1"}]
        with patch.dict(os.environ, {"OLT_RPC_ROUTING": "0"}), \
             patch("olt_driver.get_olt_config", return_value={
                 "host": "192.0.2.1", "community": "public"
             }), patch("snmp.snmp_port_signals_sync", return_value=entries):
            response = self.client.get(
                "/api/v1/port/OLT-A/signals?port=gpon-olt_1/2/3",
                headers=self.headers)
        self.assertEqual(response.status_code, 200, response.get_data(as_text=True))
        self.assertEqual(response.json["data"]["entries"], entries)


if __name__ == "__main__":
    unittest.main()
