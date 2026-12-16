"""Small async client for the local OLT RPC protocol."""
from __future__ import annotations

import asyncio
import secrets

from olt_rpc_protocol import MAX_FRAME_BYTES, RpcProtocolError, decode_message, encode_message


class RpcError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class RpcClient:
    def __init__(self, socket_path: str, token: str, *, timeout: float = 30.0):
        if not token:
            raise ValueError("RPC token is required")
        if timeout <= 0 or timeout > 900:
            raise ValueError("RPC timeout must be between 0 and 900 seconds")
        self.socket_path = socket_path
        self.token = token
        self.timeout = timeout

    async def call(self, method: str, params: dict | None = None):
        request_id = secrets.token_hex(16)
        request = {"v": 1, "id": request_id, "method": method,
                   "params": params or {}, "token": self.token}
        if self.timeout > 150.0:
            request["timeout"] = self.timeout
        async def exchange():
            reader, writer = await asyncio.open_unix_connection(self.socket_path,
                                                                  limit=MAX_FRAME_BYTES + 1)
            try:
                writer.write(encode_message(request))
                await writer.drain()
                frame = await reader.readline()
                if not frame or len(frame) > MAX_FRAME_BYTES or not frame.endswith(b"\n"):
                    raise RpcProtocolError("invalid RPC response frame")
                response = decode_message(frame[:-1])
                if response.get("v") != 1 or response.get("id") != request_id:
                    raise RpcProtocolError("RPC response correlation mismatch")
                if response.get("ok") is not True:
                    error = response.get("error") or {}
                    raise RpcError(str(error.get("code", "remote_error")),
                                   str(error.get("message", "RPC operation failed")))
                return response.get("result")
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
        return await asyncio.wait_for(exchange(), timeout=self.timeout)
