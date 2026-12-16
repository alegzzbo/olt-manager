import asyncio
import tempfile
import unittest
from pathlib import Path

from olt_rpc_client import RpcClient, RpcError
from olt_rpc_server import RpcServer


class RpcServerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "rpc.sock")
        self.token = "l" * 48
        self.entered = asyncio.Event()
        self.all_entered = asyncio.Event()
        self.entered_count = 0
        self.release = asyncio.Event()

        async def slow(params):
            self.entered_count += 1
            self.entered.set()
            if self.entered_count >= 3:
                self.all_entered.set()
            await self.release.wait()
            return {"completed": True}

        self.server = RpcServer(self.path, self.token, {"health.ping": slow})
        await self.server.start()

    async def asyncTearDown(self):
        self.release.set()
        await self.server.close()
        self.tmp.cleanup()

    async def test_close_stops_listener_and_drains_inflight_rpc(self):
        call = asyncio.create_task(RpcClient(self.path, self.token).call("health.ping"))
        await asyncio.wait_for(self.entered.wait(), 1)

        closing = asyncio.create_task(self.server.close())
        await asyncio.sleep(0)
        self.assertEqual(self.server.state, "STOPPING")
        self.assertEqual(self.server.active_clients, 1)
        self.assertFalse(closing.done())
        self.assertFalse(Path(self.path).exists())

        with self.assertRaises((FileNotFoundError, ConnectionRefusedError)):
            await asyncio.open_unix_connection(self.path)

        self.release.set()
        self.assertEqual(await asyncio.wait_for(call, 1), {"completed": True})
        await asyncio.wait_for(closing, 1)
        self.assertEqual(self.server.state, "STOPPED")
        self.assertEqual(self.server.active_clients, 0)

    async def test_drain_timeout_does_not_cancel_inflight_handler(self):
        call = asyncio.create_task(RpcClient(self.path, self.token).call("health.ping"))
        await asyncio.wait_for(self.entered.wait(), 1)

        with self.assertRaises(asyncio.TimeoutError):
            await self.server.close(timeout=0.01)

        self.assertEqual(self.server.state, "STOPPING")
        self.assertEqual(self.server.active_clients, 1)
        self.assertFalse(call.done())

        self.release.set()
        self.assertEqual(await asyncio.wait_for(call, 1), {"completed": True})
        await asyncio.wait_for(self.server.close(), 1)
        self.assertEqual(self.server.state, "STOPPED")

    async def test_close_is_idempotent_and_server_cannot_restart(self):
        await self.server.close()
        await self.server.close()
        self.assertEqual(self.server.state, "STOPPED")
        with self.assertRaises(RuntimeError):
            await self.server.start()

    async def test_close_drains_multiple_clients(self):
        calls = [
            asyncio.create_task(RpcClient(self.path, self.token).call("health.ping"))
            for _ in range(3)
        ]
        await asyncio.wait_for(self.all_entered.wait(), 1)
        self.assertEqual(self.server.active_clients, 3)

        closing = asyncio.create_task(self.server.close())
        await asyncio.sleep(0)
        self.assertFalse(closing.done())
        self.release.set()
        results = await asyncio.gather(*calls)
        self.assertEqual(results, [{"completed": True}] * 3)
        await asyncio.wait_for(closing, 1)


if __name__ == "__main__":
    unittest.main()
