"""Tests for Level 2 diagnostic read cache, TTL settings, reuse, and invalidation."""
from __future__ import annotations

import tests  # noqa: F401  (hermetic environment)

import asyncio
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import AsyncMock, Mock, patch

from flask import Flask

import config
from olt_service.diag_cache import (
    BRAS_CACHE_TAG,
    DIAG_CACHE_TTL_DEFAULTS,
    DiagReadCache,
    diag_cache,
    host_key,
    normalize_diag_cache_ttl,
    valid_diag_cache_ttl,
)


class FakeClock:
    def __init__(self, start: float = 0.0):
        self.now = start

    def __call__(self) -> float:
        return self.now


class DiagCacheSettingsTests(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        app.secret_key = "test"
        from routes.settings import settings_bp
        app.register_blueprint(settings_bp)
        self.client = app.test_client()
        self.xhr = {"X-Requested-With": "XMLHttpRequest"}
        self.user = {"password": "", "role": "admin", "prefs": {}}
        self.enterContext(patch("auth.load_users", return_value={"adm": self.user}))
        self.enterContext(patch("db.load_users", return_value={"adm": self.user}))
        with self.client.session_transaction() as sess:
            sess["user"] = "adm"
            sess["role"] = "admin"

    def test_defaults_and_validators(self):
        self.assertEqual(config.DEFAULT_SETTINGS["diag_cache_ttl"], {"olt": 15, "port": 10, "onu": 5, "bras": 0})
        self.assertEqual(DIAG_CACHE_TTL_DEFAULTS, {"olt": 15, "port": 10, "onu": 5, "bras": 0})
        for good in (0, 1, 15, 300):
            self.assertTrue(valid_diag_cache_ttl(good))
        for bad in (-1, 301, True, False, 1.5, "10", None):
            self.assertFalse(valid_diag_cache_ttl(bad))
        self.assertEqual(
            normalize_diag_cache_ttl({"olt": 20, "port": "bad", "bras": 999}),
            {"olt": 20, "port": 10, "onu": 5, "bras": 300},
        )

    def test_settings_get_normalizes_and_post_validates_and_preserves(self):
        base = {"olts": [], "bras": [], "diag_cache_ttl": {"olt": 25, "port": 12, "onu": 6, "bras": 0}}
        with patch("routes.settings.load_settings", return_value=base):
            r = self.client.get("/api/settings")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json["diag_cache_ttl"], {"olt": 25, "port": 12, "onu": 6, "bras": 0})

        with patch("routes.settings.load_settings", return_value=base), \
             patch("routes.settings.save_settings") as save, \
             patch("routes.settings.invalidate_settings_cache"), \
             patch("routes.settings._apply_local_olt_runtime_settings"), \
             patch("routes.settings.cm.stop_oxidized_timer"):
            for bad_payload in (
                {"diag_cache_ttl": "nope"},
                {"diag_cache_ttl": []},
                {"diag_cache_ttl": {"unknown": 5}},
                {"diag_cache_ttl": {"olt": -1}},
                {"diag_cache_ttl": {"port": 301}},
                {"diag_cache_ttl": {"onu": True}},
                {"diag_cache_ttl": {"bras": 1.5}},
                {"diag_cache_ttl": {"bras": "0"}},
            ):
                self.assertEqual(
                    self.client.post("/api/settings", headers=self.xhr, json=bad_payload).status_code,
                    400,
                    bad_payload,
                )
            save.assert_not_called()

            # Partial update merges with existing values
            ok = self.client.post("/api/settings", headers=self.xhr, json={"diag_cache_ttl": {"bras": 7}})
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(
                save.call_args.args[0]["diag_cache_ttl"],
                {"olt": 25, "port": 12, "onu": 6, "bras": 7},
            )

            # Unrelated update preserves existing diag_cache_ttl
            ok2 = self.client.post("/api/settings", headers=self.xhr, json={"olt_pool_size": 3})
            self.assertEqual(ok2.status_code, 200)
            self.assertEqual(
                save.call_args.args[0]["diag_cache_ttl"],
                {"olt": 25, "port": 12, "onu": 6, "bras": 0},
            )


