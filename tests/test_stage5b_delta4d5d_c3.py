import asyncio
import importlib.machinery
import importlib.util
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch, call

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
from routes.diag import diag_bp
from olt_rpc_operations import OperationLedger, delete_onu


class Delta4D5DC3DiagRoutesTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(diag_bp)
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess["user"] = "operator"
        self.cfg = {"host": "192.0.2.10", "prompt": "#", "vendor": "zte",
                    "cmds": {"conf_t": "conf t", "write": "write"}}
        self.enterContext(patch("connection_manager.host_is_down", return_value=None))
        self.enterContext(patch("routes.diag.get_olt_config", return_value=self.cfg))

    def test_legacy_port_action_uses_onu_action_rpc(self):
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_action",
                  return_value={"state": "completed", "result": "reboot accepted"}) as rpc,
            patch("routes.diag.olt_run_write",
                  side_effect=AssertionError("Flask must not write to OLT")),
        ):
            response = self.client.post("/api/diag/port_action", json={
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "action": "reboot",
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["result"], "reboot accepted")
        params = rpc.call_args.args[0]
        self.assertEqual(params["action"], "reboot")
        self.assertEqual(params["onu_addr"], "gpon-onu_1/2/3:17")
        self.assertEqual(params["user"], "operator")
        self.assertRegex(params["operation_id"], r"^[a-f0-9]{32}$")

    def test_legacy_port_action_rejects_unknown_action_before_rpc(self):
        with patch.dict(os.environ, {
                "OLT_RPC_ROUTING": "1",
                "OLT_RPC_TOKEN": "t" * 32,
            }), \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_action") as rpc:
            response = self.client.post("/api/diag/port_action", json={
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "action": "raw_cli",
            })
        self.assertEqual(response.status_code, 400)
        rpc.assert_not_called()

    def test_legacy_port_action_preserves_uncertain_outcome(self):
        with patch.dict(os.environ, {
            "OLT_RPC_ROUTING": "1",
            "OLT_RPC_TOKEN": "t" * 32
        }), \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_action",
                   return_value={"state": "uncertain", "message": "verify OLT"}):
            response = self.client.post("/api/diag/port_action", json={
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "action": "delete",
            })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["state"], "uncertain")
        self.assertIn("operation_id", response.json)

    def test_port_delete_selected_onus_uses_delete_rpc(self):
        with (
            patch.dict(os.environ, {
                "OLT_RPC_ROUTING": "1",
                "OLT_RPC_TOKEN": "t" * 32,
            }),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_delete",
                  return_value={"state": "completed", "deleted": [1, 5],
                                "output": "deleted"}) as rpc,
            patch("routes.diag.olt_run_write",
                  side_effect=AssertionError("Flask must not write to OLT")),
        ):
            response = self.client.post("/api/diag/port_delete_onu", json={
                "olt": "OLT-A", "olt_port": "gpon-olt_1/2/3",
                "onu_nums": [1, 5],
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["result"], [1, 5])
        params = rpc.call_args.args[0]
        self.assertEqual(params["onu_nums"], ["1", "5"])
        self.assertFalse(params["clear_all"])
        self.assertRegex(params["operation_id"], r"^[a-f0-9]{32}$")

    def test_port_delete_clear_all_uses_typed_rpc(self):
        with (
            patch.dict(os.environ, {
                "OLT_RPC_ROUTING": "1",
                "OLT_RPC_TOKEN": "t" * 32,
            }),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_delete",
                  return_value={"state": "completed", "deleted": "all",
                                "output": "cleared"}) as rpc,
            patch("routes.diag.olt_run_write",
                  side_effect=AssertionError("Flask must not write to OLT")),
        ):
            response = self.client.post("/api/diag/port_delete_onu", json={
                "olt": "OLT-A", "olt_port": "gpon-olt_1/2/3",
                "onu_nums": [], "clear_all": True,
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["result"], "all")
        params = rpc.call_args.args[0]
        self.assertTrue(params["clear_all"])
        self.assertEqual(params["onu_nums"], [])

    def test_port_delete_uncertain_result_is_not_retried(self):
        with patch.dict(os.environ, {
                "OLT_RPC_ROUTING": "1",
                "OLT_RPC_TOKEN": "t" * 32,
            }), \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_delete",
                   return_value={"state": "uncertain", "message": "verify OLT"}):
            response = self.client.post("/api/diag/port_delete_onu", json={
                "olt": "OLT-A", "olt_port": "gpon-olt_1/2/3",
                "onu_nums": [2],
            })
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json["state"], "uncertain")


class Delta4D5DC3DeleteServiceTests(unittest.TestCase):
    def test_clear_all_builds_clear_command_inside_service(self):
        async def run():
            ledger = OperationLedger()
            cfg = {"prompt": "#"}
            outputs = ["clear accepted"]
            with (
                patch("olt_driver.get_olt_config", return_value=cfg),
                patch("olt_driver.cmd", return_value="conf t"),
                patch("olt_driver.olt_run_write", return_value=outputs) as write,
                patch("logger.audit"),
            ):
                result = await delete_onu({
                    "olt": "OLT-A", "olt_port": "gpon-olt_1/2/3",
                    "onu_nums": [], "clear_all": True, "user": "operator",
                    "operation_id": "clear-all-0001",
                }, ledger)
            self.assertEqual(result["state"], "completed")
            commands = write.call_args.args[1]
            self.assertIn(("clear", "#"), commands)
            self.assertFalse(any(str(cmd[0]).startswith("no onu ") for cmd in commands))
        asyncio.run(run())

    def test_clear_all_and_explicit_ids_cannot_be_mixed(self):
        async def run():
            with self.assertRaises(ValueError):
                await delete_onu({
                    "olt": "OLT-A", "olt_port": "gpon-olt_1/2/3",
                    "onu_nums": [1], "clear_all": True, "user": "operator",
                    "operation_id": "clear-all-0002",
                }, OperationLedger())
        asyncio.run(run())

    def test_delete_ledger_deduplicates_same_operation(self):
        async def run():
            ledger = OperationLedger()
            params = {
                "olt": "OLT-A", "olt_port": "gpon-olt_1/2/3",
                "onu_nums": [1], "clear_all": False, "user": "operator",
                "operation_id": "delete-onu-0001",
            }
            with (
                patch("olt_driver.get_olt_config", return_value={"prompt": "#"}),
                patch("olt_driver.cmd", return_value="conf t"),
                patch("olt_driver.olt_run_write", return_value=["deleted"]) as write,
                patch("logger.audit"),
            ):
                first = await delete_onu(params, ledger)
                second = await delete_onu(params, ledger)
            self.assertEqual(first["state"], "completed")
            self.assertTrue(second["deduplicated"])
            write.assert_called_once()
        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
