import contextlib
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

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


class Stage5BDelta2BTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        shim = _DbShim(str(Path(self.tmp.name) / "journal.sqlite"))
        self.db_module = types.ModuleType("db")
        self.db_module.db_conn = shim.db_conn
        self.db_module.db_type = shim.db_type
        self.db_module.fetchone = shim.fetchone
        self.db_module.execute = lambda conn, sql, params=(): conn.execute(sql, params).lastrowid
        self.patch_db = patch.dict(sys.modules, {"db": self.db_module})
        self.patch_db.start()
        from olt_operation_journal import OperationJournal
        self.journal = OperationJournal()

    def tearDown(self):
        self.patch_db.stop()
        self.tmp.cleanup()

    def test_journal_persists_completed_result_across_instances(self):
        row = self.journal.claim("register-op-0001", "a" * 64, "register",
                                 {"olt": "OLT-A", "target": "gpon-olt_1/1/1", "actor": "op"})
        self.assertTrue(row["_created"])
        self.journal.finish("register-op-0001", "a" * 64,
                            {"state": "completed", "ok": True, "output": "secret transcript"})
        from olt_operation_journal import OperationJournal
        again = OperationJournal().get("register-op-0001")
        self.assertEqual(again["state"], "completed")
        self.assertTrue(again["result"]["ok"])
        self.assertNotIn("output", again["result"])

    def test_reused_id_with_different_fingerprint_is_detectable(self):
        self.journal.claim("register-op-0002", "a" * 64, "register", {"olt": "OLT-A"})
        again = self.journal.claim("register-op-0002", "b" * 64, "register", {"olt": "OLT-A"})
        self.assertFalse(again["_created"])
        self.assertNotEqual(again["fingerprint"], "b" * 64)

    def test_interrupted_operation_is_marked_uncertain_and_not_replayed(self):
        self.journal.claim("register-op-0003", "c" * 64, "register", {"olt": "OLT-A"})
        self.journal.mark_interrupted()
        row = self.journal.get("register-op-0003")
        self.assertEqual(row["state"], "uncertain")
        self.assertEqual(row["result"]["state"], "uncertain")


    def test_persistent_ledger_deduplicates_after_new_ledger_instance(self):
        import asyncio
        from olt_rpc_operations import OperationLedger
        calls = []
        async def callback():
            calls.append(1)
            return {"ok": True}
        async def run():
            first = OperationLedger(journal=self.journal)
            result1 = await first.execute("register-op-0004", {"sn": "ABC"}, callback,
                                          operation_type="register", metadata={"olt": "OLT-A"})
            second = OperationLedger(journal=self.journal)
            async def must_not_run():
                raise AssertionError("durable duplicate must not execute")
            result2 = await second.execute("register-op-0004", {"sn": "ABC"}, must_not_run,
                                           operation_type="register", metadata={"olt": "OLT-A"})
            self.assertEqual(result1["state"], "completed")
            self.assertTrue(result2["deduplicated"])
            self.assertEqual(len(calls), 1)
        asyncio.run(run())

    def test_persistent_ledger_never_replays_interrupted_operation(self):
        import asyncio
        from olt_rpc_operations import OperationLedger
        async def run():
            import hashlib, json
            payload = {"id": 2}
            fingerprint = hashlib.sha256(json.dumps(
                payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")).hexdigest()
            self.journal.claim("delete-op-0002", fingerprint, "delete", {"olt": "OLT-A"})
            self.journal.mark_interrupted()
            ledger = OperationLedger(journal=self.journal)
            async def must_not_run():
                raise AssertionError("interrupted write must never replay")
            result = await ledger.execute("delete-op-0002", payload, must_not_run,
                                          operation_type="delete")
            self.assertEqual(result["state"], "uncertain")
        asyncio.run(run())

    def test_journal_stores_metadata_without_credentials(self):
        self.journal.claim("delete-op-0001", "d" * 64, "delete",
                           {"olt": "OLT-A", "target": "gpon-olt_1/1/1", "actor": "op",
                            "password": "do-not-store"})
        row = self.journal.get("delete-op-0001")
        self.assertEqual(row["olt"], "OLT-A")
        self.assertNotIn("password", row)


if __name__ == "__main__":
    unittest.main()