class DiagReadCacheCoreTests(unittest.TestCase):
    def test_ttl_hit_expiry_isolation_and_live_ttl_drop(self):
        clock = FakeClock(10.0)
        cache = DiagReadCache(limit=2, clock=clock)
        calls = 0

        def op():
            nonlocal calls
            calls += 1
            return {"items": [calls]}

        with patch("olt_service.diag_cache.get_diag_cache_ttl", return_value=10):
            first = cache.read("olt", "h1", ("k", 1), op)
            first["items"].append(999)
            second = cache.read("olt", "h1", ("k", 1), op)
            self.assertEqual(second, {"items": [1]})
            self.assertEqual(calls, 1)

            # Lowering TTL immediately expires stored entry without explicit flush
            with patch("olt_service.diag_cache.get_diag_cache_ttl", return_value=3):
                clock.now = 14.0
                third = cache.read("olt", "h1", ("k", 1), op)
            self.assertEqual(third, {"items": [2]})
            self.assertEqual(calls, 2)

            # Setting TTL=0 immediately bypasses cache
            with patch("olt_service.diag_cache.get_diag_cache_ttl", return_value=0):
                fourth = cache.read("olt", "h1", ("k", 1), op)
            self.assertEqual(fourth, {"items": [3]})
            self.assertEqual(calls, 3)

        # LRU eviction at limit=2
        cache.put("h1", ("a",), 1)
        cache.put("h1", ("b",), 2)
        cache.put("h1", ("c",), 3)
        self.assertEqual(cache.get("olt", "h1", ("a",), ttl=60), (False, None))
        self.assertEqual(cache.get("olt", "h1", ("c",), ttl=60), (True, 3))

    def test_singleflight_coalesces_even_with_zero_ttl_and_forwards_errors(self):
        cache = DiagReadCache()
        entered = threading.Event()
        release = threading.Event()
        calls = 0

        def op():
            nonlocal calls
            calls += 1
            entered.set()
            assert release.wait(5)
            return {"v": calls}

        with ThreadPoolExecutor(2) as ex:
            f1 = ex.submit(cache.read, "bras", BRAS_CACHE_TAG, ("q",), op, ttl=0)
            self.assertTrue(entered.wait(5))
            f2 = ex.submit(cache.read, "bras", BRAS_CACHE_TAG, ("q",), op, ttl=0)
            release.set()
            self.assertEqual(f1.result(5), {"v": 1})
            self.assertEqual(f2.result(5), {"v": 1})
        self.assertEqual(calls, 1)

        # Sequential call at ttl=0 executes again
        self.assertEqual(cache.read("bras", BRAS_CACHE_TAG, ("q",), lambda: {"v": 2}, ttl=0), {"v": 2})

        # Invalid results and exceptions are not cached
        self.assertEqual(cache.read("olt", "h1", ("inv",), lambda: [], valid=bool, ttl=15), [])
        self.assertEqual(cache.get("olt", "h1", ("inv",), ttl=15), (False, None))
        with self.assertRaises(RuntimeError):
            cache.read("olt", "h1", ("err",), lambda: (_ for _ in ()).throw(RuntimeError("boom")), ttl=15)
        self.assertEqual(cache.read("olt", "h1", ("err",), lambda: "ok", ttl=15), "ok")

    def test_barrier_prevents_stale_inflight_read_and_fetch_guards_missing_value(self):
        cache = DiagReadCache()
        entered = threading.Event()
        release = threading.Event()

        def slow_read():
            entered.set()
            assert release.wait(5)
            return {"stale": True}

        with ThreadPoolExecutor(2) as ex:
            fut = ex.submit(cache.read, "olt", "10.0.0.1", ("state",), slow_read, ttl=30)
            self.assertTrue(entered.wait(5))
            with cache.barrier("10.0.0.1"):
                # Concurrent read while barrier active bypasses cache
                self.assertEqual(
                    cache.read("olt", "10.0.0.1", ("state",), lambda: {"during": True}, ttl=30),
                    {"during": True},
                )
            release.set()
            self.assertEqual(fut.result(5), {"stale": True})

        self.assertEqual(cache.get("olt", "10.0.0.1", ("state",), ttl=30), (False, None))

        # fetch() early exit without slot.set() rejects waiter instead of hanging
        entered2 = threading.Event()
        release2 = threading.Event()

        def abort_leader():
            with cache.fetch("olt", "h2", ("ab",), ttl=30) as slot:
                if not slot.hit:
                    entered2.set()
                    assert release2.wait(5)
                    return None

        def follower():
            with cache.fetch("olt", "h2", ("ab",), ttl=30) as slot:
                return slot.value

        with ThreadPoolExecutor(2) as ex:
            a = ex.submit(abort_leader)
            self.assertTrue(entered2.wait(5))
            b = ex.submit(follower)
            release2.set()
            a.result(5)
            with self.assertRaises(RuntimeError):
                b.result(5)

    def test_unavailable_host_bypasses_cache(self):
        cache = DiagReadCache()
        calls = 0

        def op():
            nonlocal calls
            calls += 1
            return {"ok": calls}

        self.assertEqual(cache.read("olt", "h1", ("k",), op, ttl=30, available=lambda: True), {"ok": 1})
        self.assertEqual(cache.read("olt", "h1", ("k",), op, ttl=30, available=lambda: False), {"ok": 2})
        self.assertEqual(calls, 2)


