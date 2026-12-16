"""Delta 4D5E-D4 isolated runtime integration and failure-isolation tests.

Uses a real Unix-domain RPC socket and the production handler registry with a
mock manager. No equipment sockets, OLT credentials, Redis, or DB are used.
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

# The RPC integration path does not open Telnet; keep optional transport import inert.
sys.modules.setdefault("telnetlib3", types.ModuleType("telnetlib3"))

from olt_connection_service import build_handlers
from olt_rpc_adapter import OltReadOnlyRpcAdapter, OltRpcUnavailable
from olt_rpc_client import RpcClient, RpcError
from olt_rpc_server import RpcServer, ALLOWED_METHODS


class RpcRuntimeHarness:
    def __init__(self, socket_path, token, handlers):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.server = RpcServer(str(socket_path), token, handlers)

    def _run(self):
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def submit(self, coroutine, timeout=5):
        return asyncio.run_coroutine_threadsafe(coroutine, self.loop).result(timeout)

    def start(self):
        self.submit(self.server.start())
        return self

    def close(self, timeout=5):
        try:
            self.submit(self.server.close(timeout=timeout), timeout=timeout + 2)
        finally:
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(3)
            if self.thread.is_alive():
                raise AssertionError("RPC event-loop thread did not stop")

    def __enter__(self):
        return self.start()

    def __exit__(self, exc_type, exc, tb):
        self.close()


class Delta4D5ERuntimeIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.socket_path = Path(self.tmp.name) / "olt-connection.sock"
        self.token = "D4-integration-test-token-" + ("x" * 40)
        self.manager = Mock()
        self.manager.status_snapshot.return_value = {
            "pools": {"192.0.2.10": {"sessions_total": 2}},
            "health": {"192.0.2.10": {"dead": False}},
        }
        self.handlers = build_handlers(self.manager)

    def test_production_handler_registry_is_allowlisted(self):
        self.assertIn("olt.status", self.handlers)
        self.assertTrue(set(self.handlers).issubset(ALLOWED_METHODS))
        self.assertEqual(len(self.handlers), 69)

    def test_flask_adapter_round_trips_through_real_service_socket(self):
        with RpcRuntimeHarness(self.socket_path, self.token, self.handlers):
            adapter = OltReadOnlyRpcAdapter(
                socket_path=str(self.socket_path), token=self.token, timeout=2
            )
            result = adapter.status("192.0.2.10")
        self.assertEqual(result["pool"]["sessions_total"], 2)
        self.assertFalse(result["health"]["dead"])
        self.manager.status_snapshot.assert_called()

    def test_wrong_token_fails_authentication_without_invoking_handler(self):
        with RpcRuntimeHarness(self.socket_path, self.token, self.handlers):
            client = RpcClient(str(self.socket_path), "wrong-token-" + ("z" * 40))
            with self.assertRaises(RpcError) as ctx:
                asyncio.run(client.call("manager.status"))
        self.assertEqual(ctx.exception.code, "unauthorized")
        self.manager.status_snapshot.assert_not_called()

    def test_unavailable_socket_is_terminal_and_does_not_fallback(self):
        adapter = OltReadOnlyRpcAdapter(
            socket_path=str(self.socket_path), token=self.token, timeout=0.2
        )
        with self.assertRaises(OltRpcUnavailable):
            adapter.status("192.0.2.10")
        self.manager.status_snapshot.assert_not_called()

    def test_unavailable_socket_marks_flask_request_for_503_handling(self):
        request_state = types.SimpleNamespace()
        flask_stub = types.SimpleNamespace(
            g=request_state, has_request_context=lambda: True
        )
        adapter = OltReadOnlyRpcAdapter(
            socket_path=str(self.socket_path), token=self.token, timeout=0.2
        )
        with patch.dict(sys.modules, {"flask": flask_stub}):
            with self.assertRaises(OltRpcUnavailable):
                adapter.status("192.0.2.10")
        self.assertTrue(getattr(request_state, "olt_rpc_unavailable", False))
        self.manager.status_snapshot.assert_not_called()

    def test_server_close_stops_accepting_and_drains_inflight_request(self):
        entered = threading.Event()
        release = threading.Event()

        async def slow(params):
            entered.set()
            await asyncio.to_thread(release.wait)
            return {"completed": True}

        harness = RpcRuntimeHarness(
            self.socket_path, self.token, {"health.ping": slow}
        ).start()
        result = []
        errors = []

        def invoke():
            try:
                result.append(asyncio.run(
                    RpcClient(str(self.socket_path), self.token, timeout=4)
                    .call("health.ping")
                ))
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=invoke)
        worker.start()
        try:
            self.assertTrue(entered.wait(2), "RPC handler was not entered")
            with self.assertRaises(TimeoutError):
                harness.submit(harness.server.close(timeout=0.02))
            self.assertEqual(harness.server.state, "STOPPING")
            self.assertFalse(self.socket_path.exists())
            release.set()
            worker.join(3)
            self.assertFalse(worker.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(result, [{"completed": True}])
            harness.submit(harness.server.close(timeout=2))
            self.assertEqual(harness.server.state, "STOPPED")
        finally:
            release.set()
            if worker.is_alive():
                worker.join(3)
            harness.loop.call_soon_threadsafe(harness.loop.stop)
            harness.thread.join(3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
