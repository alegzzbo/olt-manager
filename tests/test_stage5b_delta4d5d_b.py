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


class Delta4D5DBRegistrationRpcTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(api_v1)
        self.client = app.test_client()
        self.headers = {"X-API-Key": "test"}
        self.enterContext(patch(
            "routes.api_v1._resolve_api_key",
            return_value={"role": "user", "name": "test-key"}))

    def test_registration_uses_existing_typed_rpc(self):
        body = {"result": "registered", "onu_iface": "gpon-onu_1/2/3:4",
                "onu_type": "CDATA", "olt_port": "gpon-olt_1/2/3",
                "lead": 4, "vlan": "100", "service_profile": "",
                "line_profile": "ZTEG-F620G"}
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("routes.reg._detect_line_profile", return_value="ZTEG-F620G"),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_register",
                  return_value={"state": "completed", "http_status": 200,
                                "body": body}) as rpc,
            patch("routes.reg._do_register",
                  side_effect=AssertionError("Flask must not execute registration")),
        ):
            response = self.client.post(
                "/api/v1/onu/OLT-A/register",
                json={"olt_port": "gpon-olt_1/2/3", "sn": "ZTEGC12345678",
                      "vlan": "100", "lead": 4},
                headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["data"]["onu_iface"], "gpon-onu_1/2/3:4")
        self.assertEqual(response.json["data"]["olt"], "OLT-A")
        self.assertRegex(response.json["data"]["operation_id"], r"^[a-f0-9]{32}$")
        params = rpc.call_args.args[0]
        self.assertEqual(params["olt"], "OLT-A")
        self.assertEqual(params["sn"], "ZTEGC12345678")
        self.assertEqual(params["user"], "apikey:test-key")
        self.assertEqual(params["operation_id"], response.json["data"]["operation_id"])

    def test_uncertain_registration_returns_operation_id_without_retry(self):
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("routes.reg._detect_line_profile", return_value="ZTEG-F620G"),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_register",
                  return_value={"state": "uncertain",
                                "message": "verify OLT before retry"}) as rpc,
            patch("routes.reg._do_register",
                  side_effect=AssertionError("must not fall back")),
        ):
            response = self.client.post(
                "/api/v1/onu/OLT-A/register",
                json={"olt_port": "gpon-olt_1/2/3", "sn": "ZTEGC12345678",
                      "vlan": "100"},
                headers=self.headers)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["state"], "uncertain")
        self.assertIn("operation_id", response.json)
        rpc.assert_called_once()

    def test_operation_status_endpoint_uses_existing_rpc(self):
        expected = {"operation_id": "operation-1234", "state": "running"}
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_operation_status",
                  return_value=expected) as rpc,
        ):
            response = self.client.get(
                "/api/v1/onu/operation/operation-1234", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["data"], expected)
        rpc.assert_called_once_with("operation-1234")

    def test_replace_routes_through_typed_rpc(self):
        body = {"result": "registered", "onu_iface": "gpon-onu_1/2/3:4",
                "onu_type": "CDATA", "olt_port": "gpon-olt_1/2/3",
                "lead": 4, "vlan": "100", "service_profile": "",
                "line_profile": "ZTEG-F620G"}
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("routes.reg._detect_line_profile", return_value="ZTEG-F620G"),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_register",
                  return_value={"state": "completed", "http_status": 200,
                                "body": body}) as rpc,
            patch("routes.reg._do_register",
                  side_effect=AssertionError("must not bypass RPC")),
        ):
            response = self.client.post(
                "/api/v1/onu/OLT-A/register",
                json={"olt_port": "gpon-olt_1/2/3", "sn": "ZTEGC12345678",
                      "vlan": "100", "lead": 4, "replace": True},
                headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(rpc.call_args.args[0]["replace"])


if __name__ == "__main__":
    unittest.main()
