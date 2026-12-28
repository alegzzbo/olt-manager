"""Tests for moving BRAS connections, probes, warmup, and settings into olt-connection.service."""
from __future__ import annotations

import tests  # noqa: F401  (hermetic test environment)

import asyncio
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import connection_manager as cm_mod
import olt_connection_service as ocs
import olt_service.monitors as osm
from olt_rpc.server import RpcServer
from parsers import parse_bras_sessions


def _make_app():
    import app as appmod
    with patch("app._do_background_init"), patch("app.threading.Thread"):
        return appmod.create_app()


def _base_settings():
    return {
        "olts": [{"name": "OLT-1", "host": "192.0.2.10", "vendor": "zte"}],
        "bras": [{"name": "BRAS-1", "host": "192.0.2.20", "username": "u", "password": "p"}],
        "olt_credentials": {},
        "olt_pool_size": 1,
        "rogue_enabled": False,
        "rogue_check_interval": 300,
        "oxidized": {"auto_sync": False},
        "api_keys": [],
    }


class BrasSessionVlanTests(unittest.TestCase):
    def test_outer_vlan_is_scoped_to_its_session(self):
        sessions = parse_bras_sessions(
            "Interface:                Bundle-Ether1.2280.pppoe19661\r\n"
            "User name:                sub1\r\n"
            "Outer VLAN ID:            2280\r\n"
            "Inner VLAN ID:            77\r\n"
            "Interface: Bundle-Ether1.111.pppoe2\n"
            "Inner VLAN ID: 111\n"
            "Interface: Bundle-Ether1.112.pppoe3\n"
            "Outer VLAN ID: Unknown\n"
            "Interface: Bundle-Ether1.113.pppoe4\n"
            "Outer VLAN ID: 35\n")
        self.assertEqual([s.get("vlan") for s in sessions], ["2280", None, None, "35"])


class FlaskAppBrasOwnershipTests(unittest.TestCase):
    def test_create_app_skips_health_monitor_when_service_owns_connections(self):
        import app as appmod
        env = {
            "OLT_CONNECTION_OWNER": "service",
            "OLT_CONNECTION_PROCESS": "flask",
            "OLT_HEALTH": "1",
        }
        with patch.dict(os.environ, env, clear=False), \
             patch("app._do_background_init"), \
             patch("app.threading.Thread"), \
             patch("connection_manager.cm.start_health") as start_health:
            appmod.create_app()
        start_health.assert_not_called()

    def test_create_app_starts_health_monitor_with_bras_when_flask_owns_connections(self):
        import app as appmod
        cfg = _base_settings()
        env = {
            "OLT_CONNECTION_OWNER": "flask",
            "OLT_CONNECTION_PROCESS": "flask",
            "OLT_RPC_ROUTING": "0",
            "OLT_HEALTH": "1",
        }
        with patch.dict(os.environ, env, clear=False), \
             patch("app._do_background_init"), \
             patch("app.threading.Thread"), \
             patch("connection_manager.cm.start_health") as start_health:
            appmod.create_app()
        start_health.assert_called_once()
        targets_fn = start_health.call_args[0][0]
        with patch.dict(os.environ, env, clear=False), \
             patch("db.load_settings", return_value=cfg):
            targets = targets_fn()
        self.assertEqual(targets, [
            {"kind": "olt", "name": "OLT-1", "host": "192.0.2.10"},
            {"kind": "bras", "name": "BRAS-1", "host": "192.0.2.20"},
        ])

    def test_background_init_skips_init_bras_when_service_owns_connections(self):
        import app as appmod
        captured = {}

        def fake_thread(*, target, **_kw):
            captured["target"] = target
            m = Mock()
            return m

        fake_cm = Mock()
        cfg = _base_settings()
        with patch.dict(os.environ, {"OLT_CONNECTION_OWNER": "service"}, clear=False), \
             patch("app.threading.Thread", side_effect=fake_thread), \
             patch("db.init_db"), patch("db.migrate_db"), patch("db.ensure_default_users"), \
             patch("incidents.ensure_tables"), patch("incidents.start_background"):
            appmod._do_background_init(fake_cm, lambda: cfg)
            captured["target"]()
        fake_cm.init_bras.assert_not_called()
        fake_cm.warm_olt_pool.assert_not_called()

    def test_background_init_runs_init_bras_when_flask_owns_connections(self):
        import app as appmod
        captured = {}

        def fake_thread(*, target, **_kw):
            captured["target"] = target
            return Mock()

        fake_cm = Mock()
        cfg = _base_settings()
        env = {"OLT_CONNECTION_OWNER": "flask", "OLT_RPC_ROUTING": "0"}
        with patch.dict(os.environ, env, clear=False), \
             patch("app.threading.Thread", side_effect=fake_thread), \
             patch("db.init_db"), patch("db.migrate_db"), patch("db.ensure_default_users"), \
             patch("incidents.ensure_tables"), patch("incidents.start_background"):
            appmod._do_background_init(fake_cm, lambda: cfg)
            captured["target"]()
        fake_cm.init_bras.assert_called_once_with(cfg["bras"])


