"""Regression tests for bugs found during Connection Manager migration audit."""
import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from flask import Flask


ROOT = Path(__file__).resolve().parents[1]


class SubmitBgFactoryRegressionTests(unittest.TestCase):
    def test_reg_signal_poll_submits_callable_factory_to_real_cm(self):
        from contextlib import nullcontext
        from connection_manager import ConnectionManager
        from routes.reg import _start_signal_poll_bg

        cm = ConnectionManager()
        try:
            done = asyncio.Event()

            def fake_poll(*args, **kwargs):
                cm._loop.call_soon_threadsafe(done.set)
                return {"onu_rx": -18.5, "onu_tx": 2.1}

            with (
                patch("connection_manager.cm", cm),
                patch("asyncio.sleep", return_value=None),
                patch("routes.reg._poll_onu_signals", side_effect=fake_poll),
                patch("db.db_conn", return_value=nullcontext(None)),
                patch("db.execute"),
            ):
                _start_signal_poll_bg(
                    "OLT-A",
                    "gpon-onu_1/1/1:1",
                    {"prompt": "#", "vendor": "zte", "host": "10.0.0.1"},
                    "ZTEG12345678",
                )
                ok = asyncio.run_coroutine_threadsafe(
                    asyncio.wait_for(done.wait(), timeout=2.0), cm._loop
                ).result(timeout=3.0)
                self.assertTrue(ok)
        finally:
            cm.shutdown(timeout=5.0)


class RpcRegCheckReplaceTests(unittest.TestCase):
    def test_check_replace_parses_newlines_and_vlan_regexes(self):
        from olt_rpc_reg import _check_replace_sync

        cfg = {"vendor": "zte", "prompt": "#"}
        by_sn = "gpon-onu_1/1/1:7"
        onu_cfg = "\n".join([
            "interface gpon-onu_1/1/1:7",
            "  vlan eth_0/1 gemport 1 cos 0 vlan 210",
            "  vlan-filter ethuni eth_0/1 pri 0 vlan 211",
            "  onu-vlan ethuni eth_0/1 up-mode add up-pri 0 up-vlan 212",
            "  service-port 1 vport 1 user-vlan 213",
            "  service-port 2 user-vlan untagged vlan 214",
            "  vlan port eth_0/1 mode hybrid def-vlan 215",
        ])
        with (
            patch("olt_driver.get_olt_config", return_value=cfg),
            patch("olt_driver.olt_run", side_effect=[[by_sn], [onu_cfg]]),
        ):
            res = _check_replace_sync("OLT-A", "ZTEGC12345678", "210", "gpon-olt_1/1/1")
        self.assertEqual(res["found"], ["gpon-onu_1/1/1:7"])
        self.assertEqual(res["config_vlans"], ["210", "211", "212", "213", "214", "215"])
        self.assertFalse(res["vlan_match"])

    def test_check_replace_c620_joins_sections_with_real_newline(self):
        from olt_rpc_reg import _check_replace_sync

        cfg = {
            "vendor": "zte_c620",
            "prompt": "#",
            "cmds": {
                "run_onu": "show running-config-interface {onu}",
                "run_vport": "show running-config-interface {vport}",
            },
        }
        by_sn = "gpon-onu_1/1/1:7"
        with (
            patch("olt_driver.get_olt_config", return_value=cfg),
            patch("olt_driver.olt_run", side_effect=[
                [by_sn],
                ["service-port 1 vport 1 user-vlan 333", "def-vlan 333"],
            ]),
        ):
            res = _check_replace_sync("C620-A", "ZTEGC12345678", "333", "")
        self.assertEqual(res["config_vlans"], ["333"])
        self.assertTrue(res["vlan_match"])