class OltToPortReuseAndDiagTests(unittest.TestCase):
    def setUp(self):
        diag_cache.clear()
        self.addCleanup(diag_cache.clear)
        from olt_rpc import state
        state._offline_cache.clear()
        self.addCleanup(state._offline_cache.clear)
        self.cfg = {
            "name": "OLT-1",
            "host": "192.0.2.50",
            "vendor": "zte",
            "community": "pub",
            "prompt": "#",
            "username": "u",
            "password": "p",
            "username_prompt": "Username:",
            "password_prompt": "Password:",
            "cmds": {
                "onu_state": "sh gpon onu state {olt_port}",
                "baseinfo": "show gpon onu baseinfo {olt_port}",
                "signal": "sh pon power attenuation {onu}",
            },
        }
        self.ttls = {"olt": 15, "port": 10, "onu": 5, "bras": 0}
        self.enterContext(patch("olt_service.diag_cache.get_diag_cache_ttl", side_effect=lambda s: self.ttls[s]))
        self.enterContext(patch("olt_service.diag_cache.is_host_available", return_value=True))
        self.enterContext(patch("olt_driver.get_olt_config", return_value=self.cfg))

    def test_rpc_olt_states_reused_by_port_state_and_respects_zero_ttl(self):
        from olt_rpc.state import _state_all_sync
        from olt_rpc.port_reads import _port_state_sync

        rows = [
            {"idx": "1/1/2:10", "admin": "enable", "omcc": "", "phase": "working", "channel": "", "sn": "SN10"},
            {"idx": "1/1/2:2", "admin": "enable", "omcc": "", "phase": "LOS", "channel": "", "sn": "SN2"},
            {"idx": "1/1/3:1", "admin": "enable", "omcc": "", "phase": "working", "channel": "", "sn": "SN3"},
        ]
        with patch("snmp_first.olt_states", return_value=rows) as olt_snmp, \
             patch("snmp_first.port_states", side_effect=AssertionError("must reuse OLT cache")):
            all_res = _state_all_sync("OLT-1")
            self.assertEqual(len(all_res["states"]), 3)
            port_res = _port_state_sync("OLT-1", "gpon-olt_1/1/2")
            self.assertEqual(port_res["source"], "olt_cache")
            self.assertEqual([r["idx"] for r in port_res["states"]], ["1/1/2:2", "1/1/2:10"])
            empty_port = _port_state_sync("OLT-1", "gpon-olt_1/1/9")
            self.assertEqual(empty_port, {"states": [], "source": "olt_cache"})
            self.assertEqual(olt_snmp.call_count, 1)

        # Disabled when port TTL is 0
        self.ttls["port"] = 0
        with patch("snmp_first.port_states", return_value=rows[:1]) as p_snmp:
            res = _port_state_sync("OLT-1", "gpon-olt_1/1/2")
            self.assertEqual(res["source"], "snmp")
            p_snmp.assert_called_once()

    def test_rpc_offline_snmp_and_telnet_reuse_and_port_offline_cache(self):
        from olt_rpc.state import _olt_state_time_sync, _port_state_time_sync

        info = {("268435712", "5"): {"time": "2026-12-30 12:00:00", "cause": "DyingGasp"}}
        with patch("snmp.detect_platform_sync", return_value="c300"), \
             patch("snmp._decode_port_ifindex", return_value="1/1/2"), \
             patch("snmp.get_olt_offline_info_snmp_sync", return_value=info) as olt_walk, \
             patch("snmp.get_port_offline_info_snmp_sync", side_effect=AssertionError("must reuse OLT walk")):
            olt_res = _olt_state_time_sync("OLT-1", ["1/1/2:5"])
            self.assertEqual(olt_res["times"]["1/1/2:5"], "2026-12-30 12:00:00")
            port_res = _port_state_time_sync("OLT-1", "gpon-olt_1/1/2", ["1/1/2:5", "1/1/2:9"])
            self.assertEqual(port_res["source"], "snmp")
            self.assertEqual(port_res["times"]["1/1/2:5"], {"time": "2026-12-30 12:00:00", "cause": "DyingGasp"})
            self.assertEqual(port_res["times"]["1/1/2:9"], {"time": "N/A", "cause": ""})
            self.assertEqual(olt_walk.call_count, 1)

        # Port SNMP offline walk is cached across subsets
        diag_cache.clear()
        port_map = {5: {"time": "2026-12-30 10:00:00", "cause": "LOS"}, 6: {"time": "2026-12-30 11:00:00", "cause": ""}}
        with patch("snmp.get_port_offline_info_snmp_sync", return_value=port_map) as p_walk:
            r1 = _port_state_time_sync("OLT-1", "gpon-olt_1/1/2", ["1/1/2:5"])
            r2 = _port_state_time_sync("OLT-1", "gpon-olt_1/1/2", ["1/1/2:6"])
            self.assertEqual(r1["times"]["1/1/2:5"]["cause"], "LOS")
            self.assertEqual(r2["times"]["1/1/2:6"]["time"], "2026-12-30 11:00:00")
            self.assertEqual(p_walk.call_count, 1)

        # Telnet fallback reuse from OLT-wide to port-level
        diag_cache.clear()
        self.cfg["community"] = ""
        detail_out = "1   2026-12-30 08:00:00   2026-12-30 09:00:00   DyingGasp\n"
        with patch("olt_driver.olt_run", return_value=[detail_out]) as run_mock:
            r_olt = _olt_state_time_sync("OLT-1", ["1/1/2:5"])
            self.assertEqual(r_olt["times"]["1/1/2:5"], "2026-12-30 09:00:00")
            r_port = _port_state_time_sync("OLT-1", "gpon-olt_1/1/2", ["1/1/2:5"])
            self.assertEqual(r_port["times"]["1/1/2:5"], "2026-12-30 09:00:00")
            self.assertEqual(run_mock.call_count, 1)

    def test_port_admin_all_reused_for_single_port(self):
        from olt_rpc.port_reads import read_port_admin

        all_payload = {
            "ports": [
                {"olt_port": "gpon-olt_1/1/1", "ifindex": 100, "if_admin_status": 1},
                {"olt_port": "gpon-olt_1/1/2", "ifindex": 101, "if_admin_status": 2},
            ]
        }
        with patch("snmp.get_gpon_admin", new_callable=AsyncMock, return_value=all_payload) as snmp_mock:
            self.assertEqual(read_port_admin("OLT-1", None), all_payload)
            self.assertEqual(read_port_admin("OLT-1", "gpon-olt_1/1/2"), {"ifindex": 101, "if_admin_status": 2})
            self.assertEqual(read_port_admin("OLT-1", "gpon-olt_1/1/9"), {"ifindex": None, "if_admin_status": None})
            self.assertEqual(snmp_mock.await_count, 1)

    def test_flask_diag_reuse_concurrency_and_invalidation(self):
        from routes.diag import diag_bp
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(diag_bp)
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user"] = "op"
        xhr = {"X-Requested-With": "XMLHttpRequest"}

        # OLT state -> port state reuse & concurrent olt_state_all coalescing (no 429)
        rows = [
            {"idx": "1/1/2:3", "admin": "enable", "omcc": "", "phase": "working", "channel": "", "sn": "SN3"},
            {"idx": "1/1/2:1", "admin": "enable", "omcc": "", "phase": "LOS", "channel": "", "sn": "SN1"},
        ]
        entered = threading.Event()
        release = threading.Event()

        def slow_olt_states(_cfg):
            entered.set()
            assert release.wait(5)
            return list(rows)

        with patch.dict(os.environ, {"OLT_CONNECTION_OWNER": "flask", "OLT_RPC_STATE_DIAGNOSTICS": "0"}), \
             patch("routes.diag.get_olt_config", return_value=self.cfg), \
             patch("snmp_first.olt_states", side_effect=slow_olt_states) as olt_snmp, \
             patch("snmp_first.port_states", side_effect=AssertionError("must reuse OLT state")):
            c1, c2 = app.test_client(), app.test_client()
            for c in (c1, c2):
                with c.session_transaction() as sess:
                    sess["user"] = "op"
            with ThreadPoolExecutor(2) as ex:
                f1 = ex.submit(lambda: c1.post("/api/diag/olt_state_all", json={"olt": "OLT-1"}, headers=xhr))
                self.assertTrue(entered.wait(5))
                f2 = ex.submit(lambda: c2.post("/api/diag/olt_state_all", json={"olt": "OLT-1"}, headers=xhr))
                release.set()
                r1, r2 = f1.result(5), f2.result(5)
            self.assertEqual(r1.status_code, 200)
            self.assertEqual(r2.status_code, 200)
            self.assertEqual(olt_snmp.call_count, 1)

            rp = client.post("/api/diag/port_state", json={"olt": "OLT-1", "onu_addr": "gpon-onu_1/1/2:1"}, headers=xhr)
            self.assertEqual(rp.status_code, 200)
            self.assertEqual([s["idx"] for s in rp.json["states"]], ["1/1/2:1", "1/1/2:3"])

        # Flask clock set invalidates cache for host
        with patch.dict(os.environ, {"OLT_CONNECTION_OWNER": "flask", "OLT_RPC_DIAGNOSTICS_EXTRA": "0"}), \
             patch("routes.diag.get_olt_config", return_value=self.cfg), \
             patch("routes.diag.olt_run", return_value=["ok"]):
            rc = client.post("/api/diag/olt_clock", json={"olt": "OLT-1", "action": "set"}, headers=xhr)
            self.assertEqual(rc.status_code, 200)
        self.assertEqual(
            diag_cache.get("olt", "192.0.2.50", ("olt_states", *host_key(self.cfg, "OLT-1"))),
            (False, None),
        )

    def test_write_paths_invalidate_only_target_host_and_signal_poll_skips_offline(self):
        from olt_rpc.diag_extra import _apply_cfg_sync, _clock_sync, _signal_poll_sync
        from olt_driver import read_olt_vlan

        other_cfg = {**self.cfg, "host": "192.0.2.99", "name": "OLT-2"}
        diag_cache.put("192.0.2.50", ("k1",), {"a": 1})
        diag_cache.put("192.0.2.99", ("k2",), {"b": 2})

        with patch("olt_driver.olt_run", return_value=["ok"]):
            _apply_cfg_sync("OLT-1", "gpon-onu_1/1/1:1", ["description test"], [], [], 1, False)
        self.assertEqual(diag_cache.get("olt", "192.0.2.50", ("k1",)), (False, None))
        self.assertEqual(diag_cache.get("olt", "192.0.2.99", ("k2",)), (True, {"b": 2}))

        diag_cache.put("192.0.2.50", ("k1",), {"a": 3})
        with patch("olt_driver.olt_run", return_value=["ok"]):
            _clock_sync("OLT-1", "set")
        self.assertEqual(diag_cache.get("olt", "192.0.2.50", ("k1",)), (False, None))

        # signal_poll never caches offline, caches online
        with patch("snmp_first.onu_signals", side_effect=[{}, {"onu_rx": -20.0}]):
            off = _signal_poll_sync("OLT-1", "gpon-onu_1/1/1:1")
            self.assertFalse(off["online"])
            on = _signal_poll_sync("OLT-1", "gpon-onu_1/1/1:1")
            self.assertTrue(on["online"])
            on2 = _signal_poll_sync("OLT-1", "gpon-onu_1/1/1:1")
            self.assertEqual(on2, on)

        # read_olt_vlan caches per host/vlan
        vlan_raw = "vlanid :100\nname :INET\nport(untagged):\nport(tagged):\n  xgei_1/1/1\n"
        with patch("olt_driver.olt_run", return_value=[vlan_raw]) as run_mock:
            v1 = read_olt_vlan("OLT-1", 100)
            v2 = read_olt_vlan("OLT-1", 100)
            self.assertEqual(v1, v2)
            self.assertEqual(run_mock.call_count, 1)

        # ConnectionManager reset_olt_pool and olt_run_write invalidate target host
        from connection_manager import cm
        diag_cache.put("192.0.2.50", ("k1",), {"a": 4})
        with patch.object(cm, "_submit", return_value=["ok"]):
            cm.olt_run_write("192.0.2.50", "u", "p", ["write"])
        self.assertEqual(diag_cache.get("olt", "192.0.2.50", ("k1",)), (False, None))
        self.assertEqual(diag_cache.get("olt", "192.0.2.99", ("k2",)), (True, {"b": 2}))

        diag_cache.put("192.0.2.50", ("k1",), {"a": 5})
        with patch.object(cm, "_submit_bg"):
            cm.reset_olt_pool("192.0.2.50")
        self.assertEqual(diag_cache.get("olt", "192.0.2.50", ("k1",)), (False, None))

        # Status snapshot exposes diag_read_cache
        snap = cm.status_snapshot()
        self.assertIn("diag_read_cache", snap)
        self.assertIn("requests", snap["diag_read_cache"])
        _ = other_cfg