class BrasRoutesRpcAndSocketTests(unittest.TestCase):
    @unittest.skipUnless(hasattr(asyncio, "start_unix_server"), "AF_UNIX server requires POSIX")
    def test_bras_routes_roundtrip_via_real_rpc_socket_without_legacy_flag(self):
        cfg = _base_settings()
        service_cm = Mock()
        service_cm.bras_status.return_value = {"BRAS-1": True}
        service_cm.init_bras.return_value = {"BRAS-1": True}
        service_cm.bras_search.return_value = (
            [{"username": "sub1", "bras": "BRAS-1", "interface": "ppp0.1", "vlan": "2280"}],
            [],
        )
        service_cm.bras_clear_all.return_value = (1, 0)

        def fake_bras_cmd(name, command, timeout=60):
            if "show interfaces" in command:
                return "10 packets input, 1000 bytes\n5 packets output, 500 bytes\n"
            return "Cleared"

        service_cm.bras_cmd.side_effect = fake_bras_cmd

        token = "s" * 40
        with tempfile.TemporaryDirectory(prefix="tbras_") as tmp:
            sock_path = str(Path(tmp) / "rpc.sock")
            stop_box: dict = {}
            ready = threading.Event()

            def run_server():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                stop_ev = asyncio.Event()
                stop_box["loop"] = loop
                stop_box["stop"] = stop_ev
                with patch("db.load_settings", return_value=cfg):
                    handlers = ocs.build_handlers(service_cm)
                srv = RpcServer(sock_path, token, handlers)
                loop.run_until_complete(srv.start())
                ready.set()
                try:
                    loop.run_until_complete(stop_ev.wait())
                finally:
                    loop.run_until_complete(srv.close())
                    loop.close()

            th = threading.Thread(target=run_server, daemon=True)
            th.start()
            self.assertTrue(ready.wait(timeout=5.0))
            try:
                env = {
                    "OLT_CONNECTION_OWNER": "service",
                    "OLT_CONNECTION_PROCESS": "flask",
                    "OLT_RPC_SOCKET": sock_path,
                    "OLT_RPC_TOKEN": token,
                }
                # Ensure OLT_RPC_ROUTING is NOT required when OLT_CONNECTION_OWNER=service
                old_routing = os.environ.pop("OLT_RPC_ROUTING", None)
                try:
                    with patch.dict(os.environ, env, clear=False), \
                         patch("auth.load_users", return_value={"adm": {"role": "admin", "password": "", "prefs": {}}}), \
                         patch("db.load_settings", return_value=cfg), \
                         patch("routes.bras.load_settings", return_value=cfg), \
                         patch("routes.bras._manager", side_effect=AssertionError("Flask must not touch local CM")):
                        flask_app = _make_app()
                        client = flask_app.test_client()
                        with client.session_transaction() as sess:
                            sess["user"] = "adm"
                            sess["role"] = "admin"
                        hdrs = {"X-Requested-With": "XMLHttpRequest"}

                        r_status = client.get("/api/bras/status")
                        self.assertEqual(r_status.status_code, 200)
                        self.assertEqual(r_status.json, {"BRAS-1": True})

                        r_conn = client.post("/api/bras/connect", json={}, headers=hdrs)
                        self.assertEqual(r_conn.status_code, 200)
                        self.assertEqual(r_conn.json, {"status": {"BRAS-1": True}})
                        service_cm.init_bras.assert_called_once_with(cfg["bras"])

                        r_search = client.post("/api/bras/search", json={"query": "sub1"}, headers=hdrs)
                        self.assertEqual(r_search.status_code, 200)
                        self.assertEqual(len(r_search.json["sessions"]), 1)
                        self.assertEqual(r_search.json["sessions"][0]["vlan"], "2280")

                        r_bad = client.post("/api/bras/search", json={"query": "bad;cmd"}, headers=hdrs)
                        self.assertEqual(r_bad.status_code, 400)

                        r_clear = client.post("/api/bras/clear",
                                              json={"bras": "BRAS-1", "interface": "ppp0.1"},
                                              headers=hdrs)
                        self.assertEqual(r_clear.status_code, 200)
                        self.assertEqual(r_clear.json, {"result": "Cleared"})

                        r_clear_all = client.post("/api/bras/clear_all",
                                                  json={"sessions": [{"bras": "BRAS-1", "interface": "ppp0.1"}]},
                                                  headers=hdrs)
                        self.assertEqual(r_clear_all.status_code, 200)
                        self.assertEqual(r_clear_all.json, {"ok": 1, "fail": 0})

                        r_tr = client.post("/api/bras/traffic",
                                           json={"bras": "BRAS-1", "interface": "ppp0.1"},
                                           headers=hdrs)
                        self.assertEqual(r_tr.status_code, 200)
                        self.assertEqual(r_tr.json["input_bytes"], 500)
                        self.assertEqual(r_tr.json["output_bytes"], 1000)

                        # Empty BRAS traffic output must NOT report RPC service outage (503).
                        service_cm.bras_cmd.side_effect = None
                        service_cm.bras_cmd.return_value = ""
                        r_empty = client.post("/api/bras/traffic",
                                              json={"bras": "BRAS-1", "interface": "ppp0.1"},
                                              headers=hdrs)
                        self.assertEqual(r_empty.status_code, 500)
                        self.assertEqual(r_empty.json, {"error": "Нет ответа от BRAS"})

                    # Missing socket in service-owner mode must fail closed (503), no fallback.
                    dead_env = {**env, "OLT_RPC_SOCKET": str(Path(tmp) / "missing.sock")}
                    with patch.dict(os.environ, dead_env, clear=False), \
                         patch("auth.load_users", return_value={"adm": {"role": "admin", "password": "", "prefs": {}}}), \
                         patch("routes.bras._manager", side_effect=AssertionError("No local fallback")):
                        r_down = client.get("/api/bras/status")
                        self.assertEqual(r_down.status_code, 503)
                        self.assertIn("OLT Connection Service is unavailable", r_down.json["error"])
                finally:
                    if old_routing is not None:
                        os.environ["OLT_RPC_ROUTING"] = old_routing
            finally:
                stop_box["loop"].call_soon_threadsafe(stop_box["stop"].set)
                th.join(timeout=5.0)

    def test_legacy_flask_mode_uses_local_manager_for_bras_status(self):
        local_cm = Mock()
        local_cm.bras_status.return_value = {"BRAS-LOCAL": True}
        env = {"OLT_CONNECTION_OWNER": "flask", "OLT_RPC_ROUTING": "0"}
        with patch.dict(os.environ, env, clear=False), \
             patch("auth.load_users", return_value={"adm": {"role": "admin", "password": "", "prefs": {}}}), \
             patch("routes.bras._manager", return_value=local_cm), \
             patch("routes.bras._rpc", side_effect=AssertionError("Must not use RPC in flask mode")):
            flask_app = _make_app()
            client = flask_app.test_client()
            with client.session_transaction() as sess:
                sess["user"] = "adm"
                sess["role"] = "admin"
            r = client.get("/api/bras/status")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json, {"BRAS-LOCAL": True})


