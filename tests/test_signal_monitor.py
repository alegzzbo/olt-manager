"""Tests for GPON optical attenuation monitoring, history pruning, SN tracking and APIs."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

from flask import Flask

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import db as db_mod
from olt_service import signal_monitor as sm


def _temp_sqlite_db(testcase: unittest.TestCase) -> str:
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    path = os.path.join(tmp.name, "test.sqlite")
    old_type = db_mod.DB_TYPE
    old_path = db_mod.DB_PATH
    db_mod.DB_TYPE = "sqlite"
    db_mod.DB_PATH = path
    while not db_mod._pool.empty():
        try:
            c, _ = db_mod._pool.get_nowait()
            c.close()
        except Exception:
            break

    def restore():
        while not db_mod._pool.empty():
            try:
                c, _ = db_mod._pool.get_nowait()
                c.close()
            except Exception:
                break
        db_mod.DB_TYPE = old_type
        db_mod.DB_PATH = old_path

    testcase.addCleanup(restore)
    db_mod.init_db()
    return path


class SignalMonitorSettingsTests(unittest.TestCase):
    def test_defaults_and_validation(self):
        norm = sm.normalize_signal_monitor_settings(None)
        self.assertFalse(norm["enabled"])
        self.assertEqual(norm["interval_min"], 120)
        self.assertEqual(norm["retention_days"], 30)
        self.assertEqual(norm["deadband_db"], 0.5)
        self.assertEqual(norm["heartbeat_hours"], 24)
        self.assertEqual(norm["port_min_online"], 5)

        ok, _ = sm.validate_signal_monitor_settings({"enabled": True, "interval_min": 60, "retention_days": 30})
        self.assertTrue(ok)
        for bad in (
            {"interval_min": 59},
            {"interval_min": 1441},
            {"interval_min": True},
            {"interval_min": "120"},
            {"retention_days": 0},
            {"deadband_db": -0.1},
            {"deadband_db": float("nan")},
            {"atten_onu_threshold": 5.0},
            {"unknown_key": 1},
            {"notify_onu_problem": 1},
            "not-a-dict",
        ):
            ok, msg = sm.validate_signal_monitor_settings(bad)
            self.assertFalse(ok, f"expected invalid for {bad!r}")
            self.assertTrue(msg)

    def test_to_x100_clamps_outliers(self):
        self.assertEqual(sm._to_x100(28.456), 2846)
        self.assertEqual(sm._to_x100(-24.5), -2450)
        self.assertIsNone(sm._to_x100(999.0))
        self.assertIsNone(sm._to_x100(-500.0))
        self.assertIsNone(sm._to_x100(float("inf")))
        self.assertIsNone(sm._to_x100(None))


class SignalMonitorStorageAndIngestionTests(unittest.TestCase):
    def setUp(self):
        _temp_sqlite_db(self)

    def test_schema_has_no_phase_in_signal_history_and_without_rowid(self):
        with db_mod.db_conn() as conn:
            cols = [r["name"] for r in db_mod.fetchall(conn, "PRAGMA table_info(signal_history)")]
            self.assertNotIn("phase", cols)
            self.assertEqual(
                cols,
                ["onu_id", "ts", "sn_id", "dn_atten_x100", "up_atten_x100", "onu_rx_x100", "olt_rx_x100"],
            )
            ddl = db_mod.fetchone(
                conn, "SELECT sql FROM sqlite_master WHERE type='table' AND name='signal_history'"
            )["sql"]
            self.assertIn("WITHOUT ROWID", ddl.upper())

    def test_deadband_heartbeat_and_sn_replacement_history(self):
        cfg = sm.normalize_signal_monitor_settings({
            "enabled": True, "deadband_db": 0.5, "heartbeat_hours": 24,
            "atten_onu_threshold": 28.0, "atten_olt_threshold": 28.0,
        })
        t0 = 1_767_139_200  # 2025-12-31 00:00:00 UTC

        def snap(sn, dn, up, online=True):
            return {
                "duration_ms": 1200,
                "onus": [{
                    "port": "gpon-olt_1/1/1",
                    "onu_iface": "gpon-onu_1/1/1:1",
                    "sn": sn,
                    "is_online": online,
                    "dn_atten": dn,
                    "up_atten": up,
                    "onu_rx": -22.0,
                    "olt_rx": -24.0,
                    "olt_tx": 6.5,
                    "onu_tx": 2.5,
                }],
            }

        # 1. Initial sample -> written
        r1 = sm.ingest_olt_snapshot("OLT-1", "192.0.2.1", snap("SN_OLD", 31.0, 30.0), cfg, now_ts=t0, notify=False)
        self.assertEqual(r1["history_written"], 1)
        # 2. Small drift (<0.5 dB) -> skipped
        r2 = sm.ingest_olt_snapshot("OLT-1", "192.0.2.1", snap("SN_OLD", 31.2, 30.1), cfg, now_ts=t0 + 3600, notify=False)
        self.assertEqual(r2["history_written"], 0)
        # 3. Large drift (>=0.5 dB) -> written
        r3 = sm.ingest_olt_snapshot("OLT-1", "192.0.2.1", snap("SN_OLD", 31.8, 30.2), cfg, now_ts=t0 + 7200, notify=False)
        self.assertEqual(r3["history_written"], 1)
        # 4. Offline -> skipped, keeps previous reading on current
        r4 = sm.ingest_olt_snapshot("OLT-1", "192.0.2.1", snap("SN_OLD", None, None, online=False), cfg, now_ts=t0 + 10800, notify=False)
        self.assertEqual(r4["history_written"], 0)
        # 5. Same signal after 24h heartbeat -> written
        r5 = sm.ingest_olt_snapshot("OLT-1", "192.0.2.1", snap("SN_OLD", 31.8, 30.2), cfg, now_ts=t0 + 7200 + 86400, notify=False)
        self.assertEqual(r5["history_written"], 1)
        # 6. Modem replacement (SN changed, even with tiny delta) -> MUST write and record SN history
        r6 = sm.ingest_olt_snapshot("OLT-1", "192.0.2.1", snap("SN_NEW", 31.7, 30.1), cfg, now_ts=t0 + 7200 + 90000, notify=False)
        self.assertEqual(r6["history_written"], 1)
        self.assertEqual(r6["sn_changes"], 1)

        with db_mod.db_conn() as conn:
            hist_cnt = db_mod.fetchone(conn, "SELECT COUNT(*) AS n FROM signal_history")["n"]
            sn_rows = db_mod.fetchall(conn, "SELECT sn, first_seen_at, last_seen_at FROM signal_sn_history ORDER BY id")
        self.assertEqual(hist_cnt, 4)
        self.assertEqual([r["sn"] for r in sn_rows], ["SN_OLD", "SN_NEW"])
        self.assertGreaterEqual(sn_rows[0]["last_seen_at"], t0 + 7200 + 86400)

    def test_port_thresholds_hysteresis_and_per_direction_notifications(self):
        cfg = sm.normalize_signal_monitor_settings({
            "enabled": True,
            "atten_onu_threshold": 28.0,
            "atten_olt_threshold": 30.0,
            "port_bad_pct": 50,
            "port_min_online": 4,
            "port_recover_hysteresis": 10,
            "notify_onu_problem": True,
            "notify_onu_recovered": False,
            "notify_olt_problem": False,
            "notify_olt_recovered": True,
        })
        t0 = 1_767_139_200
        sent: list[str] = []
        emitter = Mock()

        def make_snap(dn_list, up_list):
            return {
                "duration_ms": 500,
                "onus": [
                    {
                        "port": "gpon-olt_1/1/2",
                        "onu_iface": f"gpon-onu_1/1/2:{i + 1}",
                        "sn": f"SN{i + 1}",
                        "is_online": True,
                        "dn_atten": dn_list[i],
                        "up_atten": up_list[i],
                        "onu_rx": -22.0,
                        "olt_rx": -24.0,
                        "olt_tx": 6.5,
                        "onu_tx": 2.5,
                    }
                    for i in range(len(dn_list))
                ],
            }

        with patch("incidents._send", side_effect=sent.append):
            # Only 3 online (< port_min_online=4) -> never problem
            res = sm.ingest_olt_snapshot("OLT-1", "192.0.2.1", make_snap([35, 35, 35], [35, 35, 35]),
                                         cfg, now_ts=t0, notify=True, emitter=emitter)
            self.assertEqual(res["summary_counts"]["problem_ports"], 0)
            self.assertEqual(sent, [])

            # 4 online, 2 bad ONU (50%), 2 bad OLT (50%) -> both directions enter problem; only ONU notify enabled
            res = sm.ingest_olt_snapshot("OLT-1", "192.0.2.1", make_snap([30, 30, 20, 20], [32, 32, 20, 20]),
                                         cfg, now_ts=t0 + 60, notify=True, emitter=emitter)
            self.assertEqual(res["summary_counts"]["problem_ports"], 1)
            self.assertEqual(res["summary_counts"]["onu_problem_ports"], 1)
            self.assertEqual(res["summary_counts"]["olt_problem_ports"], 1)
            self.assertEqual(len(sent), 1)
            self.assertIn("Затухание ONU", sent[0])

            # Hysteresis: 5 online, 2 bad = 40% (== recover threshold 50-10) -> stays in problem
            res = sm.ingest_olt_snapshot(
                "OLT-1", "192.0.2.1", make_snap([30, 30, 20, 20, 20], [32, 32, 20, 20, 20]),
                cfg, now_ts=t0 + 120, notify=True, emitter=emitter,
            )
            self.assertEqual(res["summary_counts"]["problem_ports"], 1)

            # Drop below recover threshold (1/5 = 20% < 40%) -> both recover; only OLT recovered notify enabled
            res = sm.ingest_olt_snapshot(
                "OLT-1", "192.0.2.1", make_snap([30, 20, 20, 20, 20], [32, 20, 20, 20, 20]),
                cfg, now_ts=t0 + 180, notify=True, emitter=emitter,
            )
            self.assertEqual(res["summary_counts"]["problem_ports"], 0)
            self.assertEqual(len(sent), 2)
            self.assertIn("Затухание OLT", sent[1])
            self.assertIn("восстановлен", sent[1])

    def test_sqlite_prune_and_mariadb_partition_helpers(self):
        now_ts = 1_767_139_200
        old_ts = now_ts - 35 * 86400
        new_ts = now_ts - 5 * 86400
        with db_mod.db_conn() as conn:
            db_mod.execute(conn, "INSERT INTO signal_history (onu_id, ts, sn_id, dn_atten_x100) VALUES (1, ?, 1, 2500)", (old_ts,))
            db_mod.execute(conn, "INSERT INTO signal_history (onu_id, ts, sn_id, dn_atten_x100) VALUES (1, ?, 1, 2600)", (old_ts + 3600,))
            db_mod.execute(conn, "INSERT INTO signal_history (onu_id, ts, sn_id, dn_atten_x100) VALUES (1, ?, 1, 2700)", (new_ts,))
        pruned = sm.prune_signal_history(30, now_ts=now_ts)
        self.assertEqual(pruned["backend"], "sqlite")
        self.assertEqual(pruned["deleted_rows"], 0)
        pruned = sm.prune_signal_history(1, now_ts=now_ts)
        self.assertEqual(pruned["deleted_rows"], 2)
        with db_mod.db_conn() as conn:
            remaining = db_mod.fetchall(conn, "SELECT ts FROM signal_history")
        self.assertEqual([r["ts"] for r in remaining], [new_ts])

        # MariaDB partition DDL & drop selection (regex-validated)
        stmts = sm._signal_mariadb_statements(now_ts=now_ts)
        hist_ddl = next(s for s in stmts if "CREATE TABLE IF NOT EXISTS signal_history" in s)
        self.assertIn("PARTITION BY RANGE (ts)", hist_ddl)
        self.assertIn("p_future VALUES LESS THAN MAXVALUE", hist_ddl)
        self.assertNotIn("phase", hist_ddl.lower())

        cutoff = now_ts - 30 * 86400
        drop = sm._mariadb_prunable_partitions([
            {"PARTITION_NAME": "p20251120", "PARTITION_DESCRIPTION": str(cutoff - 86400)},
            {"PARTITION_NAME": "p20251201", "PARTITION_DESCRIPTION": str(cutoff)},
            {"PARTITION_NAME": "p20251225", "PARTITION_DESCRIPTION": str(cutoff + 86400)},
            {"PARTITION_NAME": "p_future", "PARTITION_DESCRIPTION": "MAXVALUE"},
            {"PARTITION_NAME": "bad; DROP TABLE x", "PARTITION_DESCRIPTION": "1"},
        ], cutoff)
        self.assertEqual(drop, ["p20251120", "p20251201"])

        # ensure_mariadb_partitions reorganizes p_future
        day_base = sm._utc_day_start(now_ts)
        fake_cur = Mock()
        fake_cur.fetchall.return_value = [
            {"PARTITION_NAME": "p20251230", "PARTITION_DESCRIPTION": str(day_base)},
            {"PARTITION_NAME": "p_future", "PARTITION_DESCRIPTION": "MAXVALUE"},
        ]
        fake_conn = Mock()
        fake_conn.cursor.return_value.__enter__ = Mock(return_value=fake_cur)
        fake_conn.cursor.return_value.__exit__ = Mock(return_value=False)
        added = sm.ensure_mariadb_partitions(fake_conn, now_ts=now_ts, ahead_days=2)
        self.assertEqual(added, 3)
        executed_sql = fake_cur.execute.call_args_list[-1].args[0]
        self.assertIn("REORGANIZE PARTITION p_future INTO", executed_sql)
        self.assertIn("p_future VALUES LESS THAN MAXVALUE", executed_sql)

    def test_partition_cleanup_skips_nonempty_days(self):
        conn = MagicMock()
        cur = conn.cursor.return_value.__enter__.return_value
        cur.fetchall.return_value = [("p20260101", "100"), ("p20260102", "200"),
                                     ("p20260103", "300"), ("p_future", "MAXVALUE")]
        cur.fetchone.side_effect = [{"1": 1}, None]
        self.assertEqual(sm._drop_empty_partitions(conn, 200), ["p20260102"])
        self.assertEqual(cur.execute.call_args.args[0], "ALTER TABLE signal_history DROP PARTITION p20260102")

    def test_worker_skips_recently_polled_olts_after_restart(self):
        t0 = 1_767_139_200
        cfg = sm.normalize_signal_monitor_settings({"enabled": True, "interval_min": 120})
        sm.ingest_olt_snapshot("OLT-1", "192.0.2.1", {"duration_ms": 100, "onus": []}, cfg, now_ts=t0, notify=False)
        settings = {
            "signal_monitor": cfg,
            "olt_credentials": {"community": "pub"},
            "olts": [
                {"name": "OLT-1", "host": "192.0.2.1", "vendor": "zte"},
                {"name": "OLT-2", "host": "192.0.2.2", "vendor": "zte_c620"},
            ],
        }
        collected: list[str] = []

        def fake_collector(target):
            collected.append(target["name"])
            return {"duration_ms": 50, "onus": []}

        worker = sm.SignalMonitorWorker(collector=fake_collector)
        with patch("db.load_settings", return_value=settings), \
             patch("connection_manager.host_is_down", return_value=None):
            res = worker.run_once(now_ts=t0 + 600)
        self.assertEqual(collected, ["OLT-2"])
        self.assertEqual(res["polled"], 1)
        self.assertEqual(res["skipped"], 1)


class SignalCollectorTests(unittest.TestCase):
    def test_c300_uses_online_only_get_many_and_redetects_on_empty_phase(self):
        import snmp
        p_c300 = snmp._ZTE_PROFILES["c300"]
        p_c600 = snmp._ZTE_PROFILES["c600"]
        pidx_c300 = p_c300["encode"](1, 1, 2)
        pidx_c600 = p_c600["encode"](1, 1, 2)
        sn_bytes = b"ZTEG" + bytes.fromhex("11223344")

        class FakeSession:
            def __init__(self, mode):
                self.mode = mode
                self.get_many_calls = []
                self.walk_calls = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def getbulk(self, base):
                self.walk_calls.append(base)
                if self.mode == "c300_online":
                    if base == p_c300["phase"]:
                        yield f"{base}.{pidx_c300}.1", 3
                        yield f"{base}.{pidx_c300}.2", 6  # offline
                    elif base == p_c300["sn_port"]:
                        yield f"{base}.{pidx_c300}.1", sn_bytes
                        yield f"{base}.{pidx_c300}.2", b"ZTEG" + bytes.fromhex("55667788")
                    elif base == p_c300["olt_tx"]:
                        yield f"{base}.{(1<<28)|(1<<16)|(1<<8)|2}", 6500
                    elif base == p_c300["olt_rx"]:
                        yield f"{base}.{pidx_c300}.1", -25500
                elif self.mode == "c600":
                    if base == p_c600["phase"]:
                        yield f"{base}.{pidx_c600}.1", 4
                    elif base == p_c600["sn_port"]:
                        yield f"{base}.{pidx_c600}.1", sn_bytes
                    elif base == p_c600["olt_tx"]:
                        yield f"{base}.{pidx_c600}", 6700
                    elif base == p_c600["olt_rx"]:
                        yield f"{base}.{pidx_c600}.1", -24000
                    elif base == p_c600["onu_rx"]:
                        yield f"{base}.{pidx_c600}.1.1", 5000  # -20.0 dBm
                    elif base == p_c600["onu_tx"]:
                        yield f"{base}.{pidx_c600}.1.1", 16250  # +2.5 dBm

            async def get_many(self, oids):
                self.get_many_calls.append(list(oids))
                return {
                    f"{p_c300['onu_rx']}.{pidx_c300}.1.1": 4000,   # -22.0 dBm
                    f"{p_c300['onu_tx']}.{pidx_c300}.1.1": 16250,  # +2.5 dBm
                }

        sess = FakeSession("c300_online")
        with patch("snmp._profile", new=AsyncMock(return_value=p_c300)), \
             patch("snmp._session", side_effect=lambda *a, **k: sess):
            snap = asyncio.run(sm.collect_olt_signals_async("192.0.2.10", "pub", "zte"))
        self.assertEqual(snap["online_onus"], 1)
        self.assertEqual(snap["total_onus"], 2)
        self.assertEqual(len(sess.get_many_calls), 1)
        self.assertEqual(len(sess.get_many_calls[0]), 2)  # ONLY online ONU #1 (rx+tx)
        onu1 = next(o for o in snap["onus"] if o["onu_iface"] == "gpon-onu_1/1/2:1")
        self.assertEqual(onu1["dn_atten"], 28.5)  # 6.5 - (-22.0)
        self.assertEqual(onu1["up_atten"], 28.0)  # 2.5 - (-25.5)

        # C320 -> C620 auto re-detect on empty phase walk
        sess600 = FakeSession("c600")
        profiles = [p_c300, p_c600]
        with patch("snmp._profile", new=AsyncMock(side_effect=profiles)), \
             patch("snmp.forget_platform") as forget_m, \
             patch("snmp._session", side_effect=lambda *a, **k: sess600):
            progress = Mock()
            snap6 = asyncio.run(sm.collect_olt_signals_async("192.0.2.10", "pub", "zte", progress=progress))
        progress.assert_any_call("Rx ONU", 1, None, True)
        progress.assert_any_call("Tx ONU", 1, None, True)
        forget_m.assert_called_once_with("192.0.2.10")
        self.assertEqual(snap6["family"], "c600")
        self.assertEqual(snap6["online_onus"], 1)
        self.assertEqual(snap6["onus"][0]["dn_atten"], 26.7)


class SignalRoutesAndOxidizedVendorTests(unittest.TestCase):
    def setUp(self):
        _temp_sqlite_db(self)
        from routes.signals import signals_bp
        self.app = Flask(__name__)
        self.app.secret_key = "test"
        self.app.register_blueprint(signals_bp)
        self.client = self.app.test_client()
        with self.client.session_transaction() as sess:
            sess["user"] = "admin"
            sess["role"] = "admin"

    def test_db_backed_endpoints_and_admin_controls(self):
        cfg = sm.normalize_signal_monitor_settings({
            "enabled": True, "interval_min": 120,
            "atten_onu_threshold": 28.0, "atten_olt_threshold": 28.0,
            "port_bad_pct": 30, "port_min_online": 1,
        })
        t0 = 1_767_139_200
        sm.ingest_olt_snapshot("OLT-1", "192.0.2.1", {
            "duration_ms": 800,
            "onus": [{
                "port": "gpon-olt_1/1/1", "onu_iface": "gpon-onu_1/1/1:5",
                "sn": "SN_A", "is_online": True, "dn_atten": 31.0, "up_atten": 29.0,
                "onu_rx": -24.5, "olt_rx": -26.5, "olt_tx": 6.5, "onu_tx": 2.5,
            }],
        }, cfg, now_ts=t0, notify=False)
        sm.ingest_olt_snapshot("OLT-1", "192.0.2.1", {
            "duration_ms": 800,
            "onus": [{
                "port": "gpon-olt_1/1/1", "onu_iface": "gpon-onu_1/1/1:5",
                "sn": "SN_B", "is_online": True, "dn_atten": 22.0, "up_atten": 23.0,
                "onu_rx": -15.5, "olt_rx": -20.5, "olt_tx": 6.5, "onu_tx": 2.5,
            }],
        }, cfg, now_ts=t0 + 7200, notify=False)

        with patch("routes.signals.load_settings", return_value={"signal_monitor": cfg}):
            s = self.client.get("/api/signals/summary").get_json()
            self.assertEqual(s["counts"]["total_onus"], 1)
            self.assertEqual(s["counts"]["online_onus"], 1)

            ports = self.client.get("/api/signals/ports?only_problem=0").get_json()
            self.assertEqual(ports["total"], 1)

            onus = self.client.get("/api/signals/onus?dn_min=20&dn_max=25").get_json()
            self.assertEqual(onus["total"], 1)
            self.assertEqual(onus["items"][0]["sn_changes_count"], 1)
            self.assertEqual(self.client.get("/api/signals/onus?dn_min=30").get_json()["total"], 0)

            # Subscriber lookup & search via address_book works without SQL JOIN (avoids MariaDB collation mismatch)
            with db_mod.db_conn() as conn:
                db_mod.execute(
                    conn,
                    "INSERT INTO address_book (sn, login, address, updated_at) VALUES (?,?,?,?)",
                    ("SN_B", "user123", "Lenina 10", "2026-12-30 00:00:00"),
                )
            onus_q = self.client.get("/api/signals/onus?port=gpon-olt_1/1/1&q=user123").get_json()
            self.assertEqual(onus_q["total"], 1)
            self.assertEqual(onus_q["items"][0]["login"], "user123")
            self.assertEqual(onus_q["items"][0]["address"], "Lenina 10")
            onus_addr = self.client.get("/api/signals/onus?q=Lenina").get_json()
            self.assertEqual(onus_addr["total"], 1)
            self.assertNotIn("JOIN address_book", (ROOT / "routes" / "signals.py").read_text(encoding="utf-8"))

            # Verify server-side sort allowlist on multiple rows
            sm.ingest_olt_snapshot("OLT-2", "192.0.2.2", {
                "duration_ms": 400,
                "onus": [{
                    "port": "gpon-olt_1/1/1", "onu_iface": "gpon-onu_1/1/1:1",
                    "sn": "SN_C", "is_online": True, "dn_atten": 33.0, "up_atten": 19.0,
                    "onu_rx": -26.5, "olt_rx": -17.0, "olt_tx": 6.5, "onu_tx": 2.0,
                }],
            }, cfg, now_ts=t0 + 3600, notify=False)
            for sort_key, first_olt in (
                ("dn_desc", "OLT-2"), ("dn_asc", "OLT-1"),
                ("up_desc", "OLT-1"), ("up_asc", "OLT-2"),
                ("olt_asc", "OLT-1"), ("olt_desc", "OLT-2"),
                ("sn_asc", "OLT-1"), ("sn_desc", "OLT-2"),
                ("rx_asc", "OLT-2"), ("rx_desc", "OLT-1"),
                ("updated_asc", "OLT-2"), ("updated_desc", "OLT-1"),
                ("invalid_sql; DROP TABLE x", "OLT-2"),
            ):
                res_s = self.client.get(f"/api/signals/onus?sort={sort_key}").get_json()
                self.assertEqual(res_s["items"][0]["olt"], first_olt, sort_key)

            hist = self.client.get("/api/signals/history?olt=OLT-1&onu_iface=gpon-onu_1/1/1:5&days=0").get_json()
            self.assertEqual(len(hist["points"]), 2)
            self.assertEqual(len(hist["sn_changes"]), 1)
            self.assertEqual(hist["sn_changes"][0]["old_sn"], "SN_A")
            self.assertEqual(hist["sn_changes"][0]["new_sn"], "SN_B")
            self.assertEqual(hist["sn_changes"][0]["dn_before"], 31.0)
            self.assertEqual(hist["sn_changes"][0]["dn_after"], 22.0)

            hist_sn = self.client.get("/api/signals/history?sn=SN_A&days=0").get_json()
            self.assertEqual(len(hist_sn["points"]), 1)

        # Poll endpoint routes through RPC when service owns connections
        xhr = {"X-Requested-With": "XMLHttpRequest"}
        with patch.dict(os.environ, {"OLT_CONNECTION_OWNER": "service", "OLT_RPC_TOKEN": "t" * 40}), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.signals_poll_now", return_value={"started": True}) as rpc_poll:
            r = self.client.post("/api/signals/poll", json={"olt": "OLT-1"}, headers=xhr)
            self.assertEqual(r.status_code, 200)
            rpc_poll.assert_called_once_with("OLT-1")

        # Non-admin denied (real refresh_session checks DB role for sess["user"])
        with self.client.session_transaction() as sess:
            sess["user"] = "op"
            sess["role"] = "user"
        with patch("auth.load_users", return_value={"op": {"role": "user"}}), \
             patch("routes.signals.signal_monitor.trigger_poll") as local_poll:
            self.assertEqual(self.client.post("/api/signals/poll", json={}, headers=xhr).status_code, 403)
            self.assertEqual(self.client.post("/api/signals/prune", json={}, headers=xhr).status_code, 403)
            local_poll.assert_not_called()

    def test_oxidized_sync_updates_vendor_c320_to_c620(self):
        from routes import oxidized
        old_settings = {
            "olts": [{"name": "OLT-SWAP", "host": "192.0.2.50", "vendor": "zte", "aliases": []}],
            "oxidized": {"auto_update_ip": False, "auto_add_olts": False},
        }
        nodes = [{"name": "olt-swap", "ip": "192.0.2.50", "model": "ZTEOLT620"}]
        saved = {}

        def capture_save(key, val):
            saved[key] = val

        with patch("routes.oxidized.db_conn"), \
             patch("db.fetchall", return_value=[{"oxd_name": "olt-swap", "hostname": "OLT-SWAP", "ip": "192.0.2.50"}]), \
             patch("routes.oxidized.load_settings", return_value=old_settings), \
             patch("routes.oxidized.save_setting_key", side_effect=capture_save), \
             patch("routes.oxidized.invalidate_settings_cache"), \
             patch("routes.oxidized.flask_owns_olt_connections", return_value=True), \
             patch("connection_manager.cm.reset_olt_pool") as reset_pool:
            oxidized._sync_olts_from_nodes(nodes, {"ZTEOLT620"}, old_settings)

        self.assertEqual(saved["olts"][0]["vendor"], "zte_c620")
        reset_pool.assert_called_once_with("192.0.2.50")

    def test_rpc_events_methods_and_template_ids(self):
        from olt_rpc.events import ALLOWED_EVENTS
        from olt_rpc.server import ALLOWED_METHODS
        from olt_connection_service import build_handlers
        from types import SimpleNamespace

        self.assertIn("signal_monitor_update", ALLOWED_EVENTS)
        self.assertIn("signal_port_event", ALLOWED_EVENTS)
        for m in ("signals.configure", "signals.poll_now", "signals.status"):
            self.assertIn(m, ALLOWED_METHODS)
        self.assertEqual(set(build_handlers(SimpleNamespace())), set(ALLOWED_METHODS))

        html = (ROOT / "templates" / "index.html").read_text(encoding="utf-8")
        for el_id in (
            "sig-badge", "p-signals", "sig-summary", "sig-ports-tbody", "sig-onus-tbody",
            "sig-olts-tbody", "sig-mon-hist-card", "d-sig-hist-card", "d-sig-hist-body",
            "btn-sig-notify", "sig-notify-panel",
            "sig-n-onu-prob", "sig-n-onu-rec", "sig-n-olt-prob", "sig-n-olt-rec",
            "cfg-signals", "c-sig-enabled", "c-sig-interval", "c-sig-retention",
            "c-sig-atten-onu", "c-sig-atten-olt", "c-sig-port-pct", "c-sig-port-min-on",
        ):
            self.assertIn(f'id="{el_id}"', html)
        for removed_id in ("c-sig-n-onu-prob", "c-sig-n-onu-rec", "c-sig-n-olt-prob", "c-sig-n-olt-rec"):
            self.assertNotIn(f'id="{removed_id}"', html)
        for hook in (
            "sigSortPorts('bad_onu_cnt')",
            "sigSortPorts('bad_onu')",
            "sigSortPorts('bad_olt_cnt')",
            "sigSortPorts('bad_olt')",
            "sigSortOnus('",
            "sigSortOlts('",
        ):
            self.assertIn(hook, html)
        self.assertNotIn('id="sig-f-dn-min" placeholder="28"', html)
        self.assertNotIn('id="sig-f-up-min" placeholder="28"', html)
        js = (ROOT / "static" / "js" / "main.js").read_text(encoding="utf-8")
        self.assertIn("function _sigSyncThresholdHints(", js)

    def test_settings_api_normalizes_and_validates_signal_monitor(self):
        from routes.settings import settings_bp
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(settings_bp)
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user"] = "admin"
            sess["role"] = "admin"
        xhr = {"X-Requested-With": "XMLHttpRequest"}

        stored = {}

        def fake_load():
            return dict(stored)

        def fake_save(d):
            stored.clear()
            stored.update(d)

        with patch("routes.settings.load_settings", side_effect=fake_load), \
             patch("routes.settings.save_settings", side_effect=fake_save), \
             patch("routes.settings.invalidate_settings_cache"), \
             patch("db.load_users", return_value={"admin": {"role": "admin"}}), \
             patch("olt_service.ownership.flask_owns_olt_connections", return_value=True), \
             patch("routes.settings._apply_local_olt_runtime_settings"), \
             patch("routes.settings.signal_monitor.configure_from_settings"), \
             patch("routes.settings.recompute_port_states"):
            g = client.get("/api/settings")
            self.assertEqual(g.status_code, 200)
            self.assertEqual(g.get_json()["signal_monitor"]["interval_min"], 120)
            self.assertEqual(g.get_json()["signal_monitor"]["retention_days"], 30)

            bad = client.post("/api/settings", json={"signal_monitor": {"interval_min": 30}}, headers=xhr)
            self.assertEqual(bad.status_code, 400)

            ok = client.post(
                "/api/settings",
                json={"signal_monitor": {"enabled": True, "interval_min": 180, "atten_onu_threshold": 29.5}},
                headers=xhr,
            )
            self.assertEqual(ok.status_code, 200)
            self.assertTrue(stored["signal_monitor"]["enabled"])
            self.assertEqual(stored["signal_monitor"]["interval_min"], 180)
            self.assertEqual(stored["signal_monitor"]["atten_onu_threshold"], 29.5)
            self.assertEqual(stored["signal_monitor"]["retention_days"], 30)

        with patch.dict(os.environ, {"OLT_CONNECTION_OWNER": "service", "OLT_RPC_TOKEN": "t" * 40}), \
             patch("routes.settings.load_settings", side_effect=fake_load), \
             patch("routes.settings.save_settings", side_effect=fake_save), \
             patch("routes.settings.invalidate_settings_cache"), \
             patch("db.load_users", return_value={"admin": {"role": "admin"}}), \
             patch("routes.settings.recompute_port_states"), \
             patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.signals_configure", return_value={"enabled": True}) as sig_rpc:
            r = client.post(
                "/api/settings",
                json={"signal_monitor": {"interval_min": 240}},
                headers=xhr,
            )
            self.assertEqual(r.status_code, 200)
            sig_rpc.assert_called_once_with()


class SignalMissingPowerAndRaceTests(unittest.TestCase):
    def setUp(self):
        _temp_sqlite_db(self)

    def test_collect_rechecks_phase_when_online_onu_loses_power(self):
        from snmp import _ZTE_PROFILES
        p_c300 = _ZTE_PROFILES["c300"]
        pidx = p_c300["encode"](1, 1, 5)

        class FakeSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def getbulk(self, base):
                if base == p_c300["phase"]:
                    yield f"{base}.{pidx}.1", 3  # went offline mid-poll
                    yield f"{base}.{pidx}.2", 3  # stays online without DDM
                elif base == p_c300["sn_port"]:
                    yield f"{base}.{pidx}.1", b"ZTEG" + bytes.fromhex("00000001")
                    yield f"{base}.{pidx}.2", b"ZTEG" + bytes.fromhex("00000002")
                elif base == p_c300["olt_tx"]:
                    yield f"{base}.{(1<<28)|(1<<16)|(1<<8)|5}", 6500
                elif base == p_c300["olt_rx"]:
                    yield f"{base}.{pidx}.1", -24950
                    yield f"{base}.{pidx}.2", -21050

            async def get_many(self, oids):
                if any(oid.startswith(p_c300["phase"] + ".") for oid in oids):
                    return {
                        f"{p_c300['phase']}.{pidx}.1": 4,  # DyingGasp
                        f"{p_c300['phase']}.{pidx}.2": 3,  # working
                    }
                return {oid: 65535 for oid in oids}

        sess = FakeSession()
        with patch("snmp._profile", new=AsyncMock(return_value=p_c300)), \
             patch("snmp._session", side_effect=lambda *a, **k: sess):
            snap = asyncio.run(sm.collect_olt_signals_async("192.0.2.20", "pub", "zte"))

        self.assertEqual(snap["online_onus"], 1)
        by_iface = {o["onu_iface"]: o for o in snap["onus"]}
        self.assertFalse(by_iface["gpon-onu_1/1/5:1"]["is_online"])
        self.assertTrue(by_iface["gpon-onu_1/1/5:2"]["is_online"])

    def test_ingest_preserves_same_sn_and_clears_new_sn_without_empty_history(self):
        cfg = sm.normalize_signal_monitor_settings({"enabled": True, "deadband_db": 0.5})
        t0 = 1_767_100_000

        def snap(sn, dn, up, onu_rx, olt_rx):
            return {
                "onus": [{
                    "port": "gpon-olt_1/2/5",
                    "onu_iface": "gpon-onu_1/2/5:29",
                    "sn": sn,
                    "is_online": True,
                    "dn_atten": dn,
                    "up_atten": up,
                    "onu_rx": onu_rx,
                    "olt_rx": olt_rx,
                    "olt_tx": 6.53,
                    "onu_tx": 1.92 if dn is not None else None,
                }],
                "total_onus": 1,
                "online_onus": 1,
                "duration_ms": 10,
            }

        r1 = sm.ingest_olt_snapshot("OLT-1", "192.0.2.1", snap("SN_OLD", 29.79, 26.79, -23.28, -24.87), cfg, now_ts=t0, notify=False)
        self.assertEqual(r1["history_written"], 1)

        # Same SN returns online with NULL attenuation (transient DDM miss): keep previous reading, no empty history.
        r2 = sm.ingest_olt_snapshot("OLT-1", "192.0.2.1", snap("SN_OLD", None, None, None, -24.95), cfg, now_ts=t0 + 7200, notify=False)
        self.assertEqual(r2["history_written"], 0)
        with db_mod.db_conn() as conn:
            cur = db_mod.fetchone(conn, "SELECT dn_atten_x100, up_atten_x100, onu_rx_x100, olt_rx_x100 FROM signal_onu_current WHERE onu_iface='gpon-onu_1/2/5:29'")
        self.assertEqual((cur["dn_atten_x100"], cur["up_atten_x100"], cur["onu_rx_x100"], cur["olt_rx_x100"]), (2979, 2679, -2328, -2495))

        # Different SN with NULL attenuation: do NOT carry over old modem values, no empty history.
        r3 = sm.ingest_olt_snapshot("OLT-1", "192.0.2.1", snap("SN_NEW", None, None, None, -21.05), cfg, now_ts=t0 + 14400, notify=False)
        self.assertEqual(r3["history_written"], 0)
        with db_mod.db_conn() as conn:
            cur2 = db_mod.fetchone(conn, "SELECT dn_atten_x100, up_atten_x100, onu_rx_x100, olt_rx_x100 FROM signal_onu_current WHERE onu_iface='gpon-onu_1/2/5:29'")
            hist_cnt = db_mod.fetchone(conn, "SELECT COUNT(*) AS n FROM signal_history")["n"]
        self.assertEqual((cur2["dn_atten_x100"], cur2["up_atten_x100"], cur2["onu_rx_x100"], cur2["olt_rx_x100"]), (None, None, None, -2105))
        self.assertEqual(hist_cnt, 1)

    def test_history_api_filters_empty_attenuation_points(self):
        from routes.signals import signals_bp
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(signals_bp)
        client = app.test_client()
        with client.session_transaction() as sess:
            sess["user"] = "admin"
            sess["role"] = "admin"

        now_ts = int(time.time())
        with db_mod.db_conn() as conn:
            sn_id = int(db_mod.execute(conn, "INSERT INTO signal_sn (sn) VALUES ('SN_TEST')"))
            onu_id = int(db_mod.execute(
                conn,
                "INSERT INTO signal_onu_current (olt, port, onu_iface, sn_id, sn, is_online, updated_at) "
                "VALUES ('OLT-1', 'gpon-olt_1/2/5', 'gpon-onu_1/2/5:29', ?, 'SN_TEST', 1, ?)",
                (sn_id, now_ts),
            ))
            db_mod.execute(
                conn,
                "INSERT INTO signal_history (onu_id, ts, sn_id, dn_atten_x100, up_atten_x100, onu_rx_x100, olt_rx_x100) "
                "VALUES (?, ?, ?, 2979, 2679, -2328, -2487)",
                (onu_id, now_ts - 7200, sn_id),
            )
            db_mod.execute(
                conn,
                "INSERT INTO signal_history (onu_id, ts, sn_id, dn_atten_x100, up_atten_x100, onu_rx_x100, olt_rx_x100) "
                "VALUES (?, ?, ?, NULL, NULL, NULL, -2495)",
                (onu_id, now_ts - 1800, sn_id),
            )

        with patch("db.load_users", return_value={"admin": {"role": "admin"}}):
            resp = client.get("/api/signals/history?olt=OLT-1&onu_iface=gpon-onu_1/2/5:29&days=7")
        self.assertEqual(resp.status_code, 200)
        pts = resp.get_json()["points"]
        self.assertEqual(len(pts), 1)
        self.assertEqual(pts[0]["dn_atten"], 29.79)


class SignalReviewTests(unittest.TestCase):
    def setUp(self):
        _temp_sqlite_db(self)
        from routes.signals import signals_bp
        from routes.migrations import mig_bp
        app = Flask(__name__)
        app.secret_key = "test"
        app.register_blueprint(signals_bp)
        app.register_blueprint(mig_bp)
        self.client = app.test_client()
        with self.client.session_transaction() as sess:
            sess.update(user="admin", role="admin")
        self.cfg = sm.normalize_signal_monitor_settings({"enabled": True, "port_min_online": 1})
        self.target = {"name": "A", "host": "192.0.2.1", "community": "test", "vendor": "zte"}

    def get(self, path):
        response = self.client.get("/api/" + path)
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    @staticmethod
    def onu(port=1, sn="SN1", online=True, dn=33.0):
        return {"port": f"gpon-olt_1/1/{port}", "onu_iface": f"gpon-onu_1/1/{port}:1",
                "sn": sn, "is_online": online, "dn_atten": dn, "olt_rx": -23.5}

    def ingest(self, ts, *rows, olt="A"):
        return sm.ingest_olt_snapshot(olt, self.target["host"], {"onus": list(rows)}, self.cfg,
                                      now_ts=ts, notify=False, emitter=Mock())

    def test_thirty_measurement_days_survive_forty_days_offline_then_roll_forward(self):
        start = 1_767_139_200
        day = 86400
        for i in range(30):
            self.ingest(start + i * day, self.onu(dn=22))
            self.ingest(start + i * day + 3600, self.onu(dn=23))
        for i in range(30, 70):
            self.ingest(start + i * day, self.onu(online=False))
        self.assertEqual(sm.prune_signal_history(30, now_ts=start + 70 * day)["deleted_rows"], 0)
        path = "signals/history?sn=SN1&period=measured&days=30"
        before = self.get(path)
        self.assertEqual(len(before["points"]), 60)
        self.assertEqual(before["current"]["is_online"], 0)
        self.assertEqual(before["current"]["dn_at"], start + 29 * day + 3600)
        for i in range(1, 31):
            self.ingest(start + (69 + i) * day, self.onu(dn=23))
            if i in (1, 10, 30):
                points = self.get("signals/history?sn=SN1&days=0")["points"]
                self.assertEqual(points, self.get(path)["points"])
                self.assertEqual(points[:2 * (30-i)], before["points"][2*i:])
                self.assertEqual([p["ts"] for p in points[-i:]],
                                 [start + n * day for n in range(70, 70+i)])
                self.assertEqual(len(points), 60 - i)

    def test_measurement_days_follow_sn_on_move_and_do_not_mix_unknown_devices(self):
        self.cfg.update(retention_days=2, deadband_db=0)
        day = 86400
        self.ingest(day-1, self.onu(), self.onu(2, ""), self.onu(3, ""))
        self.ingest(day, self.onu(), self.onu(2, ""))
        self.ingest(day+1, self.onu(), self.onu(2, ""))
        self.ingest(day*50, self.onu(sn="NEW"), self.onu(2, ""), self.onu(3, "", dn=None))
        self.ingest(day*51, self.onu(), olt="B")
        def times(query):
            return [p["ts"] for p in self.get("signals/history?days=0&" + query)["points"]]
        self.assertEqual(times("sn=SN1"), [day, day+1, day*51])
        self.assertEqual(times("sn=NEW"), [day*50])
        self.assertEqual(times("olt=A&onu_iface=gpon-onu_1/1/2:1"), [day, day+1, day*50])
        self.assertEqual(times("olt=A&onu_iface=gpon-onu_1/1/3:1"), [day-1])
        response = self.client.post("/api/signals/prune", json={"retention_days": 1},
                                    headers={"X-Requested-With": "XMLHttpRequest"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["deleted_rows"], 4)
        self.assertEqual(times("sn=SN1"), [day*51])
        self.assertEqual(times("sn=NEW"), [day*50])
        self.assertEqual(times("olt=A&onu_iface=gpon-onu_1/1/3:1"), [day-1])

    def test_bad_phase_preserves_problem_and_schedules_retry(self):
        import snmp
        self.ingest(10000, self.onu())
        worker = sm.SignalMonitorWorker()
        worker._last_prune_ts = 10000
        settings = {"olts": [self.target], "signal_monitor": self.cfg}
        with (patch("db.load_settings", return_value=settings),
              patch("routes.signals.load_settings", return_value=settings),
              patch("routes.signals.time", Mock(time=Mock(return_value=18000))),
              patch("connection_manager.host_is_down", return_value=False),
              patch("snmp._profile", AsyncMock(return_value=snmp._ZTE_PROFILES["c300"])),
              patch.object(sm, "_snmp_walk", AsyncMock(return_value={})) as walk):
            self.assertEqual(worker.run_once(now_ts=18000)["errors"], 1)
            self.assertEqual(walk.await_count, 2)
            summary = self.get("signals/summary")
            self.assertEqual(summary["counts"]["problem_ports"], 1)
            self.assertEqual(summary["counts"]["online_onus"], 1)
            self.assertEqual(summary["olts"][0]["last_ok_at"], 10000)
            self.assertEqual(summary["last_poll_at"], 18000)
            self.assertEqual(summary["next_poll_at"], 18900)
            self.assertEqual(worker.run_once(now_ts=18899)["skipped"], 1)

    def test_timeout_budget(self):
        import snmp
        session = AsyncMock()
        session.__aenter__.return_value = session
        profile = snmp._ZTE_PROFILES["c300"]
        items = [(str(i), 1, 1, 1, i) for i in range(1, 17)]
        session.get_many.side_effect = [TimeoutError] * 3 + [{}] * 6
        with patch("snmp._session", return_value=session):
            asyncio.run(sm._c300_get_many_onu_power("192.0.2.1", "test", profile, items))
            self.assertEqual([len(c.args[0]) for c in session.get_many.await_args_list],
                             [32, 8, 2, 2, 2, 2, 8, 8, 8])
            session.get_many.side_effect = TimeoutError
            with self.assertRaisesRegex(RuntimeError, "нет ответов"):
                asyncio.run(sm._c300_get_many_onu_power("192.0.2.1", "test", profile, items[:1]))

        async def stall(*args, **kwargs):
            kwargs["progress"]("OMCI", 16, 200, True)
            await asyncio.Event().wait()

        for limit, error in (("_OLT_POLL_TIMEOUT", "лимит опроса"), ("_IDLE_TIMEOUT", "нет прогресса")):
            with (patch.object(sm, limit, 0.01), patch.object(sm, "collect_olt_signals_async", stall),
                  self.assertRaisesRegex(TimeoutError, error)):
                sm.SignalMonitorWorker()._run_collector(self.target)

    def test_slow_omci_with_progress_can_exceed_five_minutes(self):
        import snmp
        profile = snmp._ZTE_PROFILES["c300"]
        clock = [time.monotonic()]
        worker = sm.SignalMonitorWorker()
        worker._progress["A"] = dict(state="running", start=clock[0])
        samples = []

        async def walk(base):
            if base == profile["phase"]:
                for port in range(32):
                    index = profile["encode"](1, 1 + port // 16, 1 + port % 16)
                    for onu in range(1, 126):
                        yield f"{base}.{index}.{onu}", 3

        async def read(oids):
            samples.append(worker.status()["progress"]["A"])
            clock[0] += 2
            await asyncio.sleep(0)
            return {oid: 65535 for oid in oids}

        session = AsyncMock()
        session.__aenter__.return_value = session
        session.getbulk = walk
        session.get_many.side_effect = read
        with (patch("snmp._profile", AsyncMock(return_value=profile)), patch("snmp._session", return_value=session),
              patch("time.monotonic", side_effect=lambda: clock[0])):
            result = worker._run_collector(self.target)
        self.assertEqual((len(samples), result["online_onus"], result["duration_ms"]), (250, 4000, 500000))
        self.assertEqual((samples[-1]["processed"], samples[-1]["total"]), (3984, 4000))
        self.assertEqual(worker.status()["progress"]["A"]["processed"], 4000)

    def test_live_status_is_owner_only(self):
        from olt_rpc.adapter import OltRpcUnavailable
        with (patch.dict(os.environ, {"OLT_RPC_TOKEN": "x" * 32}),
              patch("routes.signals.olt_rpc_route_enabled", return_value=True),
              patch("olt_rpc.adapter.OltReadOnlyRpcAdapter.signals_status", return_value={"done": 5}) as rpc,
              patch.object(sm.signal_monitor, "status") as local):
            self.assertEqual(self.get("signals/status"), {"done": 5})
            rpc.side_effect = OltRpcUnavailable("private")
            self.assertEqual(self.client.get("/api/signals/status").status_code, 503)
            self.get("signals/summary")
            local.assert_not_called()

    def test_event_lifecycle_coverage_and_filters(self):
        def sample(ts, dn, up=20):
            rows = [dict(self.onu(sn=f"SN{i}", dn=v), onu_iface=f"gpon-onu_1/1/1:{i}", up_atten=up)
                    for i, v in enumerate(dn, 1)]
            return self.ingest(ts, *rows)["transitions"]

        first = sample(100, [35, 35, 20, 20], 34)
        self.assertEqual(len(first), 2)
        event_id = next(e["event_id"] for e in first if e["direction"] == "onu")
        self.assertEqual(self.ingest(110, self.onu(online=False))["transitions"], [])
        self.assertEqual(self.get("signals/events?status=insufficient")["total"], 2)
        self.assertEqual(sample(120, [35, 35, 35, 20], 34), [])
        second = sample(130, [20, 20, 20, None])
        self.assertEqual([t["direction"] for t in second], ["olt"])
        port = self.get("signals/ports")["ports"][0]
        self.assertEqual((port["onu_measured"], port["olt_measured"]), (3, 4))
        self.assertEqual((port["onu_problem"], port["onu_insufficient"], port["onu_problem_since"]), (1, 1, 100))
        self.assertEqual(sample(140, [20] * 4 + [None])[0]["event_id"], event_id)
        event = self.get(f"signals/events?event_id={event_id}")["items"][0]
        self.assertEqual((event["start_pct"], event["peak_pct"], event["last_pct"]), (50, 75, 0))
        self.assertEqual((event["duration_sec"], event["recovered_at"], event["status"]), (40, 140, "recovered"))
        self.assertNotEqual(sample(150, [34])[0]["event_id"], event_id)
        history = self.get("signals/events?olt=A&port=1/1/1&direction=onu&from_ts=139&to_ts=145")
        self.assertEqual([e["id"] for e in history["items"]], [event_id])
        self.assertEqual(self.get("signals/events?per_page=1&page=2&sort=duration")["items"][0]["id"], event_id)
        self.assertEqual(self.client.get("/api/signals/events?sort=bad").status_code, 400)
        sm.prune_events(1, now_ts=86400 + 145)
        self.assertEqual(self.get("signals/events")["total"], 1)

    def test_failed_snapshot_rolls_back_recovery(self):
        self.ingest(100, self.onu())
        write = db_mod.executemany

        def fail_port_save(conn, sql, rows):
            if "INSERT INTO signal_port_state" in sql:
                raise RuntimeError("port insert")
            return write(conn, sql, rows)

        with patch("db.executemany", fail_port_save), self.assertRaisesRegex(RuntimeError, "port insert"):
            self.ingest(200, self.onu(dn=20))
        self.assertEqual(self.get("signals/events")["items"][0]["status"], "active")
        self.assertEqual(self.get("signals/ports")["ports"][0]["updated_at"], 100)
        self.assertEqual(self.get("signals/onus")["items"][0]["dn_atten"], 33)

    def test_online_guard_and_import(self):
        self.assertFalse(self.cfg["recover_online_guard"])
        self.cfg["recover_online_guard"] = True
        rows = [dict(self.onu(sn=f"S{i}"), onu_iface=f"gpon-onu_1/1/1:{i}") for i in range(1, 11)]
        self.ingest(100, *rows)
        self.ingest(105, *rows)
        with db_mod.db_conn() as conn:
            db_mod.execute(conn, "DELETE FROM signal_port_events")
        sm.ensure_signal_tables()
        sm.ensure_signal_tables()
        imported = self.get("signals/events")
        self.assertEqual(imported["total"], 1)
        event = imported["items"][0]
        self.assertEqual((event["started_at"], event["imported"], event["threshold_db"]), (100, 1, None))
        good = [dict(r, dn_atten=20) for r in rows]
        self.assertEqual(self.ingest(110, *good[:6])["transitions"], [])
        self.assertEqual(self.get("signals/events")["items"][0]["status"], "insufficient")
        self.assertEqual(self.ingest(120, *good[:7])["transitions"][0]["event"], "recovered")

    def test_numeric_onu_order_across_pages(self):
        names = ["1/1/1:1", "1/1/1:2", "1/1/1:10", "1/1/1:101", "1/1/2:1",
                 "1/1/10:1", "1/2/1:1", "1/10/1:1", "2/1/1:1", "10/1/1:1"]
        rows = [dict(self.onu(sn=f"SN{i}"), port="gpon-olt_" + name.split(":")[0],
                     onu_iface="gpon-onu_" + name) for i, name in enumerate(names)]
        self.ingest(100, *reversed(rows))
        self.ingest(101, rows[1], olt="B")
        for key in ("onu_asc", "onu_desc", "olt_asc", "olt_desc"):
            expected = names if key.endswith("asc") else names[::-1]
            actual = []
            for page in range(1, 5):
                data = self.get(f"signals/onus?olt=A&sort={key}&per_page=3&page={page}")
                actual.extend(r["onu_iface"].split("_")[1] for r in data["items"])
            self.assertEqual(actual, expected, key)
        mixed = self.get("signals/onus?sort=onu_asc&per_page=4")["items"]
        self.assertEqual([(r["olt"], r["onu_iface"].split("_")[1]) for r in mixed],
                         [("A", names[0]), ("A", names[1]), ("B", names[1]), ("A", names[2])])

    def test_port_and_large_address_search(self):
        self.ingest(100, self.onu(), self.onu(10, "SN2"), self.onu(16, "SN3"))
        with db_mod.db_conn() as conn:
            db_mod.executemany(conn, "INSERT INTO address_book (sn,address,updated_at) VALUES (?,?,?)",
                               [(f"X{i}", "Main", "2026-01-01") for i in range(501)]
                               + [("SN1", "Main", "2026-01-01")])
        for port in ("1/1/1", "gpon-olt_1/1/1", "gpon_olt-1/1/1"):
            self.assertEqual(self.get("signals/onus?port=" + port)["total"], 1)
        self.assertEqual(self.get("signals/onus?port=1/1/")["total"], 3)
        self.assertEqual(self.get("signals/onus?q=Main")["total"], 1)

    def test_last_measurement_offline_move_and_replacement(self):
        self.ingest(100, self.onu())
        self.ingest(200, self.onu(dn=None))
        data = self.get("signals/onus")["items"][0]
        self.assertEqual((data["dn_at"], data["dn_atten"], data["olt_rx_at"]), (100, 33, 200))
        counts = self.get("signals/summary")["counts"]
        self.assertEqual((counts["problem_ports"], counts["bad_onu_onus"]), (1, 0))
        self.ingest(300, self.onu(), olt="B")
        self.assertTrue(self.get("signals/history?sn=SN1")["duplicate_online"])
        self.ingest(400, self.onu(online=False))
        moved = self.get("signals/history?sn=SN1")
        self.assertEqual(moved["current"]["olt"], "B")
        self.assertFalse(moved["duplicate_online"])
        old = self.get("signals/onus?olt=A&online_only=0")["items"][0]
        self.assertEqual((old["dn_atten"], old["dn_at"]), (33, 100))
        self.ingest(500, self.onu(sn="SN2", dn=None))
        new = self.get("signals/onus?olt=A")["items"][0]
        self.assertEqual((new["id"], new["dn_at"], new["dn_atten"]), (old["id"], 0, None))

    def test_reverse_includes_replacements_and_multi_delete(self):
        with db_mod.db_conn() as conn:
            db_mod.executemany(conn, "INSERT INTO registrations(timestamp,sn,olt,onu_iface) VALUES (?,?,?,?)",
                               [("2026-01-01", f"SN{i}", "A", f"gpon-onu_1/1/1:{i}") for i in (1, 2, 3)])
            db_mod.executemany(conn, "INSERT INTO audit_log(timestamp,username,action,olt,detail) VALUES (?,?,?,?,?)", [
                ("2026-01-02", "op", "reg_onu", "A", "port=gpon-onu_1/1/1:1 replaced=SN1"),
                ("2026-01-02", "op", "delete_onu", "A", "port=gpon-olt_1/1/1 sns=2:SN2,3:SN3")])
        results = self.get("migrations/reverse?olt=A&port=gpon-olt_1/1/1")["results"]
        self.assertEqual({r["sn"]: r["last_event"] for r in results},
                         {"SN1": "replaced", "SN2": "deleted", "SN3": "deleted"})
        for r in results:
            self.assertEqual(self.get("migrations/locate?sn=" + r["sn"])["event_type"], r["last_event"])


if __name__ == "__main__":
    unittest.main()