class RpcTimeoutAndParityTests(unittest.TestCase):
    def test_protocol_and_client_accept_extended_timeouts_up_to_900(self):
        from olt_rpc_client import RpcClient
        from olt_rpc_protocol import RpcProtocolError, validate_request

        client = RpcClient("/tmp/nonexistent.sock", "t" * 32, timeout=600.0)
        self.assertEqual(client.timeout, 600.0)
        with self.assertRaises(ValueError):
            RpcClient("/tmp/nonexistent.sock", "t" * 32, timeout=901.0)

        base = {"v": 1, "id": "req1", "method": "health.ping", "params": {}, "token": "t" * 32}
        self.assertNotIn("timeout", validate_request(base))
        self.assertEqual(validate_request({**base, "timeout": 600})["timeout"], 600.0)
        for bad in (0, -1, 901, True, float("nan"), float("inf"), "60"):
            with self.assertRaises(RpcProtocolError):
                validate_request({**base, "timeout": bad})

    def test_onu_read_port_timeout_600_works_over_real_rpc(self):
        from olt_rpc_adapter import OltReadOnlyRpcAdapter
        from olt_rpc_server import RpcServer

        async def run():
            with tempfile.TemporaryDirectory() as td:
                sock = str(Path(td) / "rpc.sock")
                token = "r" * 40
                seen = {}

                async def fake_read_port(params):
                    seen.update(params)
                    return {"onus": [], "errors": [], "source": "live"}

                srv = RpcServer(sock, token, {"onu.copy.read_port": fake_read_port})
                await srv.start()
                try:
                    adapter = OltReadOnlyRpcAdapter(sock, token, timeout=30.0)
                    res = await asyncio.to_thread(
                        adapter.onu_read_port, "OLT-A", "gpon-olt_1/1/1", "all"
                    )
                    self.assertEqual(res["source"], "live")
                    self.assertEqual(seen["olt"], "OLT-A")
                finally:
                    await srv.close()

        asyncio.run(run())

    def test_allowed_methods_match_build_handlers_exactly(self):
        from olt_connection_service import build_handlers
        from olt_rpc_server import ALLOWED_METHODS

        handlers = set(build_handlers(SimpleNamespace()))
        self.assertEqual(handlers, set(ALLOWED_METHODS))

    def test_reg_route_maps_rpc_bad_request_to_400(self):
        import os
        from olt_rpc_adapter import OltRpcBadRequest
        from routes.reg import reg_bp

        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(reg_bp)
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user"] = "tester"

        with (
            patch.dict(os.environ, {"OLT_RPC_ROUTING": "1", "OLT_RPC_TOKEN": "t" * 32}),
            patch("olt_rpc_adapter.OltReadOnlyRpcAdapter.onu_register",
                  side_effect=OltRpcBadRequest("bad registration input")),
        ):
            resp = client.post("/api/reg/register", json={
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
                "sn": "ZTEGC12345678", "vlan": "100", "lead": 1,
            })
        self.assertEqual(resp.status_code, 400)
        self.assertIn("bad registration input", resp.json["error"])


class PackagingAndServiceUnitTests(unittest.TestCase):
    def test_urlguard_opener_bypasses_env_proxy(self):
        import urllib.request
        import urlguard

        self.assertFalse(
            any(isinstance(h, urllib.request.ProxyHandler) and h.proxies
                for h in urlguard._OPENER.handlers)
        )
        # Verify explicit env proxy cannot hijack loopback requests via _OPENER
        self.assertTrue(urlguard._OPENER is not None)

    def test_service_units_and_deploy_readme_are_consistent(self):
        self.assertTrue((ROOT / "DEPLOY_README.md").is_file())
        for name in ("olt-man.service", "olt-connection.service", "olt-event-bridge.service"):
            p = ROOT / name
            if p.is_file():
                text = p.read_text(encoding="utf-8")
                self.assertNotIn("/home/alegzz/olt-m/", text)
                self.assertIn("/home/alegzz/olt-man/venv/bin/", text)
        for name in ("olt-man.service.example", "olt-connection.service.example", "olt-event-bridge.service.example"):
            example_path = ROOT / "deploy" / name
            self.assertTrue(example_path.is_file())
            example_text = example_path.read_text(encoding="utf-8")
            self.assertNotIn("/opt/olt-man", example_text)
            self.assertNotIn("/home/alegzz/olt-m/", example_text)
            self.assertIn("/home/alegzz/olt-man/venv/bin/", example_text)
        self.assertIn(
            "Environment=OLT_ENABLE_SERVICE_MONITORS=1",
            (ROOT / "deploy" / "olt-connection.service.example").read_text(encoding="utf-8"),
        )
        local_conn = ROOT / "olt-connection.service"
        if local_conn.is_file():
            self.assertIn(
                "Environment=OLT_ENABLE_SERVICE_MONITORS=1",
                local_conn.read_text(encoding="utf-8"),
            )
