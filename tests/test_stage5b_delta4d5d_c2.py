import asyncio
import sys
import unittest
import os
from pathlib import Path
from unittest.mock import patch, call

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))

from olt_rpc_actions import _validate_flap, _run_flap_sync, onu_flap
from olt_rpc_operations import OperationLedger
from olt_connection_service import build_handlers
from olt_rpc_server import ALLOWED_METHODS
from flask import Flask
from routes.api_v1 import api_v1


class Delta4D5DC2FlapValidationTests(unittest.TestCase):
    def params(self):
        return {
            "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
            "ports": ["1", "3"], "user": "operator",
            "operation_id": "onu-flap-0001",
        }

    def test_validates_port_allowlist_and_deduplicates(self):
        data, opid = _validate_flap(self.params())
        self.assertEqual(opid, "onu-flap-0001")
        self.assertEqual(data["ports"], ["1", "3"])
        for ports in (["1", "1"], ["1\nwrite"], ["5"], [], ["1", "2", "3", "4", "1"]):
            with self.subTest(ports=ports), self.assertRaises(ValueError):
                _validate_flap({**self.params(), "ports": ports})

    def test_requires_valid_onu_and_operation_id(self):
        with self.assertRaises(ValueError):
            _validate_flap({**self.params(), "onu_addr": "gpon-onu_1/2/3:1\nwrite"})
        with self.assertRaises(ValueError):
            _validate_flap({**self.params(), "operation_id": "bad"})


class Delta4D5DC2FlapRecoveryTests(unittest.TestCase):
    def _patch_runner(self, side_effect):
        return (
            patch("olt_driver.get_olt_config", return_value={
                "vendor": "zte", "prompt": "OLT#",
            }),
            patch("olt_driver.cmd", return_value="configure terminal"),
            patch("olt_driver.olt_run_write", side_effect=side_effect),
            patch("routes.diag._raise_if_error"),
            patch("time.sleep"),
        )

    def test_unlock_is_attempted_even_when_lock_command_raises(self):
        calls = []
        def write(*args, **kwargs):
            calls.append(args[1])
            if len(calls) == 1:
                raise TimeoutError("lock timed out")
            return ["unlock accepted"]
        p = self._patch_runner(write)
        with p[0], p[1], p[2] as writer, p[3], p[4] as sleep:
            result = _run_flap_sync({
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "ports": ["1", "2"], "user": "operator",
            })
        self.assertEqual(writer.call_count, 2)
        self.assertEqual(result["http_status"], 502)
        self.assertIn("unlock was attempted", result["message"])
        self.assertEqual(len(calls[0]), 6)
        self.assertIn("state lock", str(calls[0]))
        self.assertIn("state unlock", str(calls[1]))
        sleep.assert_called_once_with(1)

    def test_unlock_failure_is_reported_as_uncertain_server_failure(self):
        def write(*args, **kwargs):
            if write.calls == 0:
                write.calls += 1
                return ["lock accepted"]
            raise TimeoutError("unlock timed out")
        write.calls = 0
        p = self._patch_runner(write)
        with p[0], p[1], p[2], p[3], p[4]:
            result = _run_flap_sync({
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "ports": ["4"], "user": "operator",
            })
        self.assertEqual(result["http_status"], 500)
        self.assertIn("unlock failed", result["message"])


class Delta4D5DC2FlapApiTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(api_v1)
        self.client = app.test_client()
        self.headers = {"X-API-Key": "test"}
        self.enterContext(patch(
            "routes.api_v1._resolve_api_key",
            return_value={"role": "user", "name": "flap-test"}))

    def test_api_v1_flap_uses_rpc_and_never_opens_flask_olt_connection(self):
        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_flap",
                  return_value={"state": "completed", "result": "lock/unlock OK"}) as rpc,
            patch("olt_driver.get_olt_config",
                  side_effect=AssertionError("Flask must not open OLT")),
        ):
            response = self.client.post(
                "/api/v1/onu/OLT-A/gpon-onu_1/2/3:17/action",
                json={"action": "flap", "ports": ["1", "3"]},
                headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["result"], "lock/unlock OK")
        self.assertRegex(response.json["operation_id"], r"^[a-f0-9]{32}$")
        params = rpc.call_args.args[0]
        self.assertEqual(params["ports"], ["1", "3"])
        self.assertEqual(params["onu_addr"], "gpon-onu_1/2/3:17")


class Delta4D5DC2FlapLedgerTests(unittest.TestCase):
    def test_flap_uses_idempotent_operation_ledger(self):
        async def run():
            ledger = OperationLedger()
            params = {
                "olt": "OLT-A", "onu_addr": "gpon-onu_1/2/3:17",
                "ports": ["1", "2"], "user": "operator",
                "operation_id": "onu-flap-0002",
            }
            with patch("olt_rpc_actions._run_flap_sync",
                       return_value={"http_status": 200, "result": "lock/unlock OK"}) as runner:
                first = await onu_flap(params, ledger)
                second = await onu_flap(params, ledger)
                self.assertEqual(first["state"], "completed")
                self.assertTrue(second["deduplicated"])
                runner.assert_called_once()
        asyncio.run(run())

    def test_flap_rpc_handler_is_registered_and_allowlisted(self):
        handlers = build_handlers(object())
        self.assertIn("onu.flap", handlers)
        self.assertTrue(set(handlers).issubset(ALLOWED_METHODS))


if __name__ == "__main__":
    unittest.main()
