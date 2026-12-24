import tests  # Load the isolated config before application modules.
import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import db

import olt_driver
from olt_rpc.onu_select import NO_STATE_WARNING, select_onu_ids

SN = {"1": {}, "2": {}}


class SelectOnuIdsTests(unittest.TestCase):
    def test_only_confirmed_offline_phases_are_selected(self):
        for phase in ("Logging", "SyncMib", "syncMib", "ConfiguringME", "BISinit",
                      "DownloadPhase", "AuthFail", "AuthFailed", "working"):
            with self.subTest(phase=phase):
                pairs = [("1", phase), ("2", "LOS")]
                self.assertEqual(select_onu_ids("not_working", SN, pairs), ({"2"}, ""))
                self.assertEqual(select_onu_ids("all", SN, pairs), ({"1", "2"}, ""))
        for phase in ("OffLine", "LOS", "DyingGasp", "SFi", "LoFi", "LOSi", "RogueDyingGasp"):
            with self.subTest(phase=phase):
                pairs = [("1", phase), ("2", "SyncMib")]
                self.assertEqual(select_onu_ids("not_working", SN, pairs), ({"1"}, ""))
        conflict = [("1", "LOS"), ("1", "Logging"), ("2", "working")]
        selected, warning = select_onu_ids("not_working", SN, conflict)
        self.assertEqual(selected, set())
        self.assertTrue(warning)

    def test_matrix(self):
        working = [("1", "working"), ("2", "working")]
        off = [("1", "OffLine"), ("2", "LOS")]
        mixed = [("1", "working"), ("2", "OffLine")]
        self.assertEqual(select_onu_ids("not_working", SN, working), (set(), ""))
        self.assertEqual(select_onu_ids("not_working", SN, off), ({"1", "2"}, ""))
        self.assertEqual(select_onu_ids("not_working", SN, mixed), ({"2"}, ""))
        self.assertEqual(select_onu_ids("all", SN, working), ({"1", "2"}, ""))
        self.assertEqual(select_onu_ids("not_working", SN, []), (set(), NO_STATE_WARNING))
        self.assertEqual(select_onu_ids("all", SN, []), ({"1", "2"}, ""))


class OltCfgCacheRecoveryTests(unittest.TestCase):
    def setUp(self):
        olt_driver._olt_cfg_cache = None
        olt_driver._olt_cfg_settings_version = -1
        self.addCleanup(setattr, olt_driver, "_olt_cfg_cache", None)
        self.addCleanup(setattr, olt_driver, "_olt_cfg_settings_version", -1)

    def test_driver_retries_real_settings_loader(self):
        rows = [{"key": "olts", "value": '[{"name":"lab","host":"192.0.2.1"}]'}]
        db.invalidate_settings_cache()
        self.addCleanup(db.invalidate_settings_cache)
        with (patch("db._sync_settings_epoch"),
              patch("db.db_conn", side_effect=lambda: nullcontext(None)),
              patch("db.fetchall", side_effect=[OSError("offline"), rows]) as query,
              patch("crypto.decrypt_settings", side_effect=lambda s: s)):
            with self.assertRaises(ValueError):
                olt_driver.get_olt_config("lab")
            for _ in range(2):
                self.assertEqual(olt_driver.get_olt_config("lab")["host"], "192.0.2.1")
            self.assertEqual(query.call_count, 2)

    def test_recovers_after_db_failure(self):
        good = {"olts": [{"name": "A", "host": "10.0.0.1", "vendor": "zte_c620",
                          "community": "c"}]}
        calls = []

        def load():
            calls.append(1)
            return ({"olts": []}, -1) if len(calls) == 1 else (good, 3)

        with patch("olt_driver.load_settings_with_version", side_effect=load), \
             patch("olt_driver.settings_version", return_value=3):
            self.assertFalse(olt_driver.host_is_c620("10.0.0.1"))
            self.assertIsNone(olt_driver._olt_cfg_cache)
            self.assertTrue(olt_driver.host_is_c620("10.0.0.1"))
            self.assertEqual(olt_driver.host_vendor_community("10.0.0.1"),
                             ("zte_c620", "c"))
        self.assertEqual(len(calls), 2)

    def test_valid_empty_config_is_cached(self):
        with patch("olt_driver.load_settings_with_version",
                   return_value=({"olts": []}, 4)) as load, \
             patch("olt_driver.settings_version", return_value=4):
            olt_driver.host_is_c620("10.0.0.1")
            olt_driver.host_is_c620("10.0.0.1")
            olt_driver.host_vendor_community("10.0.0.1")
        self.assertEqual(load.call_count, 1)


class NetworkGuardTests(unittest.TestCase):
    def test_external_connect_is_blocked_and_recorded(self):
        import os
        import socket
        import tests
        if os.environ.get('OLT_TESTS_ALLOW_NETWORK') == '1':
            self.skipTest('network guard disabled explicitly')
        before = len(tests.NETWORK_ATTEMPTS)
        with socket.socket() as sock:
            with self.assertRaises(OSError):
                sock.connect(('10.255.255.1', 23))
        self.assertEqual(tests.NETWORK_ATTEMPTS[before:], [('10.255.255.1', 23)])
        del tests.NETWORK_ATTEMPTS[before:]


class StateTimeBatchTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required for the UI test")
    def test_ui_batching_and_counts(self):
        subprocess.run(["node", str(Path(__file__).with_name("test_state_time.js"))],
                       check=True, timeout=30)

    def test_limits_aligned(self):
        from olt_rpc.state import MAX_STATE_TIME_BATCH, _indices
        from routes.diag import _clean_idx_list
        ok = [f"1/1/1:{i}" for i in range(1, MAX_STATE_TIME_BATCH + 1)]
        self.assertEqual(len(_indices(ok)), MAX_STATE_TIME_BATCH)
        self.assertEqual(len(_clean_idx_list(ok)), MAX_STATE_TIME_BATCH)
        over = ok + ["1/1/2:1"]
        with self.assertRaises(ValueError):
            _indices(over)
        with self.assertRaises(ValueError):
            _clean_idx_list(over)

    def test_offline_walk_is_cached_between_batches(self):
        from olt_rpc import state
        state._offline_cache.clear()
        cfg = {"host": "192.0.2.9", "vendor": "zte"}
        info = {(1, 5): {"time": "2026-01-01 00:00:00"}}
        with patch("snmp.detect_platform_sync", return_value="c300"), \
             patch("snmp._decode_port_ifindex", return_value="1/1/1"), \
             patch("snmp.get_olt_offline_info_snmp_sync", return_value=info) as walk:
            first = state.olt_offline_by_idx(cfg, "public")
            second = state.olt_offline_by_idx(cfg, "public")
        self.assertEqual(walk.call_count, 1)
        self.assertEqual(first, second)
        self.assertIn("1/1/1:5", first)
        state._offline_cache.clear()

    def test_parallel_batches_share_one_walk(self):
        from olt_rpc import state

        waiting = threading.Event()
        started = threading.Event()

        class ObservedFuture(Future):
            def result(self, *args, **kwargs):
                waiting.set()
                return super().result(*args, **kwargs)

        def fetch(*args, **kwargs):
            started.set()
            self.assertTrue(waiting.wait(5))
            return {(1, 2): {"time": "2026-01-01 01:02:03"}}

        cfg = {"host": "192.0.2.23"}
        with (patch.object(state, "_offline_cache", {}),
              patch("olt_service.singleflight.Future", ObservedFuture),
              patch("snmp.detect_platform_sync", return_value="c300"),
              patch("snmp._decode_port_ifindex", return_value="1/1/1"),
              patch("snmp.get_olt_offline_info_snmp_sync", side_effect=fetch) as walk,
              ThreadPoolExecutor(2) as pool):
            first = pool.submit(state.olt_offline_by_idx, cfg, "test")
            self.assertTrue(started.wait(5))
            second = pool.submit(state.olt_offline_by_idx, cfg, "test")
            self.assertEqual(first.result(10), second.result(10))
            self.assertEqual(walk.call_count, 1)

    def test_empty_walk_is_retried_and_success_expires(self):
        from olt_rpc import state

        cfg = {"host": "192.0.2.19"}
        info = {(1, 2): {"time": "2026-01-01 01:02:03"}}
        with (patch.object(state, "_offline_cache", {}),
              patch.object(state, "time") as clock,
              patch("snmp.detect_platform_sync", return_value="c300"),
              patch("snmp._decode_port_ifindex", return_value="1/1/1"),
              patch("snmp.get_olt_offline_info_snmp_sync", side_effect=[{}, info, info]) as walk):
            clock.monotonic.return_value = 0
            self.assertFalse(state.olt_offline_by_idx(cfg, "test"))
            self.assertTrue(state.olt_offline_by_idx(cfg, "test"))
            clock.monotonic.return_value = state._OFFLINE_TTL + 1
            self.assertTrue(state.olt_offline_by_idx(cfg, "test"))
            self.assertEqual(walk.call_count, 3)


class TestEnvironmentTests(unittest.TestCase):
    def test_inherited_config_is_ignored(self):
        root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as directory:
            stand_in = Path(directory) / "external.db"
            env = dict(os.environ, OLT_DB_TYPE="mariadb", OLT_DB_PATH=str(stand_in),
                       OLT_SKIP_DOTENV="0", OLT_WARMUP="1", OLT_HEALTH="1")
            code = """
import tests, config, db, os
from pathlib import Path
assert db.db_type() == "sqlite"
assert Path(db.DB_PATH).parent == Path(tests._TMP)
assert config.__file__.endswith("config.py.example")
assert os.environ["OLT_SKIP_DOTENV"] == "1"
assert os.environ["OLT_HEALTH"] == os.environ["OLT_WARMUP"] == "0"
db.init_db()
db.save_settings({"olts": [{"name": "test"}]})
"""
            subprocess.run([sys.executable, "-B", "-c", code], cwd=root,
                           env=env, check=True, timeout=30)
            self.assertFalse(stand_in.exists())