class ServiceMonitorsAndWarmupTests(unittest.TestCase):
    def test_build_bras_health_targets_deduplicates_and_validates(self):
        self.assertEqual(osm.build_bras_health_targets({}), [])
        self.assertEqual(osm.build_bras_health_targets({"bras": None}), [])
        with self.assertRaises(ValueError):
            osm.build_bras_health_targets({"bras": "invalid"})
        targets = osm.build_bras_health_targets({
            "bras": [
                {"name": "B1", "host": "192.0.2.20"},
                {"name": "B1-dup", "host": "192.0.2.20"},
                {"name": "", "host": "192.0.2.21"},
                {"name": "no-host", "host": ""},
            ]
        })
        self.assertEqual(targets, [
            {"kind": "bras", "name": "B1", "host": "192.0.2.20"},
            {"kind": "bras", "name": "192.0.2.21", "host": "192.0.2.21"},
        ])

    def test_start_service_monitors_includes_olt_and_bras_targets(self):
        manager = Mock()
        settings = _base_settings()
        env = {"OLT_ENABLE_SERVICE_MONITORS": "1", "OLT_CONNECTION_OWNER": "service"}
        state = osm.start_service_monitors(manager, settings_loader=lambda: settings, environ=env)
        self.assertEqual(state["health_targets"], 1)
        self.assertEqual(state["bras_health_targets"], 1)
        targets_cb = manager.start_health.call_args[0][0]
        self.assertEqual(targets_cb(), [
            {"kind": "olt", "name": "OLT-1", "host": "192.0.2.10"},
            {"kind": "bras", "name": "BRAS-1", "host": "192.0.2.20"},
        ])

    def test_service_warmup_bras_initializes_and_handles_failures(self):
        manager = Mock()
        cfg = _base_settings()
        res = asyncio.run(ocs._warmup_bras_startup(manager, settings_loader=lambda: cfg))
        manager.init_bras.assert_called_once_with(cfg["bras"])
        self.assertEqual(res, manager.init_bras.return_value)

        manager.init_bras.side_effect = RuntimeError("bras unreachable")
        res_err = asyncio.run(ocs._warmup_bras_startup(manager, settings_loader=lambda: cfg))
        self.assertEqual(res_err, {})


