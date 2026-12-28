"""Vendor-aware ONU configuration copy/migration RPC.

This moves the existing /api/copy/write workflow into the connection-service
process. It deliberately preserves the existing semantics: it provisions the
ONU configuration on the target OLT and records a migration; it does NOT delete
the source ONU. Source removal remains a separate, explicitly confirmed action.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
from contextvars import ContextVar
from datetime import datetime
from typing import Any

from olt_rpc.operations import OperationLedger, _OPERATION_ID, OperationConflict

_PORT_RE = re.compile(r"^gpon-olt_\d+/\d+/\d+$")
_SN_RE = re.compile(r"^[A-Za-z0-9]{4,32}$")
_PORT_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}
_MIGRATION_PROGRESS: ContextVar[Any | None] = ContextVar("olt_migration_progress", default=None)


async def _report_progress(stage: str, message: str, *, current: int = 0,
                           total: int = 0, state: str = "running") -> None:
    callback = _MIGRATION_PROGRESS.get()
    if callback is None:
        return
    result = callback({"stage": stage, "message": message, "current": current,
                       "total": total, "state": state})
    if hasattr(result, "__await__"):
        await result



def _vlan_rules(value: Any) -> list[dict[str, str]]:
    if value in (None, ""):
        return []
    if not isinstance(value, list) or len(value) > 128:
        raise ValueError("vlan_rules must be a list of at most 128 entries")
    result: list[dict[str, str]] = []
    seen: dict[str, str] = {}
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ValueError(f"vlan_rules[{index}] must be an object")
        source = str(item.get("from_vlan", "")).strip()
        target = str(item.get("to_vlan", "")).strip()
        if not source.isdigit() or not target.isdigit():
            raise ValueError(f"vlan_rules[{index}] must contain numeric VLAN IDs")
        if not (1 <= int(source) <= 4094 and 1 <= int(target) <= 4094):
            raise ValueError(f"vlan_rules[{index}] VLAN must be between 1 and 4094")
        if source in seen and seen[source] != target:
            raise ValueError(f"conflicting mapping for VLAN {source}")
        seen[source] = target
    for source, target in seen.items():
        if source != target:
            result.append({"from_vlan": source, "to_vlan": target})
    return result


def allocate_onu_ids(occupied: set[int], count: int) -> list[int]:
    if not isinstance(count, int) or count < 1 or count > 128:
        raise ValueError("migration must contain 1-128 ONUs")
    normalized = {int(x) for x in occupied if 1 <= int(x) <= 128}
    free = [n for n in range(1, 129) if n not in normalized]
    if len(free) < count:
        raise ValueError("not enough free ONU IDs on target PON port")
    return free[:count]


def validate_migration_params(params: dict) -> tuple[dict, str, str, list[dict]]:
    if not isinstance(params, dict):
        raise ValueError("params must be an object")
    # Reuse the project's established validator: config lines are checked by
    # cli_safe.check_cli_line and ONU SN/type/profile fields keep existing rules.
    from validators import parse_copy_write
    data = parse_copy_write(params)
    if not data.get("onus"):
        raise ValueError("at least one ONU is required")
    operation_id = params.get("operation_id")
    if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
        raise ValueError("operation_id must be 8-96 safe characters")
    actor = params.get("user")
    if not isinstance(actor, str) or not actor.strip() or len(actor) > 128 or any(ord(c) < 32 for c in actor):
        raise ValueError("valid operator identity is required")
    data["target_port"] = data["target_port"]
    from cli_safe import RE_ONU_TYPE, RE_SVC_NAME
    sns = [str(onu.get("sn", "")).upper() for onu in data["onus"]]
    if any(not _SN_RE.fullmatch(sn) for sn in sns):
        raise ValueError("invalid ONU serial number")
    if len(set(sns)) != len(sns):
        raise ValueError("duplicate ONU serial numbers are not allowed")
    for index, onu in enumerate(data["onus"]):
        onu_type = str(onu.get("type") or "").strip()
        if not RE_ONU_TYPE.fullmatch(onu_type):
            raise ValueError(f"onus[{index}].type is required and must be valid")
        bind = onu.get("bind") or {}
        if not isinstance(bind, dict) or set(bind) - {"line", "service"}:
            raise ValueError(f"onus[{index}].bind is invalid")
        for profile_kind, profile_name in bind.items():
            if not isinstance(profile_name, str) or not RE_SVC_NAME.fullmatch(profile_name):
                raise ValueError(f"onus[{index}].bind.{profile_kind} is invalid")
    rules = _vlan_rules(data.get("vlan_rules"))
    # Metadata fields are persisted/audited, never interpolated into CLI.
    for onu in data["onus"]:
        for key in ("source_olt", "onu_port", "olt_port"):
            value = onu.get(key, "")
            if not isinstance(value, str) or len(value) > 128 or any(ord(c) < 32 for c in value):
                raise ValueError(f"invalid metadata field: {key}")
    return data, operation_id, actor.strip(), rules


async def migrate_onus(params: dict, ledger: OperationLedger) -> dict:
    data, operation_id, actor, rules = validate_migration_params(params)
    payload = {
        "olt": data["olt"], "target_port": data["target_port"],
        "onus": data["onus"], "vlan_rules": rules,
        "operator": data.get("operator", ""), "notes": data.get("notes", ""),
        "user": actor,
    }

    async def run() -> dict:
        from olt_driver import get_olt_config, olt_run, olt_run_write
        from parsers import parse_onu_state
        from logger import audit
        from db import db_conn, execute
        from routes.copy_onu import (
            _remap_onu_vlans, _build_reg_phase, _build_iface_phase,
            _build_vport_phase, _build_mng_phase, _verify_registered,
        )
        from olt_driver import cmd as vendor_cmd

        olt_name = data["olt"]
        target_port = data["target_port"]
        cfg = get_olt_config(olt_name)
        host = str(cfg.get("host", "")).strip().lower()
        if not host:
            raise RuntimeError("target OLT has no configured host")
        lock_key = (host, target_port)
        lock = _PORT_LOCKS.setdefault(lock_key, asyncio.Lock())

        async with lock:
            await _report_progress("prepare", "Подготовка конфигурации ONU")
            # Keep the existing source workflow's VLAN transformation and
            # vendor-specific phase builders; do not accept raw command arrays.
            onus = [_remap_onu_vlans(dict(onu), rules) for onu in data["onus"]]
            occupied: set[int] = set()
            community = cfg.get("community", "")
            if community and cfg.get("vendor", "zte") in ("zte", "zte_c620"):
                try:
                    from snmp import get_occupied_leads_snmp_sync
                    occupied = set(await asyncio.to_thread(
                        get_occupied_leads_snmp_sync, cfg["host"], community, target_port))
                except Exception:
                    # Fall back to the same authoritative Telnet state query as
                    # the existing route; failure of both methods is fatal.
                    occupied = set()
            if not occupied:
                raw_rows = await asyncio.to_thread(
                    olt_run, olt_name,
                    [(f"sh gpon onu state {target_port}", cfg["prompt"])], 15,
                    cfg=cfg)
                raw_state = raw_rows[0] if raw_rows else ""
                raw_state = re.sub(r"(?im)^(\s*)gpon(?:-onu_|_onu-)(?=\d+/)", r"\1", raw_state)
                states = parse_onu_state(raw_state, strict=True)
                occupied = {int(row["idx"].rsplit(":", 1)[1]) for row in states}

            await _report_progress("allocate", "Проверка занятых ONU ID и распределение свободных")
            ids = allocate_onu_ids(occupied, len(onus))
            port_num = target_port.removeprefix("gpon-olt_")
            assigned = []
            for onu, onu_id in zip(onus, ids):
                assigned.append({**onu, "new_id": str(onu_id),
                                 "new_port": f"gpon-onu_{port_num}:{onu_id}"})

            # Reuse the exact vendor-specific registration builder and verify
            # every serial number before applying per-ONU configuration.
            await _report_progress("register", "Регистрация ONU на целевом порту")
            reg_commands = _build_reg_phase(target_port, assigned, cfg)
            await asyncio.to_thread(olt_run_write, olt_name, reg_commands, 30,
                                    checked=True, cfg=cfg)
            await asyncio.to_thread(_verify_registered, olt_name, cfg, target_port, assigned)

            total = len(assigned)
            await _report_progress("configure", "Настройка параметров ONU", current=0, total=total)
            for index, item in enumerate(assigned, 1):
                await _report_progress("configure", f"Настройка ONU {item['sn']}",
                                       current=index - 1, total=total)
                for builder in (_build_iface_phase, _build_vport_phase, _build_mng_phase):
                    commands = builder(item, cfg)
                    if commands:
                        await asyncio.to_thread(olt_run_write, olt_name, commands, 30,
                                                checked=True, cfg=cfg)
                await _report_progress("configure", f"ONU {item['sn']} настроена",
                                       current=index, total=total)

            await _report_progress("save", "Сохранение конфигурации OLT", current=total, total=total)
            await asyncio.to_thread(
                olt_run_write, olt_name,
                [(vendor_cmd(cfg, "write"), cfg["prompt"])], 90,
                checked=True, cfg=cfg)

            now = datetime.now().isoformat(sep=" ", timespec="seconds")
            with db_conn() as conn:
                for item in assigned:
                    execute(conn,
                        "INSERT INTO migrations "
                        "(timestamp,sn,source_olt,source_port,target_olt,target_port,operator,notes) "
                        "VALUES (?,?,?,?,?,?,?,?)",
                        (now, item["sn"], item.get("source_olt", ""),
                         item.get("onu_port", ""), olt_name, item["new_port"],
                         data.get("operator", ""), data.get("notes", "")))

            await _report_progress("completed", "Перенос завершён", current=total,
                                   total=total, state="completed")
            audit(actor, "copy_onu_rpc", olt_name,
                  f"target={target_port} count={total} operation_id={operation_id}")
            return {
                "ok": True, "state": "completed", "olt": olt_name,
                "target_port": target_port, "count": total,
                "assigned": [{"sn": item["sn"], "new_port": item["new_port"]}
                             for item in assigned],
                # Explicitly document current workflow semantics: source ONU is
                # not deleted by this configuration-copy operation.
                "source_removed": False,
            }

    result = await ledger.execute(
        operation_id, payload, run, operation_type="migrate",
        metadata={"olt": data["olt"], "target": data["target_port"], "actor": actor})
    result["operation_id"] = operation_id
    return result


class MigrationJobManager:
    """Service-owned async migration jobs; never replays writes after restart."""
    def __init__(self, ledger: OperationLedger, event_relay=None):
        self.ledger = ledger
        self.event_relay = event_relay
        self._lock = asyncio.Lock()
        self._jobs: dict[str, tuple[str, asyncio.Task]] = {}
        self._progress: dict[str, dict] = {}

    async def start(self, params: dict) -> dict:
        data, operation_id, actor, rules = validate_migration_params(params)
        fingerprint = hashlib.sha256(json.dumps(
            {"data": data, "actor": actor, "rules": rules},
            sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")).hexdigest()
        async with self._lock:
            existing = self._jobs.get(operation_id)
            if existing:
                old_fingerprint, task = existing
                if old_fingerprint != fingerprint:
                    raise OperationConflict("operation_id already used with different parameters")
                return {"operation_id": operation_id, "task_id": operation_id,
                        "state": "running" if not task.done() else "finished",
                        "deduplicated": True}
            # Consult durable journal before accepting a new task. A previous
            # running write is uncertain after restart and must never be replayed.
            if self.ledger._journal is not None:
                row = await asyncio.to_thread(self.ledger._journal.get, operation_id)
                if row:
                    if row.get("fingerprint") != self._ledger_fingerprint(params):
                        raise OperationConflict("operation_id already used with different parameters")
                    return {"operation_id": operation_id, "task_id": operation_id,
                            "state": row.get("state", "uncertain"),
                            "deduplicated": True}
            task = asyncio.create_task(self._run(params, operation_id),
                                       name=f"onu-migrate-{operation_id}")
            self._jobs[operation_id] = (fingerprint, task)
            return {"operation_id": operation_id, "task_id": operation_id,
                    "state": "queued", "deduplicated": False}

    @staticmethod
    def _ledger_fingerprint(params: dict) -> str:
        data, operation_id, actor, rules = validate_migration_params(params)
        payload = {
            "olt": data["olt"], "target_port": data["target_port"],
            "onus": data["onus"], "vlan_rules": rules,
            "operator": data.get("operator", ""), "notes": data.get("notes", ""),
            "user": actor,
        }
        return hashlib.sha256(json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")).hexdigest()

    async def _run(self, params: dict, operation_id: str) -> None:
        async def report(progress: dict) -> None:
            safe = dict(progress)
            self._progress[operation_id] = safe
            journal = getattr(self.ledger, "_journal", None)
            if journal is not None:
                try:
                    await asyncio.to_thread(journal.update_progress, operation_id, safe)
                except Exception:
                    # Progress durability is best-effort; the operation ledger
                    # remains authoritative for write completion/uncertainty.
                    pass
            if self.event_relay is not None:
                try:
                    actor = params.get("user") if isinstance(params, dict) else None
                    self.event_relay.emit("copy_progress", {
                        "task_id": operation_id, "operation_id": operation_id,
                        "msg": safe.get("message", "Выполняется перенос"),
                        "done": safe.get("state") in ("completed", "failed", "uncertain"),
                        "error": safe.get("error", ""), "progress": safe,
                    }, to=f"user:{actor}" if isinstance(actor, str) and actor else None)
                except Exception:
                    # Event transport must never interrupt an equipment write.
                    pass
        token = _MIGRATION_PROGRESS.set(report)
        try:
            result = await migrate_onus(params, self.ledger)
            if not isinstance(result, dict) or result.get("state") not in ("completed", "success"):
                terminal = {"stage": "uncertain",
                            "message": "Операция завершилась без подтверждённого успеха",
                            "state": "uncertain"}
                await report(terminal)
        except Exception as exc:
            failed = {"stage": "failed", "message": "Ошибка выполнения миграции",
                      "state": "uncertain", "error": type(exc).__name__}
            self._progress[operation_id] = failed
            journal = getattr(self.ledger, "_journal", None)
            if journal is not None:
                try:
                    await asyncio.to_thread(journal.update_progress, operation_id, failed)
                except Exception:
                    pass
        finally:
            _MIGRATION_PROGRESS.reset(token)

    async def drain(self) -> None:
        """After RPC admission stops, finish queued and running migrations."""
        async with self._lock:
            tasks = [task for _, task in self._jobs.values() if not task.done()]
        if tasks:
            await asyncio.wait(tasks)

    async def status(self, operation_id: str) -> dict:
        if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
            raise ValueError("invalid operation_id")
        async with self._lock:
            job = self._jobs.get(operation_id)
            if job and not job[1].done():
                return {"operation_id": operation_id, "task_id": operation_id,
                        "state": "running", "progress": self._progress.get(operation_id)}
        status = await self.ledger.status(operation_id)
        if operation_id in self._progress:
            status["progress"] = self._progress[operation_id]
        elif getattr(self.ledger, "_journal", None) is not None:
            try:
                row = await asyncio.to_thread(self.ledger._journal.get, operation_id)
                saved = (row or {}).get("result") or {}
                if isinstance(saved, dict) and saved.get("progress"):
                    status["progress"] = saved["progress"]
            except Exception:
                pass
        return status