class CopyPhaseTests(unittest.TestCase):
    def test_missing_and_unrecognized_phases_in_all_readers(self):
        import snmp
        import snmp_first
        from flask import Flask
        from olt_rpc.copy_oxidized import _discover_port_sync, _read_port_oxidized_sync
        from olt_rpc.copy_port import _read_port_sync
        from routes.copy_onu import copy_bp

        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(copy_bp)
        client = app.test_client()
        with client.session_transaction() as session:
            session["user"] = "lab"

        port = "gpon-olt_1/1/1"
        raw = "onu 1 type CDATA sn TEST00000001\nonu 2 type CDATA sn TEST00000002\n"
        nodes = Mock(text=raw)
        nodes.json.return_value = [{"name": "lab"}]
        serials = [{"lead": i, "sn": f"TEST{i:08d}"} for i in (1, 2)]

        for family, vendor, up, down in (("c300", "zte", 3, 6), ("c600", "zte_c620", 4, 7)):
            profile = snmp._ZTE_PROFILES[family]
            cfg = {"prompt": "#", "host": "192.0.2.1", "community": "test",
                   "vendor": vendor, "cmds": olt_driver.VENDOR_CMDS[vendor]}

            async def table(session, prefix):
                return phases if prefix.startswith(profile["phase"] + ".") else {}

            logging, sync_mib, auth_failed = (7, 2, 5) if family == "c300" else (1, 3, 6)
            registering = {"1": logging, "2": sync_mib}
            cases = [
                (registering, "not_working", [], False),
                (registering, "all", ["1", "2"], False),
                ({"1": sync_mib, "2": down}, "not_working", ["2"], False),
                ({"1": logging, "2": down}, "not_working", ["2"], False),
                ({"1": auth_failed, "2": down}, "not_working", ["2"], False),
                ({"1": up, "2": up}, "not_working", [], False),
                ({"1": up, "2": down}, "not_working", ["2"], False),
                ({}, "not_working", [], True),
                ({"1": 999, "2": 999}, "not_working", [], True),
                ({"1": up}, "not_working", [], True),
                ({"2": down}, "not_working", ["2"], True),
                ({}, "all", ["1", "2"], False),
            ]
            for phases, phase_filter, expected, warn in cases:
                with (self.subTest(family=family, phases=phases, phase_filter=phase_filter),
                      patch("snmp._profile", return_value=profile),
                      patch("snmp._session", return_value=MagicMock()),
                      patch("snmp._walk_prefix", side_effect=table),
                      patch("snmp.get_port_onus_snmp", return_value=serials),
                      patch("olt_driver.get_olt_config", return_value=cfg),
                      patch("olt_driver.olt_run", return_value=[raw]),
                      patch("routes.copy_onu.get_olt_config", return_value=cfg),
                      patch("routes.copy_onu.olt_run", return_value=[raw]),
                      patch("routes.copy_onu.olt_rpc_route_enabled", return_value=False),
                      patch("routes.copy_onu._get_onu_full_config",
                            side_effect=lambda *a: {"onu_id": a[3]}),
                      patch("db.load_settings", return_value={"oxidized": {"url": "https://example.invalid"}}),
                      patch("routes.oxidized._oxidized_get", return_value=nodes),
                      patch("connection_manager.cm._submit_bg", side_effect=lambda fn: asyncio.run(fn())),
                      patch("connection_manager.cm._sio") as sio):
                    args = ("lab", port, phase_filter)
                    metadata = _discover_port_sync(*args)
                    self.assertEqual(metadata["allowed_ids"], expected)
                    self.assertEqual(bool(metadata.get("warning")), warn)
                    body = dict(olt="lab", olt_port=port, phase_filter=phase_filter)
                    self.assertEqual(client.post("/api/copy/read", json=body).status_code, 200)
                    live = sio.emit.call_args.args[1]
                    self.assertTrue(live["done"])
                    self.assertFalse(live["error"])
                    ox = client.post("/api/copy/read_port_oxidized", json=body)
                    self.assertEqual(ox.status_code, 200)
                    for result in (live, ox.json, _read_port_sync(*args, "lab", "deadbeef"),
                                   _read_port_oxidized_sync(*args)):
                        self.assertEqual([o["onu_id"] for o in result["onus"]], expected)
                        self.assertEqual(bool(result["errors"]), warn)
                    if phases == registering:
                        diagnostic = snmp_first.port_states(cfg, port)
                        self.assertEqual([row["phase"] for row in diagnostic], ["Logging", "SyncMib"])
                    if not phases:
                        diagnostic = snmp_first.port_states(cfg, port)
                        self.assertEqual(diagnostic[0]["phase"], "OffLine")
                        self.assertNotIn("phase_known", diagnostic[0])


if __name__ == "__main__":
    unittest.main()
