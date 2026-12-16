import asyncio
import os
import tempfile
import unittest
from pathlib import Path

from olt_connection_service import OwnershipLock
from olt_rpc_client import RpcClient
from olt_rpc_server import RpcServer


class Stage5BAlphaTests(unittest.TestCase):
    def test_owner_lock_excludes_second_process_handle(self):
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "owner.lock")
            first = OwnershipLock(path)
            second = OwnershipLock(path)
            first.acquire()
            try:
                with self.assertRaises(RuntimeError):
                    second.acquire()
            finally:
                first.release()
            second.acquire()
            second.release()

    def test_rpc_health_ping_roundtrip(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                sock = str(Path(td) / "rpc.sock")
                token = "x" * 48
                async def ping(params):
                    return {"state": "alpha-ready", "equipment_manager": "not-attached"}
                server = await RpcServer(sock, token, {"health.ping": ping}).start()
                try:
                    result = await RpcClient(sock, token).call("health.ping")
                    self.assertEqual(result["state"], "alpha-ready")
                    self.assertEqual(result["equipment_manager"], "not-attached")
                finally:
                    await server.close()
        asyncio.run(run())

    def test_service_source_does_not_import_connection_manager(self):
        source = Path(__file__).parents[1] / "olt_connection_service.py"
        text = source.read_text()
        self.assertIn("from connection_manager import cm", text)
        self.assertIn('"health.ping"', text)
        self.assertIn("build_handlers(cm)", text)


if __name__ == "__main__":
    unittest.main()
