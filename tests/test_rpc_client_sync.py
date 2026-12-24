import tests  # noqa: F401

import asyncio
import json
import socket
import sys
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from olt_rpc.adapter import (
    OltReadOnlyRpcAdapter,
    OltRpcNotFound,
    OltRpcUnavailable,
)
from olt_rpc.client import RpcClient, RpcError
from olt_rpc.protocol import RpcProtocolError


class _FakeUnixSocket:
    """Wrap one end of socket.socketpair() to emulate AF_UNIX connect(path)."""

    def __init__(self, inner: socket.socket):
        self._inner = inner
        self.connected_path = None

    def settimeout(self, value):
        self._inner.settimeout(value)

    def connect(self, path):
        self.connected_path = path

    def sendall(self, data):
        return self._inner.sendall(data)

    def recv(self, size):
        return self._inner.recv(size)

    def close(self):
        self._inner.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


def _serve_once(server_sock: socket.socket, handler):
    def run():
        try:
            with server_sock:
                buf = bytearray()
                while b"\n" not in buf:
                    chunk = server_sock.recv(4096)
                    if not chunk:
                        break
                    buf.extend(chunk)
                req = json.loads(buf.split(b"\n", 1)[0].decode("utf-8")) if buf else {}
                handler(server_sock, req)
        except OSError:
            pass

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    return thread


