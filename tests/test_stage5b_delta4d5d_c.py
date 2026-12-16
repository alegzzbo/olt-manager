import asyncio
import importlib.machinery
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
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
from olt_rpc_operations import OperationLedger, OperationConflict
from olt_rpc_actions import _validate_action, execute_action
from olt_connection_service import build_handlers
from olt_rpc_server import ALLOWED_METHODS
from routes.api_v1 import api_v1


class Delta4D5DActionsValidationTests(unittest.TestCase):
    def test_onu_action_validation_derives_port_and_id(self):
        data, opid = _validate_action({
            "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
            "action": "reboot", "user": "operator",
            "operation_id": "onu-action-0001",
        }, "onu")
        self.assertEqual(opid, "onu-action-0001")
        self.assertEqual(data["olt_port"], "gpon-olt_1/2/3")
        self.assertEqual(data["onu_id"], 17)

    def test_port_action_validation_rejects_command_injection(self):
        with self.assertRaises(ValueError):
            _validate_action({
                "olt": "OLT-A", "olt_port": "gpon-olt_1/2/3\nwrite",
                "action": "reset", "user": "operator",
                "operation_id": "port-action-001",
            }, "port")

    def test_flap_is_not_accepted_as_single_rpc_action(self):
        with self.assertRaises(ValueError):
            _validate_action({
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "action": "flap", "user": "operator",
                "operation_id": "onu-action-0002",
            }, "onu")


class Delta4D5DActionsLedgerTests(unittest.TestCase):
    def test_action_is_idempotent_and_conflicting_reuse_is_rejected(self):
        async def run():
            ledger = OperationLedger()
            params = {
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "action": "reboot", "user": "operator",
                "operation_id": "onu-action-0003",
            }
            with patch("olt_rpc_actions._run_action_sync",
                       return_value={"http_status": 200, "result": "reboot accepted"}) as execute:
                first = await execute_action(params, ledger, target="onu")
                second = await execute_action(params, ledger, target="onu")
                self.assertEqual(first["state"], "completed")
                self.assertEqual(second["state"], "completed")
                self.assertTrue(second["deduplicated"])
                execute.assert_called_once()
            changed = {**params, "action": "delete"}
            with self.assertRaises(OperationConflict):
                await execute_action(changed, ledger, target="onu")
        asyncio.run(run())

    def test_action_handler_registration_is_allowlisted(self):
        handlers = build_handlers(SimpleNamespace())
        self.assertIn("onu.action", handlers)
        self.assertIn("port.action", handlers)
        self.assertTrue(set(handlers).issubset(ALLOWED_METHODS))


class Delta4D5DActionsApiTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(api_v1)
        self.client = app.test_client()
        self.headers = {"X-API-Key": "test"}
        self.enterContext(patch(
            "routes.api_v1._resolve_api_key",
            return_value={"role": "user", "name": "action-test"}))

    def test_onu_action_uses_rpc_and_never_opens_flask_olt_connection(self):
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_action",
                  return_value={"state": "completed", "result": "reboot accepted"}) as rpc,
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("Flask must not open OLT")),
        ):
            response = self.client.post(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:17/action",
                json={"action": "reboot"}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["result"], "reboot accepted")
        self.assertRegex(response.json["operation_id"], r"^[a-f0-9]{32}$")
        rpc.assert_called_once()
        self.assertEqual(rpc.call_args.args[0]["action"], "reboot")

    def test_port_action_uses_rpc_and_never_opens_flask_olt_connection(self):
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.port_action",
                  return_value={"state": "completed", "result": "port reset"}) as rpc,
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("Flask must not open OLT")),
        ):
            response = self.client.post(
                "/api/v1/port/OLT-A/action",
                json={"port": "gpon-olt_1/2/3", "action": "reset"},
                headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["result"], "port reset")
        rpc.assert_called_once()
        self.assertEqual(rpc.call_args.args[0]["olt_port"], "gpon-olt_1/2/3")

    def test_uncertain_action_returns_operation_id_without_retry(self):
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_action",
                  return_value={"state": "uncertain", "message": "verify OLT"}),
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("must not fall back")),
        ):
            response = self.client.post(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:17/action",
                json={"action": "reboot"}, headers=self.headers)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["state"], "uncertain")
        self.assertIn("operation_id", response.json)

    def test_flap_uses_compound_rpc(self):
        with patch.dict(os.environ, {
            "OLT_RPC_ROUTING": "1",
            "OLT_RPC_TOKEN": "t" * 32
        }), patch(
            "olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_flap",
            return_value={
                "state": "completed",
                "result": "lock/unlock OK"
            }
        ) as rpc:
            response = self.client.post(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:17/action",
                json={"action": "flap", "ports": "1,2"},
                headers=self.headers
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["result"], "lock/unlock OK")
        rpc.assert_called_once()

if __name__ == "__main__":
    unittest.main()