class BrasCacheTests(unittest.TestCase):
    def setUp(self):
        diag_cache.clear()
        self.addCleanup(diag_cache.clear)
        self.ttls = {"olt": 15, "port": 10, "onu": 5, "bras": 0}
        self.enterContext(patch("olt_service.diag_cache.get_diag_cache_ttl", side_effect=lambda s: self.ttls[s]))

    def test_bras_default_zero_no_cache_and_enabled_invalidation(self):
        from connection_manager import cm

        calls = 0

        def fake_submit(coro, timeout=60):
            nonlocal calls
            close = getattr(coro, "close", None)
            if close:
                close()
            calls += 1
            return ([{"user": "alice", "n": calls}], [])

        with patch.object(cm, "_submit", side_effect=fake_submit):
            # TTL=0: sequential calls do not cache
            r1 = cm.bras_search("alice")
            r2 = cm.bras_search("alice")
            self.assertEqual(r1[0][0]["n"], 1)
            self.assertEqual(r2[0][0]["n"], 2)

            # TTL>0: clean result cached
            self.ttls["bras"] = 10
            r3 = cm.bras_search("alice")
            r4 = cm.bras_search("alice")
            self.assertEqual(r3, r4)
            self.assertEqual(calls, 3)

            # clear command invalidates BRAS cache (fake_submit runs once for bras_cmd)
            cm._bras["BRAS-1"] = Mock(send=AsyncMock(return_value="ok"))
            try:
                cm.bras_cmd("BRAS-1", "clear subscriber session identifier interface ppp0.1")
            finally:
                cm._bras.pop("BRAS-1", None)
            prev_calls = calls
            r5 = cm.bras_search("alice")
            self.assertEqual(r5[0][0]["n"], prev_calls + 1)

            # bras_clear_all invalidates BRAS cache
            cm.bras_clear_all([{"bras": "BRAS-1", "interface": "ppp0.1"}])
            prev_calls = calls
            r6 = cm.bras_search("alice")
            self.assertEqual(r6[0][0]["n"], prev_calls + 1)

            # init_bras invalidates BRAS cache
            cm.init_bras([])
            prev_calls = calls
            r7 = cm.bras_search("alice")
            self.assertEqual(r7[0][0]["n"], prev_calls + 1)

        # Partial errors are not cached
        err_calls = 0

        def err_submit(coro, timeout=60):
            nonlocal err_calls
            close = getattr(coro, "close", None)
            if close:
                close()
            err_calls += 1
            return ([], ["BRAS-1: нет ответа"])

        with patch.object(cm, "_submit", side_effect=err_submit):
            cm.bras_search("bob")
            cm.bras_search("bob")
        self.assertEqual(err_calls, 2)


if __name__ == "__main__":
    unittest.main()