class SyncRpcClientTests(unittest.TestCase):
    def test_adapter_with_installed_async_only_client(self):
        class LegacyClient:
            def __init__(self, path, token, *, timeout):
                self.timeout = timeout

            async def call(self, method, params):
                return method, params, self.timeout

        # Emulate importing the adapter alongside the pre-call_sync client.
        with patch.multiple("olt_rpc.adapter", RpcClient=LegacyClient,
                            _BASE_RPC_CLIENT=LegacyClient, _BASE_RPC_CLIENT_CALL=LegacyClient.call):
            adapter = OltReadOnlyRpcAdapter(token="t" * 40)
            self.assertEqual(adapter.monitor_snapshot()[0], "monitor.snapshot")
            self.assertEqual(adapter.bras_search("login")[0], "bras.search")
            self.assertEqual(adapter.onu_aggregate("A", "gpon-onu_1/1/1:1")[0], "diagnostics.onu_aggregate")
            self.assertEqual(adapter.port_admin("A", "gpon-olt_1/2/13"),
                             ("diagnostics.port_admin", {"olt": "A", "olt_port": "gpon-olt_1/2/13"}, 10))
            self.assertEqual(adapter.port_admin("A", None),
                             ("diagnostics.port_admin", {"olt": "A", "all_ports": True}, 30))

    def test_sync_failure_does_not_dispatch_a_second_call(self):
        with (patch.object(RpcClient, "call_sync", side_effect=AttributeError("after send")) as send,
              patch("olt_rpc.adapter.asyncio.run") as run):
            with self.assertRaisesRegex(AttributeError, "after send"):
                OltReadOnlyRpcAdapter(token="t" * 40).inventory()
            send.assert_called_once()
            run.assert_not_called()

    def _pair(self):
        client_raw, server_raw = socket.socketpair()
        return _FakeUnixSocket(client_raw), server_raw

    def test_adapter_uses_sync_socket_without_asyncio_run(self):
        client_sock, server_sock = self._pair()
        seen = {}

        def handler(sock, req):
            seen.update(req)
            resp = json.dumps({"v": 1, "id": req["id"], "ok": True, "result": {"olts": ["A"]}}).encode() + b"\n"
            # Send in two chunks to exercise incremental framing.
            sock.sendall(resp[:12])
            sock.sendall(resp[12:])

        thread = _serve_once(server_sock, handler)
        with (
            patch.object(socket, "AF_UNIX", 1, create=True),
            patch("olt_rpc.client.socket.socket", return_value=client_sock),
            patch("olt_rpc.adapter.asyncio.run", side_effect=AssertionError("asyncio.run should not be called")),
        ):
            adapter = OltReadOnlyRpcAdapter("/run/olt-connection/rpc.sock", "t" * 40, timeout=10.0)
            result = adapter.inventory()
        thread.join(timeout=2.0)

        self.assertEqual(result, {"olts": ["A"]})
        self.assertEqual(client_sock.connected_path, "/run/olt-connection/rpc.sock")
        self.assertEqual(seen["method"], "olt.list")
        self.assertNotIn("timeout", seen)

    def test_call_sync_sends_extended_timeout_over_150(self):
        client_sock, server_sock = self._pair()
        seen = {}

        def handler(sock, req):
            seen.update(req)
            resp = json.dumps({"v": 1, "id": req["id"], "ok": True, "result": "ok"}).encode() + b"\n"
            sock.sendall(resp)

        thread = _serve_once(server_sock, handler)
        with (
            patch.object(socket, "AF_UNIX", 1, create=True),
            patch("olt_rpc.client.socket.socket", return_value=client_sock),
        ):
            res = RpcClient("/tmp/rpc.sock", "t" * 40, timeout=240.0).call_sync("health.ping", {"x": 1})
        thread.join(timeout=2.0)

        self.assertEqual(res, "ok")
        self.assertEqual(seen["timeout"], 240.0)
        self.assertEqual(seen["params"], {"x": 1})

    def test_adapter_maps_domain_and_internal_errors_from_sync_client(self):
        flask = types.SimpleNamespace(g=types.SimpleNamespace(), has_request_context=lambda: True)

        client_sock, server_sock = self._pair()
        thread = _serve_once(
            server_sock,
            lambda sock, req: sock.sendall(
                json.dumps({
                    "v": 1, "id": req["id"], "ok": False,
                    "error": {"code": "olt_not_found", "message": "OLT: %Error 60403"},
                }).encode() + b"\n"
            ),
        )
        with (
            patch.dict(sys.modules, {"flask": flask}),
            patch.object(socket, "AF_UNIX", 1, create=True),
            patch("olt_rpc.client.socket.socket", return_value=client_sock),
        ):
            adapter = OltReadOnlyRpcAdapter("/tmp/rpc.sock", "t" * 40)
            with self.assertRaisesRegex(OltRpcNotFound, "60403"):
                adapter.detail("OLT-A", "gpon-onu_1/1/1:1")
        thread.join(timeout=2.0)
        self.assertFalse(getattr(flask.g, "olt_rpc_unavailable", False))

        client_sock2, server_sock2 = self._pair()
        thread2 = _serve_once(
            server_sock2,
            lambda sock, req: sock.sendall(
                json.dumps({
                    "v": 1, "id": req["id"], "ok": False,
                    "error": {"code": "internal", "message": "boom"},
                }).encode() + b"\n"
            ),
        )
        with (
            patch.dict(sys.modules, {"flask": flask}),
            patch.object(socket, "AF_UNIX", 1, create=True),
            patch("olt_rpc.client.socket.socket", return_value=client_sock2),
        ):
            adapter = OltReadOnlyRpcAdapter("/tmp/rpc.sock", "t" * 40)
            with self.assertRaises(OltRpcUnavailable):
                adapter.detail("OLT-A", "gpon-onu_1/1/1:1")
        thread2.join(timeout=2.0)
        self.assertTrue(flask.g.olt_rpc_unavailable)

    def test_call_sync_rejects_eof_oversized_and_mismatched_frames(self):
        # 1. EOF without newline
        c1, s1 = self._pair()
        t1 = _serve_once(s1, lambda sock, _req: sock.sendall(b'{"v":1'))
        with (
            patch.object(socket, "AF_UNIX", 1, create=True),
            patch("olt_rpc.client.socket.socket", return_value=c1),
        ):
            with self.assertRaises(RpcProtocolError):
                RpcClient("/tmp/rpc.sock", "t" * 40).call_sync("health.ping")
        t1.join(timeout=2.0)

        # 2. Oversized frame (> MAX_FRAME_BYTES)
        c2, s2 = self._pair()
        t2 = _serve_once(s2, lambda sock, _req: sock.sendall(b"x" * 200 + b"\n"))
        with (
            patch.object(socket, "AF_UNIX", 1, create=True),
            patch("olt_rpc.client.socket.socket", return_value=c2),
            patch("olt_rpc.client.MAX_FRAME_BYTES", 128),
        ):
            with self.assertRaises(RpcProtocolError):
                RpcClient("/tmp/rpc.sock", "t" * 40).call_sync("health.ping")
        t2.join(timeout=2.0)

        # 3. Correlation mismatch
        c3, s3 = self._pair()
        t3 = _serve_once(
            s3,
            lambda sock, _req: sock.sendall(
                b'{"v":1,"id":"wrong-id","ok":true,"result":1}\n'
            ),
        )
        with (
            patch.object(socket, "AF_UNIX", 1, create=True),
            patch("olt_rpc.client.socket.socket", return_value=c3),
        ):
            with self.assertRaisesRegex(RpcProtocolError, "correlation"):
                RpcClient("/tmp/rpc.sock", "t" * 40).call_sync("health.ping")
        t3.join(timeout=2.0)

    def test_call_sync_enforces_timeout(self):
        client_sock, server_sock = self._pair()
        release = threading.Event()

        def slow_handler(_sock, _req):
            release.wait(timeout=1.0)

        thread = _serve_once(server_sock, slow_handler)
        try:
            with (
                patch.object(socket, "AF_UNIX", 1, create=True),
                patch("olt_rpc.client.socket.socket", return_value=client_sock),
            ):
                with self.assertRaises(TimeoutError):
                    RpcClient("/tmp/rpc.sock", "t" * 40, timeout=0.05).call_sync("health.ping")
        finally:
            release.set()
            thread.join(timeout=2.0)

    def test_adapter_rejects_active_event_loop_and_preserves_call_mock_compat(self):
        async def inside_loop():
            adapter = OltReadOnlyRpcAdapter("/tmp/rpc.sock", "t" * 40)
            with self.assertRaisesRegex(RuntimeError, "active event loop"):
                adapter.inventory()

        asyncio.run(inside_loop())

        with patch("olt_rpc.adapter.RpcClient.call", new=AsyncMock(return_value={"mocked": True})):
            adapter = OltReadOnlyRpcAdapter("/tmp/rpc.sock", "t" * 40)
            self.assertEqual(adapter.inventory(), {"mocked": True})

    def test_podman_migration_containerfile_copies_runtime_packages(self):
        doc = (Path(__file__).resolve().parents[1] / "docs" / "PODMAN_MIGRATION.md").read_text(encoding="utf-8")
        start = doc.index("cat > Containerfile <<'EOF'")
        end = doc.index("EOF", start + 30)
        containerfile = doc[start:end]
        for expected in (
            "COPY routes/ ./routes/",
            "COPY olt_service/ ./olt_service/",
            "COPY olt_rpc/ ./olt_rpc/",
            "COPY templates/ ./templates/",
            "COPY static/ ./static/",
        ):
            self.assertIn(expected, containerfile)
        self.assertIn("OLT_INITIAL_ADMIN_PASSWORD", doc)


if __name__ == "__main__":
    unittest.main()
