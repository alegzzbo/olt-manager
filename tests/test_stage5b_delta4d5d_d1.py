import asyncio
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from flask import Flask
from olt_rpc_port_reads import _validate, port_state, port_signals
from olt_rpc_reg import unconfigured
from olt_connection_service import build_handlers
from olt_rpc_server import ALLOWED_METHODS
from routes.diag import diag_bp
from routes.reg import reg_bp


class Delta4D5DD1ValidationTests(unittest.TestCase):
    def test_port_read_validation(self):
        self.assertEqual(_validate({"olt": "OLT-A", "olt_port": "gpon-olt_1/2/3"}),
                         ("OLT-A", "gpon-olt_1/2/3"))
        for params in (
            {"olt": "OLT-A;write", "olt_port": "gpon-olt_1/2/3"},
            {"olt": "OLT-A", "olt_port": "gpon-olt_1/2/3;write"},
            {"olt": "OLT-A", "olt_port": "gpon-olt_1/2"},
            [],
        ):
            with self.subTest(params=params), self.assertRaises(ValueError):
                _validate(params)

    def test_port_read_handlers_dispatch_to_sync_worker(self):
        async def run():
            with patch("olt_rpc_port_reads._port_state_sync",
                       return_value={"states": [{"idx": "1/2/3:1"}], "source": "snmp"}) as state, \
                 patch("olt_rpc_port_reads._port_signals_sync",
                       return_value={"entries": [{"onu_iface": "gpon-onu_1/2/3:1"}],
                                     "source": "snmp"}) as signals:
                a = await port_state({"olt": "OLT-A", "olt_port": "gpon-olt_1/2/3"})
                b = await port_signals({"olt": "OLT-A", "olt_port": "gpon-olt_1/2/3"})
            self.assertEqual(a["source"], "snmp")
            self.assertEqual(b["source"], "snmp")
            state.assert_called_once_with("OLT-A", "gpon-olt_1/2/3")
            signals.assert_called_once_with("OLT-A", "gpon-olt_1/2/3")
        asyncio.run(run())


class Delta4D5DD1UnconfiguredTests(unittest.TestCase):
    def test_unconfigured_validates_olt(self):
        async def run():
            with self.assertRaises(ValueError):
                await unconfigured({"olt": "bad;name"})
        asyncio.run(run())

    def test_unconfigured_uses_snmp_and_maps_models(self):
        async def run():
            fake_snmp = types.ModuleType("snmp")
            fake_snmp.snmp_uncfg_onus_sync = lambda *a, **k: [
                {"sn": "ZTEG12345678", "pon_port": "1/2/3",
                 "model": "F670L", "version": "V1"}
            ]
            with patch.dict(sys.modules, {"snmp": fake_snmp}), \
                 patch("olt_driver.get_olt_config", return_value={
                     "vendor": "zte", "community": "public", "host": "192.0.2.1"}), \
                 patch("db.load_settings", return_value={"onu_model_map": []}), \
                 patch("parsers.resolve_onu_type", return_value="F670L"):
                result = await unconfigured({"olt": "OLT-A"})
            self.assertEqual(result["source"], "snmp")
            self.assertEqual(result["onus"][0]["sn"], "ZTEG12345678")
            self.assertEqual(result["onus"][0]["port"], "gpon-olt_1/2/3")
            self.assertEqual(result["onus"][0]["suggested_type"], "F670L")
        asyncio.run(run())

    def test_c620_empty_snmp_result_is_authoritative(self):
        async def run():
            fake_snmp = types.ModuleType("snmp")
            fake_snmp.snmp_uncfg_onus_sync = lambda *a, **k: []
            with patch.dict(sys.modules, {"snmp": fake_snmp}), \
                 patch("olt_driver.get_olt_config", return_value={
                     "vendor": "zte_c620", "community": "public", "host": "192.0.2.1"}), \
                 patch("db.load_settings", return_value={"onu_model_map": []}), \
                 patch("olt_driver.olt_run",
                       side_effect=AssertionError("C620 empty SNMP must not fall back to Telnet")):
                result = await unconfigured({"olt": "OLT-A"})
            self.assertEqual(result, {"onus": [], "source": "snmp"})
        asyncio.run(run())


class Delta4D5DD1RegistrationTests(unittest.TestCase):
    def test_handlers_registered_and_allowlisted(self):
        handlers = build_handlers(object())
        for method in ("diagnostics.port_state", "diagnostics.port_signals",
                       "reg.unconfigured"):
            self.assertIn(method, handlers)
            self.assertIn(method, ALLOWED_METHODS)
        self.assertTrue(set(handlers).issubset(ALLOWED_METHODS))


class Delta4D5DD1RouteTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(diag_bp)
        app.register_blueprint(reg_bp)
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess["user"] = "operator"

    def test_port_state_uses_rpc_when_enabled(self):
        with patch.dict("os.environ", {
            "OLT_RPC_STATE_DIAGNOSTICS": "1",
            "OLT_RPC_TOKEN": "t" * 32,
        }), \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.port_state",
                   return_value={"states": [{"idx": "1/2/3:1"}]}) as rpc, \
             patch("routes.diag.get_olt_config",
                   side_effect=AssertionError("Flask must not resolve OLT config")):
            response = self.client.post("/api/diag/port_state", json={
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["states"][0]["idx"], "1/2/3:1")
        rpc.assert_called_once_with("OLT-A", "gpon-olt_1/2/3")

    def test_port_signals_uses_rpc_when_enabled(self):
        with patch.dict("os.environ", {
            "OLT_RPC_STATE_DIAGNOSTICS": "1",
            "OLT_RPC_TOKEN": "t" * 32,
        }), \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.port_signals",
                   return_value={"entries": [{"onu_iface": "gpon-onu_1/2/3:1"}],
                                 "source": "snmp"}) as rpc, \
             patch("routes.diag.get_olt_config",
                   side_effect=AssertionError("Flask must not resolve OLT config")):
            response = self.client.post("/api/diag/port_signals", json={
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:1"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["source"], "snmp")
        rpc.assert_called_once_with("OLT-A", "gpon-olt_1/2/3")

    def test_reg_unconfigured_uses_rpc_when_enabled(self):
        with patch.dict("os.environ", {
            "OLT_RPC_REG_READS": "1",
            "OLT_RPC_TOKEN": "t" * 32,
        }), \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.reg_unconfigured",
                   return_value={"onus": [{"sn": "ZTEG12345678"}],
                                 "source": "snmp"}) as rpc, \
             patch("routes.reg._uncfg_list",
                   side_effect=AssertionError("Flask must not perform OLT discovery")):
            response = self.client.post("/api/reg/unconfigured", json={"olt": "OLT-A"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["source"], "snmp")
        rpc.assert_called_once_with("OLT-A")


if __name__ == "__main__":
    unittest.main()
