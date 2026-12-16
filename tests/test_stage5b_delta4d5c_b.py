import tests  # noqa: F401
import os
import re
import unittest
from unittest.mock import patch
from flask import Flask

from routes.copy_onu import copy_bp


def _client():
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY="test")
    app.register_blueprint(copy_bp)
    client = app.test_client()
    with client.session_transaction() as session:
        session["user"] = "operator1"
    return client


class Delta4D5CWriteRouteTests(unittest.TestCase):
    def setUp(self):
        self.client = _client()
        self.payload = {
            "olt": "OLT-A",
            "target_port": "gpon-olt_1/1/1",
            "onus": [{
                "sn": "ZTEGC1234567",
                "type": "F660",
                "profile": "line simple",
                "interface_lines": ["description customer"],
                "pon_mng_lines": ["service INET gemport 1 vlan 100"],
            }],
            "operator": "migration",
            "notes": "ticket-123",
            "vlan_rules": [{"from_vlan": "100", "to_vlan": "200"}],
            "operation_id": "copy-op-12345678",
        }

    def test_feature_flag_submits_typed_job_and_never_touches_olt_in_flask(self):
        expected = {"task_id": "copy-op-12345678", "operation_id": "copy-op-12345678",
                    "state": "queued", "deduplicated": False}
        with patch.dict(os.environ, {"OLT_RPC_COPY_WRITE": "1", "OLT_RPC_TOKEN": "x" * 32}), \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_migrate_start",
                   return_value=expected) as rpc, \
             patch("routes.copy_onu.get_olt_config",
                   side_effect=AssertionError("Flask must not resolve OLT credentials")), \
             patch("routes.copy_onu.olt_run_write",
                   side_effect=AssertionError("Flask must not write to OLT")):
            response = self.client.post("/api/copy/write", json=self.payload)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["task_id"], "copy-op-12345678")
        self.assertEqual(response.json["count"], 1)
        params = rpc.call_args.args[0]
        self.assertEqual(params["olt"], "OLT-A")
        self.assertEqual(params["target_port"], "gpon-olt_1/1/1")
        self.assertEqual(params["user"], "operator1")
        self.assertEqual(params["operation_id"], "copy-op-12345678")
        self.assertEqual(params["onus"][0]["sn"], "ZTEGC1234567")
        self.assertNotIn("commands", params)

    def test_cli_injection_is_rejected_before_rpc(self):
        bad = {**self.payload, "onus": [{
            **self.payload["onus"][0],
            "interface_lines": ["description safe", "reload"],
        }]}
        with patch.dict(os.environ, {"OLT_RPC_COPY_WRITE": "1", "OLT_RPC_TOKEN": "x" * 32}), \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_migrate_start") as rpc:
            response = self.client.post("/api/copy/write", json=bad)
        self.assertEqual(response.status_code, 400)
        rpc.assert_not_called()

    def test_rpc_unavailable_returns_503_without_legacy_fallback(self):
        with patch.dict(os.environ, {"OLT_RPC_COPY_WRITE": "1", "OLT_RPC_TOKEN": "x" * 32}), \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_migrate_start",
                   side_effect=OSError("socket unavailable")), \
             patch("routes.copy_onu.get_olt_config",
                   side_effect=AssertionError("must not fall back to Flask")):
            response = self.client.post("/api/copy/write", json=self.payload)
        self.assertEqual(response.status_code, 503)

    def test_operation_id_is_generated_when_client_does_not_supply_one(self):
        payload = {k: v for k, v in self.payload.items() if k != "operation_id"}
        with patch.dict(os.environ, {"OLT_RPC_COPY_WRITE": "1", "OLT_RPC_TOKEN": "x" * 32}), \
             patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_migrate_start",
                   return_value={"task_id": "generated-task", "state": "queued"}) as rpc:
            response = self.client.post("/api/copy/write", json=payload)
        self.assertEqual(response.status_code, 200)
        operation_id = rpc.call_args.args[0]["operation_id"]
        self.assertRegex(operation_id, re.compile(r"^[0-9a-f]{32}$"))


if __name__ == "__main__":
    unittest.main()
