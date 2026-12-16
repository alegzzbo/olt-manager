import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from olt_rpc_migration import MigrationJobManager, OperationConflict


class Delta4D3AJobTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.ledger = Mock()
        self.ledger._journal = None
        self.ledger.status = AsyncMock(return_value={
            "operation_id": "12345678abcdef00", "state": "completed"
        })
        self.jobs = MigrationJobManager(self.ledger)
        self.params = {"operation_id": "12345678abcdef00"}

    async def test_start_returns_without_waiting_for_migration(self):
        gate = asyncio.Event()
        async def fake_migrate(params, ledger):
            await gate.wait()
            return {"state": "completed"}
        with patch("olt_rpc_migration.validate_migration_params",
                   return_value=({"olt": "OLT-A", "target_port": "gpon-olt_1/1/1",
                                 "onus": [], "vlan_rules": []},
                                 "12345678abcdef00", "operator", [])), \
             patch("olt_rpc_migration.migrate_onus", side_effect=fake_migrate):
            result = await self.jobs.start(self.params)
            self.assertEqual(result["state"], "queued")
            self.assertEqual(result["task_id"], self.params["operation_id"])
            status = await self.jobs.status(self.params["operation_id"])
            self.assertEqual(status["state"], "running")
            gate.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

    async def test_duplicate_start_is_idempotent(self):
        gate = asyncio.Event()
        async def fake_migrate(params, ledger):
            await gate.wait()
            return {"state": "completed"}
        with patch("olt_rpc_migration.validate_migration_params",
                   return_value=({"olt": "OLT-A", "target_port": "gpon-olt_1/1/1",
                                 "onus": [], "vlan_rules": []},
                                 "12345678abcdef00", "operator", [])), \
             patch("olt_rpc_migration.migrate_onus", side_effect=fake_migrate):
            first = await self.jobs.start(self.params)
            second = await self.jobs.start(self.params)
            self.assertFalse(first["deduplicated"])
            self.assertTrue(second["deduplicated"])
            gate.set()
            await asyncio.sleep(0)
            await asyncio.sleep(0)

    async def test_operation_id_cannot_be_reused_with_different_payload(self):
        with patch("olt_rpc_migration.validate_migration_params",
                   side_effect=[
                       ({"olt": "OLT-A", "target_port": "gpon-olt_1/1/1",
                         "onus": [], "vlan_rules": []}, "12345678abcdef00", "operator", []),
                       ({"olt": "OLT-B", "target_port": "gpon-olt_1/1/1",
                         "onus": [], "vlan_rules": []}, "12345678abcdef00", "operator", []),
                   ]), patch("olt_rpc_migration.migrate_onus", new=AsyncMock()):
            await self.jobs.start(self.params)
            with self.assertRaises(OperationConflict):
                await self.jobs.start(self.params)
