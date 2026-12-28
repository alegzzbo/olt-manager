"""Typed, idempotency-guarded ONU write operations for olt-connection.service.

This module deliberately accepts business parameters, never raw CLI command arrays.
The existing vendor-aware registration builder remains the single source of CLI
construction and executes in the service process.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any, Awaitable, Callable

_OPERATION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{7,95}$")
_OLT_PORT = re.compile(r"^gpon-olt_\d+/\d+/\d+$")


class OperationConflict(ValueError):
    pass


class OperationLedger:
    """Process-local deduplication with shielded in-flight writes.

    This ledger prevents duplicate execution while the service process lives.
    It is intentionally not described as durable across a service restart.
    """
    def __init__(self, journal=None):
        self._lock = asyncio.Lock()
        self._tasks: dict[str, tuple[str, asyncio.Task]] = {}
        self._results: dict[str, tuple[str, dict]] = {}
        self._journal = journal

    async def _run_and_record(self, operation_id: str, fingerprint: str,
                              callback: Callable[[], Awaitable[dict]]) -> dict:
        try:
            result = dict(await callback())
            # A server-side failure after a write may have partially changed the
            # OLT. Treat 5xx-style outcomes as uncertain, never auto-retry them.
            if int(result.get("http_status", 200)) >= 500:
                result["state"] = "uncertain"
                result.setdefault("message", "verify ONU state on OLT before any retry")
            else:
                result.setdefault("state", "completed")
        except Exception:
            result = {"state": "uncertain",
                      "message": "operation outcome is uncertain; verify OLT before retry"}
        if self._journal is not None:
            try:
                await asyncio.to_thread(self._journal.finish, operation_id, fingerprint, result)
            except Exception:
                # Equipment may already have changed. Fail closed and preserve an
                # uncertain in-memory outcome; never suggest an automatic retry.
                result = {"state": "uncertain", "message":
                          "equipment operation finished but durable journal update failed; verify OLT state"}
        async with self._lock:
            self._results[operation_id] = (fingerprint, result)
            self._tasks.pop(operation_id, None)
        return result

    async def execute(self, operation_id: str, payload: dict,
                      callback: Callable[[], Awaitable[dict]], *,
                      operation_type: str = "write", metadata: dict | None = None) -> dict:
        if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
            raise ValueError("operation_id must be 8-96 safe characters")
        fingerprint = hashlib.sha256(json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")).hexdigest()
        async with self._lock:
            previous = self._results.get(operation_id)
            if previous:
                old_fingerprint, result = previous
                if old_fingerprint != fingerprint:
                    raise OperationConflict("operation_id already used with different parameters")
                return {**result, "deduplicated": True}
            pending = self._tasks.get(operation_id)
            if pending:
                old_fingerprint, task = pending
                if old_fingerprint != fingerprint:
                    raise OperationConflict("operation_id already used with different parameters")
            else:
                if self._journal is not None:
                    row = await asyncio.to_thread(
                        self._journal.claim, operation_id, fingerprint, operation_type, metadata or {})
                    if row.get("fingerprint") != fingerprint:
                        raise OperationConflict("operation_id already used with different parameters")
                    state = row.get("state")
                    if not row.get("_created"):
                        if state == "running":
                            saved = {"state": "uncertain", "message":
                                     "operation journal shows an unfinished write; verify equipment state before retry"}
                        else:
                            saved = row.get("result") or {"state": state,
                                "message": "previous operation already exists; verify equipment state before retry"}
                        self._results[operation_id] = (fingerprint, saved)
                        return {**saved, "operation_id": operation_id, "deduplicated": True}
                task = asyncio.create_task(self._run_and_record(operation_id, fingerprint, callback))
                self._tasks[operation_id] = (fingerprint, task)
        # RPC timeout/cancellation must not cancel an in-flight equipment write.
        result = await asyncio.shield(task)
        return {**result, "deduplicated": bool(pending)}

    async def drain(self) -> None:
        """Wait for shielded writes and journal updates after producers stop."""
        async with self._lock:
            tasks = [task for _, task in self._tasks.values()]
        if tasks:
            await asyncio.wait(tasks)

    async def status(self, operation_id: str) -> dict:
        async with self._lock:
            if operation_id in self._results:
                return {"operation_id": operation_id, "state": self._results[operation_id][1].get("state", "completed")}
            if operation_id in self._tasks:
                return {"operation_id": operation_id, "state": "running"}
        if self._journal is not None:
            row = await asyncio.to_thread(self._journal.get, operation_id)
            if row:
                return {"operation_id": operation_id, "state": row.get("state", "unknown"),
                        "operation_type": row.get("operation_type"), "olt": row.get("olt"),
                        "target": row.get("target"), "result": row.get("result")}
        return {"operation_id": operation_id, "state": "unknown"}


def _validate_register(params: dict) -> tuple[dict, str, str]:
    if not isinstance(params, dict):
        raise ValueError("params must be an object")
    from validators import parse_reg_register
    data = parse_reg_register(params)
    if data.get("replace") and data.get("replace_sn"):
        from validators import safe_sn
        safe_sn(data["replace_sn"])
    user = params.get("user")
    if not isinstance(user, str) or not user.strip() or len(user) > 128:
        raise ValueError("valid operator identity is required")
    operation_id = params.get("operation_id")
    if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
        raise ValueError("operation_id must be 8-96 safe characters")
    data["user"] = user.strip()
    return data, operation_id, user.strip()


async def register_onu(params: dict, ledger: OperationLedger) -> dict:
    data, operation_id, user = _validate_register(params)
    payload = {k: v for k, v in data.items() if k != "user"}
    payload["user"] = user

    async def run() -> dict:
        # Import inside the service process. routes.reg's existing vendor-aware
        # builder and olt_driver singleton therefore execute against this process'
        # ConnectionManager, not the Gunicorn worker's manager.
        from routes.reg import _do_register
        body, status = await asyncio.to_thread(_do_register, data, user)
        return {"http_status": int(status), "body": body}

    result = await ledger.execute(operation_id, payload, run, operation_type="register",
                                   metadata={"olt": data.get("olt"),
                                             "target": data.get("olt_port"), "actor": user})
    result["operation_id"] = operation_id
    return result


def validate_delete_selection(nums, clear_all) -> list[int]:
    """Reject ambiguous deletion targets before building any commands."""
    if not isinstance(clear_all, bool):
        raise ValueError("clear_all must be a boolean")
    if not isinstance(nums, list) or len(nums) > 64:
        raise ValueError("onu_nums must be a list of at most 64 ONU IDs")
    clean_nums = []
    for value in nums:
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise ValueError("invalid ONU ID")
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ValueError("invalid ONU ID")
        if not 1 <= number <= 128 or str(number) != str(value).strip():
            raise ValueError("ONU ID must be an integer from 1 to 128")
        clean_nums.append(number)
    if len(set(clean_nums)) != len(clean_nums):
        raise ValueError("duplicate ONU IDs are not allowed")
    if clear_all and clean_nums:
        raise ValueError("onu_nums must be empty when clear_all is true")
    if not clear_all and not clean_nums:
        raise ValueError("onu_nums must contain 1-64 ONU IDs unless clear_all is true")
    return clean_nums


async def delete_onu(params: dict, ledger: OperationLedger) -> dict:
    if not isinstance(params, dict):
        raise ValueError("params must be an object")
    olt = params.get("olt")
    port = params.get("olt_port")
    nums = params.get("onu_nums", [])
    clear_all = params.get("clear_all", False)
    user = params.get("user")
    operation_id = params.get("operation_id")
    if not isinstance(olt, str) or not olt.strip() or len(olt) > 128 or any(ord(c) < 32 for c in olt):
        raise ValueError("valid OLT name is required")
    if not isinstance(port, str) or not _OLT_PORT.fullmatch(port):
        raise ValueError("invalid olt_port")
    clean_nums = validate_delete_selection(nums, clear_all)
    if not isinstance(user, str) or not user.strip() or len(user) > 128:
        raise ValueError("valid operator identity is required")
    if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
        raise ValueError("operation_id must be 8-96 safe characters")

    payload = {"olt": olt.strip(), "olt_port": port,
               "onu_nums": sorted(clean_nums), "clear_all": clear_all,
               "user": user.strip()}

    async def run() -> dict:
        from olt_driver import get_olt_config, cmd as vendor_cmd, olt_run_write
        from parsers import OltOutputError
        from logger import audit
        cfg = get_olt_config(olt.strip())
        prompt = cfg["prompt"]
        commands = [(vendor_cmd(cfg, "conf_t"), prompt), (f"interface {port}", prompt)]
        if clear_all:
            commands.append(("clear", prompt))
        else:
            commands.extend((f"no onu {n}", prompt) for n in sorted(clean_nums))
        commands.extend([("!", prompt), ("exit", prompt)])
        from snmp import deleted_sn_note
        sns = await asyncio.to_thread(deleted_sn_note, cfg, port,
                                      None if clear_all else clean_nums)
        outputs = await asyncio.to_thread(olt_run_write, olt.strip(), commands, 30,
                                          checked=True, cfg=cfg)
        error = next((o for o in outputs or [] if isinstance(o, str) and o.startswith("ERROR:")), None)
        if error:
            raise OltOutputError(error)
        detail = "clear_all" if clear_all else f"onu_nums={sorted(clean_nums)}"
        audit(user.strip(), "delete_onu", olt.strip(), f"port={port} {detail}{sns}")
        return {"ok": True, "olt": olt.strip(), "olt_port": port,
                "deleted": "all" if clear_all else sorted(clean_nums),
                "output": "\n".join(o for o in outputs or [] if o)}

    result = await ledger.execute(
        operation_id, payload, run, operation_type="delete",
        metadata={"olt": olt.strip(), "target": port, "actor": user.strip(),
                  "clear_all": clear_all, "onu_nums": sorted(clean_nums)},
    )
    result["operation_id"] = operation_id
    return result