class SettingsBrasReconcileAndProbeTests(unittest.TestCase):
    def test_settings_post_reconciles_bras_via_rpc_only_when_changed(self):
        from flask import Flask
        from routes.settings import settings_bp

        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(settings_bp)
        client = app.test_client()

        old = _base_settings()
        changed_bras = _base_settings()
        changed_bras["bras"] = [{"name": "BRAS-2", "host": "192.0.2.22", "username": "u", "password": "p"}]

        with patch.dict(os.environ, {"OLT_CONNECTION_OWNER": "service", "OLT_RPC_TOKEN": "t" * 32}), \
             patch("auth.refresh_session", return_value={"role": "admin"}), \
             patch("routes.settings.load_settings", return_value=old), \
             patch("routes.settings.save_settings"), \
             patch("routes.settings.invalidate_settings_cache"), \
             patch("routes.settings.cm.stop_oxidized_timer"), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.bras_connect", return_value={"BRAS-2": True}) as bc:
            resp = client.post("/api/settings", json=changed_bras)
        self.assertEqual(resp.status_code, 200)
        bc.assert_called_once_with()

        with patch.dict(os.environ, {"OLT_CONNECTION_OWNER": "service", "OLT_RPC_TOKEN": "t" * 32}), \
             patch("auth.refresh_session", return_value={"role": "admin"}), \
             patch("routes.settings.load_settings", return_value=old), \
             patch("routes.settings.save_settings"), \
             patch("routes.settings.invalidate_settings_cache"), \
             patch("routes.settings.cm.stop_oxidized_timer"), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.bras_connect") as bc_same:
            resp_same = client.post("/api/settings", json=_base_settings())
        self.assertEqual(resp_same.status_code, 200)
        bc_same.assert_not_called()


class MonitorAsyncProbeTargetKindTests(unittest.IsolatedAsyncioTestCase):
    async def test_monitor_async_passes_resource_kind_to_health_probe(self):
        mgr = object.__new__(cm_mod.ConnectionManager)
        mgr._olt_pools = {}
        mgr._reset_states = {}
        mgr._bras = {}
        mgr._health = {}
        mgr._health_probe = AsyncMock(return_value=None)
        olts = [{"name": "OLT-1", "host": "192.0.2.10", "vendor": "zte"}]
        bras = [{"name": "BRAS-1", "host": "192.0.2.20"}]
        await mgr._monitor_async(olts, bras, probe=True)
        calls = mgr._health_probe.await_args_list
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0].args, ("192.0.2.10", [{"kind": "olt"}]))
        self.assertEqual(calls[1].args, ("192.0.2.20", [{"kind": "bras"}]))


