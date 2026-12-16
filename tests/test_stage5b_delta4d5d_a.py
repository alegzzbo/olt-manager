import importlib.machinery
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
if "config" not in sys.modules:
    try:
        import config  # noqa: F401
    except ModuleNotFoundError:
        path = root / "config.py.example"
        loader = importlib.machinery.SourceFileLoader("config", str(path))
        spec = importlib.util.spec_from_loader("config", loader)
        module = importlib.util.module_from_spec(spec)
        loader.exec_module(module)
        sys.modules["config"] = module

from flask import Flask
from routes.api_v1 import api_v1


class Delta4D5DApiV1RpcTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(api_v1)
        self.client = app.test_client()
        self.headers = {"X-API-Key": "test"}
        self.enterContext(patch(
            "routes.api_v1._resolve_api_key", return_value={"role": "user"}))

    def test_onu_search_uses_typed_rpc_and_preserves_response(self):
        expected = {"found": ["gpon-onu_1/2/3:4"], "raw": "private cli"}
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.search_by_sn",
                  return_value=expected) as rpc,
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("Flask must not open OLT")),
        ):
            response = self.client.get(
                "/api/v1/onu/OLT-A/search?sn=ZTEGC12345678", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["data"], {
            "sn": "ZTEGC12345678", "found": ["gpon-onu_1/2/3:4"]})
        rpc.assert_called_once_with("OLT-A", "ZTEGC12345678")

    def test_onu_eth_uses_typed_rpc_and_returns_only_interfaces(self):
        expected = {"eth_ifaces": [{"port": "eth_0/1", "status": "up"}],
                    "raw": "private cli"}
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.eth",
                  return_value=expected) as rpc,
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("Flask must not open OLT")),
        ):
            response = self.client.get(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:4/eth", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["data"], expected["eth_ifaces"])
        rpc.assert_called_once_with("OLT-A", "gpon-onu_1/2/3:4")

    def test_profiles_uses_typed_rpc_and_preserves_source(self):
        expected = {"profiles": ["PPPOE", "IPTV"], "source": "oxidized"}
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.reg_profiles",
                  return_value=expected) as rpc,
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("Flask must not open OLT")),
        ):
            response = self.client.get(
                "/api/v1/olt/OLT-A/profiles", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["data"], expected["profiles"])
        self.assertEqual(response.json["source"], "oxidized")
        rpc.assert_called_once_with("OLT-A")

    def test_olt_state_uses_typed_rpc_and_preserves_filter_summary(self):
        expected = {"states": [
            {"idx": "1/2/3:4", "phase": "working", "sn": "ZTEGC12345678"},
            {"idx": "1/2/3:5", "phase": "LOS", "sn": "ZTEGC12345679"},
        ]}
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.state_all",
                  return_value=expected) as rpc,
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("Flask must not open OLT")),
        ):
            response = self.client.get(
                "/api/v1/olt/OLT-A/state?phase=working", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["data"]["count"], 1)
        self.assertEqual(response.json["data"]["states"][0]["onu_addr"],
                         "gpon-onu_1/2/3:4")
        self.assertEqual(response.json["data"]["summary"], {"working": 1})
        rpc.assert_called_once_with("OLT-A")

    def test_rpc_failure_does_not_fall_back_to_direct_olt_access(self):
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.eth",
                  side_effect=OSError("service down")),
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("must not fall back")),
        ):
            response = self.client.get(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:4/eth", headers=self.headers)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(response.json["error"], "Internal server error")


if __name__ == "__main__":
    unittest.main()
