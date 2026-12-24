"""Small sync and async client for the local OLT RPC protocol."""
from __future__ import annotations

import asyncio
import math
import os
import secrets
import socket
import time

from olt_rpc.protocol import (
    MAX_FRAME_BYTES,
    MAX_RPC_TIMEOUT,
    PROTOCOL_VERSION,
    RpcProtocolError,
    decode_message,
    encode_message,
)


class RpcError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class RpcClient:
    def __init__(self, socket_path: str, token: str, *, timeout: float = 30.0):
        if not token:
            raise ValueError("RPC token is required")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout <= 0 or timeout > MAX_RPC_TIMEOUT):
            raise ValueError(f"RPC timeout must be between 0 and {int(MAX_RPC_TIMEOUT)} seconds")
        self.socket_path = socket_path
        self.token = token
        self.timeout = float(timeout)

    def _build_request(self, method: str, params: dict | None = None) -> tuple[str, bytes]:
        request_id = secrets.token_hex(16)
        request = {
            "v": PROTOCOL_VERSION,
            "id": request_id,
            "method": method,
            "params": params or {},
            "token": self.token,
        }
        if self.timeout > 150.0:
            request["timeout"] = self.timeout
        return request_id, encode_message(request)

    @staticmethod
    def _parse_response(request_id: str, frame: bytes):
        if not frame or len(frame) > MAX_FRAME_BYTES or not frame.endswith(b"\n"):
            raise RpcProtocolError("invalid RPC response frame")
        response = decode_message(frame[:-1])
        if response.get("v") != PROTOCOL_VERSION or response.get("id") != request_id:
            raise RpcProtocolError("RPC response correlation mismatch")
        if response.get("ok") is not True:
            error = response.get("error") or {}
            raise RpcError(
                str(error.get("code", "remote_error")),
                str(error.get("message", "RPC operation failed")),
            )
        return response.get("result")

    @staticmethod
    def _recv_frame(sock: socket.socket, deadline: float) -> bytes:
        buf = bytearray()
        while len(buf) < MAX_FRAME_BYTES:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("RPC response timed out")
            sock.settimeout(remaining)
            chunk = sock.recv(min(65536, MAX_FRAME_BYTES - len(buf)))
            if not chunk:
                break
            nl = chunk.find(b"\n")
            if nl != -1:
                buf.extend(chunk[:nl + 1])
                return bytes(buf)
            buf.extend(chunk)
        raise RpcProtocolError("invalid RPC response frame")

    def call_sync(self, method: str, params: dict | None = None):
        """Execute one RPC request over AF_UNIX without creating an asyncio loop."""
        af_unix = getattr(socket, "AF_UNIX", None)
        if af_unix is None:
            raise OSError("AF_UNIX sockets are unsupported on this platform")
        request_id, payload = self._build_request(method, params)
        deadline = time.monotonic() + self.timeout
        with socket.socket(af_unix, socket.SOCK_STREAM) as sock:
            sock.settimeout(self.timeout)
            sock.connect(os.fspath(self.socket_path))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("RPC call timed out")
            sock.settimeout(remaining)
            sock.sendall(payload)
            frame = self._recv_frame(sock, deadline)
        return self._parse_response(request_id, frame)

    async def call(self, method: str, params: dict | None = None):
        request_id, payload = self._build_request(method, params)

        async def exchange():
            reader, writer = await asyncio.open_unix_connection(
                self.socket_path, limit=MAX_FRAME_BYTES + 1
            )
            try:
                writer.write(payload)
                await writer.drain()
                frame = await reader.readline()
                return self._parse_response(request_id, frame)
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass

        return await asyncio.wait_for(exchange(), timeout=self.timeout)