class ApiV1BrasRpcTests(unittest.TestCase):
    @unittest.skipUnless(hasattr(asyncio, "start_unix_server"), "AF_UNIX server requires POSIX")
    def test_api_v1_health_and_bras_routes_use_rpc_when_service_owns(self):
        cfg = _base_settings()
        cfg["api_keys"] = [{"key": "k_v1_bras", "role": "admin", "enabled": True}]
        service_cm = Mock()
        service_cm.bras_status.return_value = {"BRAS-1": True}
        service_cm.bras_search.return_value = (
            [{"username": "sub1", "bras": "BRAS-1", "interface": "ppp0.1"}],
            [],
        )
        service_cm.bras_cmd.side_effect = (
            lambda _n, cmd, _t=60: "12 packets input, 1200 bytes\n6 packets output, 600 bytes\n"
            if "show interfaces" in cmd else "Cleared"
        )

        token = "v" * 40
        with tempfile.TemporaryDirectory(prefix="tv1b_") as tmp:
            sock_path = str(Path(tmp) / "rpc.sock")
            stop_box: dict = {}
            ready = threading.Event()

            def run_server():
                loop = asyncio.new_event_loop()
                asyncio.set_event_loop(loop)
                stop_ev = asyncio.Event()
                stop_box["loop"] = loop
                stop_box["stop"] = stop_ev
                with patch("db.load_settings", return_value=cfg):
                    handlers = ocs.build_handlers(service_cm)
                srv = RpcServer(sock_path, token, handlers)
                loop.run_until_complete(srv.start())
                ready.set()
                try:
                    loop.run_until_complete(stop_ev.wait())
                finally:
                    loop.run_until_complete(srv.close())
                    loop.close()

            th = threading.Thread(target=run_server, daemon=True)
            th.start()
            self.assertTrue(ready.wait(timeout=5.0))
            try:
                env = {
                    "OLT_CONNECTION_OWNER": "service",
                    "OLT_CONNECTION_PROCESS": "flask",
                    "OLT_RPC_SOCKET": sock_path,
                    "OLT_RPC_TOKEN": token,
                }
                local_cm = Mock()
                local_cm.bras_status.side_effect = AssertionError("Flask cm must not be used")
                local_cm.bras_search.side_effect = AssertionError("Flask cm must not be used")
                local_cm.bras_cmd.side_effect = AssertionError("Flask cm must not be used")
                with patch.dict(os.environ, env, clear=False), \
                     patch("routes.api_v1.cm", local_cm), \
                     patch("db.load_settings", return_value=cfg), \
                     patch("routes.api_v1.load_settings", return_value=cfg):
                    flask_app = _make_app()
                    client = flask_app.test_client()
                    hdrs = {"X-API-Key": "k_v1_bras"}

                    rh = client.get("/api/v1/health")
                    self.assertEqual(rh.status_code, 200)
                    self.assertEqual(rh.json["data"]["bras_connected"], {"BRAS-1": True})

                    rs = client.get("/api/v1/bras/sessions?q=sub1", headers=hdrs)
                    self.assertEqual(rs.status_code, 200)
                    self.assertEqual(rs.json["count"], 1)

                    rc = client.delete("/api/v1/bras/sessions/ppp0.1", json={"bras": "BRAS-1"}, headers=hdrs)
                    self.assertEqual(rc.status_code, 200)
                    self.assertEqual(rc.json["result"], "Cleared")

                    rt = client.get("/api/v1/bras/traffic?bras=BRAS-1&interface=ppp0.1", headers=hdrs)
                    self.assertEqual(rt.status_code, 200)
                    self.assertEqual(rt.json["data"]["input_bytes"], 600)
                    self.assertEqual(rt.json["data"]["output_bytes"], 1200)

                    service_cm.bras_cmd.side_effect = None
                    service_cm.bras_cmd.return_value = ""
                    re = client.get("/api/v1/bras/traffic?bras=BRAS-1&interface=ppp0.1", headers=hdrs)
                    self.assertEqual(re.status_code, 502)
                    self.assertIn("Нет ответа от BRAS", re.json["error"])

                dead_env = {**env, "OLT_RPC_SOCKET": str(Path(tmp) / "missing.sock")}
                with patch.dict(os.environ, dead_env, clear=False), \
                     patch("routes.api_v1.cm", local_cm):
                    r_down = client.get("/api/v1/health")
                    self.assertEqual(r_down.status_code, 503)
                    self.assertIn("OLT Connection Service is unavailable", r_down.json["error"])
            finally:
                stop_box["loop"].call_soon_threadsafe(stop_box["stop"].set)
                th.join(timeout=5.0)


if __name__ == "__main__":
    unittest.main()
