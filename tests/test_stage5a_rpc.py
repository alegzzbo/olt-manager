import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from olt_rpc_client import RpcClient, RpcError
from olt_rpc_server import RpcServer


class RpcStage5ATests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "olt-rpc.sock")
        self.token = "t" * 48
        async def ping(params):
            return {"pong": True, "echo": params.get("value")}
        async def slow(params):
            await asyncio.sleep(0.2)
            return "done"
        self.server = RpcServer(self.path, self.token,
                                {"health.ping": ping, "diagnostics.optical": slow})
        await self.server.start()

    async def asyncTearDown(self):
        await self.server.close()
        self.tmp.cleanup()

    async def test_authenticated_roundtrip(self):
        client = RpcClient(self.path, self.token)
        self.assertEqual(await client.call("health.ping", {"value": 7}),
                         {"pong": True, "echo": 7})

    async def test_bad_token_rejected(self):
        with self.assertRaises(RpcError) as ctx:
            await RpcClient(self.path, "x" * 48).call("health.ping")
        self.assertEqual(ctx.exception.code, "unauthorized")

    async def test_unregistered_method_rejected(self):
        with self.assertRaises(RpcError) as ctx:
            await RpcClient(self.path, self.token).call("system.exec", {"cmd": "id"})
        self.assertEqual(ctx.exception.code, "not_found")

    async def test_client_timeout(self):
        with self.assertRaises(asyncio.TimeoutError):
            await RpcClient(self.path, self.token, timeout=0.03).call("diagnostics.optical")

    async def test_socket_permissions_are_private(self):
        mode = os.stat(self.path).st_mode & 0o777
        self.assertEqual(mode, 0o660)

    async def test_refuses_to_replace_regular_file(self):
        other = Path(self.tmp.name) / "not-a-socket"
        other.write_text("keep")
        server = RpcServer(str(other), self.token, {})
        with self.assertRaises(RuntimeError):
            await server.start()
        self.assertEqual(other.read_text(), "keep")

    async def test_server_handler_failure_is_sanitized(self):
        async def fail(params):
            raise RuntimeError("secret password must not leak")
        await self.server.close()
        self.server = RpcServer(self.path, self.token, {"health.ping": fail})
        await self.server.start()
        with self.assertRaises(RpcError) as ctx:
            await RpcClient(self.path, self.token).call("health.ping")
        self.assertEqual(ctx.exception.code, "internal")
        self.assertNotIn("secret", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
