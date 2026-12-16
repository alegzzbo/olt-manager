"""Versioned, bounded JSON-line protocol for the local OLT connection service."""
from __future__ import annotations

import json
import math
import re

PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 1_048_576
MAX_ID_LENGTH = 64
MAX_RPC_TIMEOUT = 900.0
_METHOD_RE = re.compile(r"^[a-z][a-z0-9_.]{1,63}$")


class RpcProtocolError(ValueError):
    pass


def encode_message(message: dict) -> bytes:
    if not isinstance(message, dict):
        raise RpcProtocolError("message must be an object")
    try:
        data = json.dumps(message, ensure_ascii=False, separators=(",", ":"),
                           allow_nan=False).encode("utf-8") + b"\n"
    except (TypeError, ValueError) as exc:
        raise RpcProtocolError("message is not JSON serializable") from exc
    if len(data) > MAX_FRAME_BYTES:
        raise RpcProtocolError("frame too large")
    return data


def decode_message(frame: bytes) -> dict:
    if not isinstance(frame, bytes) or len(frame) > MAX_FRAME_BYTES:
        raise RpcProtocolError("invalid or oversized frame")
    try:
        value = json.loads(frame.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RpcProtocolError("invalid JSON frame") from exc
    if not isinstance(value, dict):
        raise RpcProtocolError("message must be an object")
    return value


def validate_request(value: dict) -> dict:
    if value.get("v") != PROTOCOL_VERSION:
        raise RpcProtocolError("unsupported protocol version")
    request_id = value.get("id")
    if not isinstance(request_id, str) or not request_id or len(request_id) > MAX_ID_LENGTH:
        raise RpcProtocolError("invalid request id")
    method = value.get("method")
    if not isinstance(method, str) or not _METHOD_RE.fullmatch(method):
        raise RpcProtocolError("invalid method")
    params = value.get("params", {})
    if not isinstance(params, dict):
        raise RpcProtocolError("params must be an object")
    token = value.get("token")
    if not isinstance(token, str) or not token or len(token) > 512:
        raise RpcProtocolError("invalid authentication token")
    out = {"v": PROTOCOL_VERSION, "id": request_id, "method": method,
           "params": params, "token": token}
    if "timeout" in value:
        timeout = value["timeout"]
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout <= 0 or timeout > MAX_RPC_TIMEOUT):
            raise RpcProtocolError("invalid RPC timeout")
        out["timeout"] = float(timeout)
    return out


def make_response(request_id: str, *, result=None, error=None) -> dict:
    response = {"v": PROTOCOL_VERSION, "id": request_id, "ok": error is None}
    if error is None:
        response["result"] = result
    else:
        response["error"] = {"code": str(error[0])[:64], "message": str(error[1])[:512]}
    return response
