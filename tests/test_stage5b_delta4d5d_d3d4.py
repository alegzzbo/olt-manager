import asyncio
import contextlib
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class _DbShim:
    def __init__(self, path):
        self.path = path

    @contextlib.contextmanager
    def db_conn(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def db_type():
        return "sqlite"

    @staticmethod
    def fetchone(conn, sql, params=()):
        row = conn.execute(sql, params).fetchone()
        return dict(row) if row else None


class CrashRestartAcceptanceTests(unittest.TestCase):
    def test_owner_lock_is_released_after_abrupt_process_exit(self):
        from olt_connection_service_lock import OwnershipLock

        with tempfile.TemporaryDirectory() as td:
            lock_path = str(Path(td) / "owner.lock")
            code = textwrap.dedent("""
                import sys, time
                from olt_connection_service_lock import OwnershipLock
                lock = OwnershipLock(sys.argv[1])
                lock.acquire()
                print("READY", flush=True)
                time.sleep(60)
            """)
            env = dict(os.environ)
            env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
            proc = subprocess.Popen(
                [sys.executable, "-c", code, lock_path],
                cwd=str(ROOT), env=env, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True,
            )
            try:
                self.assertEqual(proc.stdout.readline().strip(), "READY")
                contender = OwnershipLock(lock_path)
                with self.assertRaises(RuntimeError):
                    contender.acquire()
                proc.kill()
                proc.wait(timeout=5)

                # flock is kernel-owned: SIGKILL closes the fd and releases it.
                recovered = OwnershipLock(lock_path)
                recovered.acquire()
                recovered.release()
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_restart_marks_running_write_uncertain_and_never_replays(self):
        tmp = tempfile.TemporaryDirectory()
        shim = _DbShim(str(Path(tmp.name) / "journal.sqlite"))
        db_module = types.ModuleType("db")
        db_module.db_conn = shim.db_conn
        db_module.db_type = shim.db_type
        db_module.fetchone = shim.fetchone
        db_module.execute = lambda conn, sql, params=(): conn.execute(sql, params).lastrowid

        try:
            with patch.dict(sys.modules, {"db": db_module}):
                from olt_operation_journal import OperationJournal
                from olt_rpc_operations import OperationLedger

                journal_before_crash = OperationJournal()
                payload = {"serial": "ABC123", "target": "gpon-olt_1/1/1"}
                import hashlib
                fingerprint = hashlib.sha256(json.dumps(
                    payload, sort_keys=True, ensure_ascii=False,
                    separators=(",", ":")
                ).encode()).hexdigest()
                journal_before_crash.claim(
                    "restart-op-0001", fingerprint, "register",
                    {"olt": "OLT-A", "target": payload["target"]}
                )

                # A new service process initializes the same durable journal.
                journal_after_restart = OperationJournal()
                self.assertEqual(journal_after_restart.mark_interrupted(), 1)
                row = journal_after_restart.get("restart-op-0001")
                self.assertEqual(row["state"], "uncertain")
                self.assertEqual(row["result"]["state"], "uncertain")

                calls = []
                async def must_never_run():
                    calls.append("replayed")
                    raise AssertionError("uncertain write must not replay")

                async def verify():
                    ledger = OperationLedger(journal=journal_after_restart)
                    result = await ledger.execute(
                        "restart-op-0001", payload, must_never_run,
                        operation_type="register",
                        metadata={"olt": "OLT-A", "target": payload["target"]},
                    )
                    return result

                result = asyncio.run(verify())
                self.assertEqual(result["state"], "uncertain")
                self.assertEqual(calls, [])
        finally:
            tmp.cleanup()

    def test_new_bridge_consumer_reclaims_previous_consumers_pending_event(self):
        from olt_event_bridge import EventBridge

        class PendingRedis:
            def __init__(self):
                self.pending = [(
                    "44-0",
                    {"event": "incident_new", "data": '{"id":44}', "room": "operators"},
                )]
                self.claimed_by = None
                self.acked = []

            def xautoclaim(self, stream, group, consumer, **kwargs):
                self.claimed_by = consumer
                rows, self.pending = self.pending, []
                return ["0-0", rows, []]

            def pipeline(self, transaction=True):
                outer = self
                class Pipe:
                    def xack(self, *args):
                        outer.acked.append(("xack", args)); return self
                    def xdel(self, *args):
                        outer.acked.append(("xdel", args)); return self
                    def execute(self):
                        return [1, 1]
                return Pipe()

        redis = PendingRedis()
        sio = Mock()
        restarted = EventBridge(redis, sio, consumer="consumer-after-restart")
        claimed = restarted._claim_pending()
        self.assertEqual([row[0] for row in claimed], ["44-0"])
        self.assertEqual(redis.claimed_by, "consumer-after-restart")
        self.assertTrue(restarted.process(*claimed[0]))
        sio.emit.assert_called_once_with(
            "incident_new", {"id": 44, "_relay_event_id": "44-0"},
            to="operators",
        )
        self.assertEqual([row[0] for row in redis.acked], ["xack", "xdel"])

    def test_connection_service_systemd_policy_supports_restart_and_drain(self):
        unit = (ROOT / "deploy" / "olt-connection.service.example").read_text()
        self.assertIn("ExecStart=/home/alegzz/olt-man/venv/bin/python -m olt_connection_service", unit)
        self.assertIn("Restart=on-failure", unit)
        self.assertIn("RuntimeDirectory=olt-connection", unit)
        self.assertIn("RuntimeDirectoryMode=0750", unit)
        self.assertIn("TimeoutStopSec=210", unit)
        self.assertIn("KillSignal=SIGTERM", unit)
        self.assertIn("KillMode=control-group", unit)

    def test_service_acquires_exclusive_lock_before_marking_journal_and_listening(self):
        source = (ROOT / "olt_connection_service.py").read_text()
        acquire = source.index("ownership.acquire()")
        mark = source.index("journal.mark_interrupted")
        listen = source.index("await server.start()")
        self.assertLess(acquire, mark)
        self.assertLess(mark, listen)


if __name__ == "__main__":
    unittest.main()
