import asyncio
import unittest
from unittest.mock import patch

from olt_rpc_operations import OperationLedger, OperationConflict, delete_onu, _validate_register


class Stage5BDelta2ATests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_rejects_bad_port_and_invalid_ids(self):
        ledger = OperationLedger()
        base = {"operation_id": "delete-op-0001", "user": "operator",
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1", "onu_nums": [1]}
        with self.assertRaises(ValueError):
            await delete_onu({**base, "olt_port": "gpon-olt_1/1/1\nwrite"}, ledger)
        with self.assertRaises(ValueError):
            await delete_onu({**base, "onu_nums": [0]}, ledger)
        with self.assertRaises(ValueError):
            await delete_onu({**base, "onu_nums": [1, 1]}, ledger)

    async def test_delete_rejects_clear_all_by_contract(self):
        ledger = OperationLedger()
        with self.assertRaises(ValueError):
            await delete_onu({"operation_id": "delete-op-0002", "user": "operator",
                              "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
                              "onu_nums": []}, ledger)

    async def test_ledger_deduplicates_same_operation(self):
        ledger = OperationLedger()
        calls = []
        async def callback():
            calls.append(1)
            return {"ok": True}
        first = await ledger.execute("operation-0001", {"a": 1}, callback)
        second = await ledger.execute("operation-0001", {"a": 1}, callback)
        self.assertFalse(first["deduplicated"])
        self.assertTrue(second["deduplicated"])
        self.assertEqual(len(calls), 1)

    async def test_ledger_rejects_reuse_with_different_payload(self):
        ledger = OperationLedger()
        async def callback():
            return {"ok": True}
        await ledger.execute("operation-0002", {"a": 1}, callback)
        with self.assertRaises(OperationConflict):
            await ledger.execute("operation-0002", {"a": 2}, callback)

    def test_registration_validates_replace_and_requires_operator(self):
        base = {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/1", "sn": "ABCD1234",
                "vlan": "100", "lead": 1, "replace": True,
                "operation_id": "register-op-01", "user": "operator"}
        data, operation_id, user = _validate_register(base)
        self.assertTrue(data["replace"])
        self.assertEqual(operation_id, "register-op-01")
        self.assertEqual(user, "operator")
        base["replace"] = False
        base["user"] = ""
        with self.assertRaises(ValueError):
            _validate_register(base)

    def test_rpc_handlers_register_typed_write_methods(self):
        from olt_connection_service import build_handlers
        handlers = build_handlers(object())
        self.assertIn("onu.register", handlers)
        self.assertIn("onu.delete", handlers)


    async def test_cancelled_rpc_wait_does_not_cancel_underlying_write(self):
        ledger = OperationLedger()
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []
        async def callback():
            calls.append(1)
            started.set()
            await release.wait()
            return {"ok": True}
        task = asyncio.create_task(ledger.execute("operation-0003", {"x": 1}, callback))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        release.set()
        await asyncio.sleep(0)
        status = await ledger.status("operation-0003")
        self.assertEqual(status["state"], "completed")
        self.assertEqual(len(calls), 1)


if __name__ == "__main__":
    unittest.main()
