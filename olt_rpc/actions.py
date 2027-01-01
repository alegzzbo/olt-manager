"""Typed, idempotency-guarded ONU and PON-port actions for the OLT service."""
from __future__ import annotations

import asyncio
import re
from typing import Any

_OPERATION_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{7,95}$")
_OLT_NAME = re.compile(r"^[\w.\- ]{1,128}$")
_OLT_PORT = re.compile(r"^gpon-olt_\d+/\d+/\d+$")
_ONU = re.compile(r"^gpon-onu_(\d+/\d+/\d+):(\d+)$")

_ONU_ACTIONS = frozenset({
    "shutdown", "enable", "reset", "reboot", "delete", "save",
    "disable_onu", "enable_onu", "shutdown_onu", "no_shutdown_onu",
})
_PORT_ACTIONS = frozenset({"shutdown", "enable", "reset", "save"})


def _validate_action(params: Any, target: str) -> tuple[dict, str]:
    if not isinstance(params, dict):
        raise ValueError("params must be an object")
    if target not in ("onu", "port"):
        raise ValueError("invalid action target")
    olt = params.get("olt")
    action = params.get("action")
    user = params.get("user")
    operation_id = params.get("operation_id")
    if not isinstance(olt, str) or not _OLT_NAME.fullmatch(olt) or not olt.strip():
        raise ValueError("valid OLT name is required")
    if not isinstance(action, str) or action not in (_ONU_ACTIONS if target == "onu" else _PORT_ACTIONS):
        raise ValueError("unsupported action")
    if not isinstance(user, str) or not user.strip() or len(user) > 128:
        raise ValueError("valid operator identity is required")
    if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
        raise ValueError("operation_id must be 8-96 safe characters")

    clean = {"olt": olt.strip(), "action": action, "user": user.strip(),
             "operation_id": operation_id, "target": target}
    if target == "onu":
        onu = params.get("onu_addr")
        match = _ONU.fullmatch(onu) if isinstance(onu, str) else None
        if not match:
            raise ValueError("valid ONU interface is required")
        clean.update({"onu_addr": onu, "olt_port": f"gpon-olt_{match.group(1)}",
                      "onu_id": int(match.group(2))})
    else:
        port = params.get("olt_port")
        if not isinstance(port, str) or not _OLT_PORT.fullmatch(port):
            raise ValueError("valid GPON OLT port is required")
        clean.update({"olt_port": port})
    return clean, operation_id


def _run_action_sync(data: dict) -> dict:
    """Build vendor-specific commands and execute only inside Connection Service."""
    from olt_driver import get_olt_config, olt_run_write
    from routes.diag import _build_action_cmds, _raise_if_error

    cfg = get_olt_config(data["olt"])
    cmds = _build_action_cmds(
        cfg, data["action"],
        data.get("onu_addr"),
        data["olt_port"],
        data.get("onu_id"),
        [],
    )
    if cmds is None:
        raise ValueError("action is not supported for this target")
    timeout = 90 if data["action"] == "save" else 30
    outputs = olt_run_write(data["olt"], cmds, timeout, checked=True, cfg=cfg)
    _raise_if_error(outputs)
    try:
        from logger import audit
        audit(data["user"], f"{data['target']}_action:{data['action']}",
              data["olt"], data.get("onu_addr") or data["olt_port"])
    except Exception:
        pass
    return {"http_status": 200, "result": "\n".join(o for o in outputs or [] if o)}


async def execute_action(params: dict, ledger, *, target: str) -> dict:
    data, operation_id = _validate_action(params, target)
    payload = {k: v for k, v in data.items() if k != "operation_id"}
    async def run() -> dict:
        return await asyncio.to_thread(_run_action_sync, data)
    result = await ledger.execute(
        operation_id, payload, run,
        operation_type=f"{target}_action",
        metadata={"olt": data["olt"],
                  "target": data.get("onu_addr") or data["olt_port"],
                  "actor": data["user"], "action": data["action"]},
    )
    result["operation_id"] = operation_id
    return result


async def onu_action(params: dict, ledger) -> dict:
    return await execute_action(params, ledger, target="onu")


async def port_action(params: dict, ledger) -> dict:
    return await execute_action(params, ledger, target="port")


def _validate_flap(params: Any) -> tuple[dict, str]:
    if not isinstance(params, dict):
        raise ValueError("params must be an object")
    olt = params.get("olt")
    onu = params.get("onu_addr")
    ports = params.get("ports")
    user = params.get("user")
    operation_id = params.get("operation_id")
    if not isinstance(olt, str) or not _OLT_NAME.fullmatch(olt) or not olt.strip():
        raise ValueError("valid OLT name is required")
    if not isinstance(onu, str) or not _ONU.fullmatch(onu):
        raise ValueError("valid ONU interface is required")
    if not isinstance(ports, list) or not 1 <= len(ports) <= 4:
        raise ValueError("ports must contain 1-4 Ethernet port numbers")
    normalized = []
    for port in ports:
        if isinstance(port, bool) or str(port) not in {"1", "2", "3", "4"}:
            raise ValueError("Ethernet ports must be selected from 1, 2, 3, 4")
        value = str(port)
        if value in normalized:
            raise ValueError("duplicate Ethernet port")
        normalized.append(value)
    if not isinstance(user, str) or not user.strip() or len(user) > 128:
        raise ValueError("valid operator identity is required")
    if not isinstance(operation_id, str) or not _OPERATION_ID.fullmatch(operation_id):
        raise ValueError("operation_id must be 8-96 safe characters")
    raw_no_unlock = params.get("no_unlock")
    if raw_no_unlock is not None and not isinstance(raw_no_unlock, bool):
        raise ValueError("no_unlock must be a boolean")
    raw_mode = params.get("mode")
    if raw_mode is None:
        mode = "lock" if raw_no_unlock else "flap"
    else:
        if not isinstance(raw_mode, str) or raw_mode not in {"flap", "lock", "unlock"}:
            raise ValueError("mode must be one of: flap, lock, unlock")
        if raw_no_unlock is True and raw_mode != "lock":
            raise ValueError("no_unlock=true conflicts with mode")
        mode = raw_mode
    match = _ONU.fullmatch(onu)
    return {
        "olt": olt.strip(), "onu_addr": onu,
        "olt_port": f"gpon-olt_{match.group(1)}",
        "ports": normalized, "mode": mode,
        "user": user.strip(),
        "operation_id": operation_id,
    }, operation_id


def _run_flap_sync(data: dict) -> dict:
    """Manage ETH port state: 'flap' (lock->1s->unlock), 'lock', or 'unlock'."""
    import logging
    import time
    from olt_driver import get_olt_config, olt_run_write, cmd as vcmd
    from routes.diag import _raise_if_error

    log = logging.getLogger(__name__)
    mode = data.get("mode") or ("lock" if data.get("no_unlock") else "flap")
    if mode not in {"flap", "lock", "unlock"}:
        raise ValueError("mode must be one of: flap, lock, unlock")
    cfg = get_olt_config(data["olt"])
    vendor = cfg["vendor"]
    config_prompt = "config" if vendor == "huawei" else "(config)#"
    management_prompt = "pon-onu-mng"
    prompt = cfg["prompt"]
    if vendor == "zte_c620":
        config_prompt = management_prompt = prompt
    enter_config = vcmd(cfg, "conf_t")
    enter_management = f"pon-onu-mng {data['onu_addr']}"

    lock_cmds = [(enter_config, config_prompt), (enter_management, management_prompt)]
    unlock_cmds = [(enter_config, config_prompt), (enter_management, management_prompt)]
    for port in data["ports"]:
        lock_cmds.append((f"interface eth eth_0/{port} state lock", management_prompt))
        unlock_cmds.append((f"interface eth eth_0/{port} state unlock", management_prompt))
    lock_cmds.extend([("!", prompt), ("exit", prompt)])
    unlock_cmds.extend([("!", prompt), ("exit", prompt)])

    if mode == "lock":
        lock_outputs = []
        lock_error = None
        try:
            lock_outputs = olt_run_write(
                data["olt"], lock_cmds, 30, checked=True, cfg=cfg) or []
            _raise_if_error(lock_outputs)
        except Exception as exc:
            lock_error = exc
            log.warning("ONU eth lock failed for %s %s: %r",
                        data["olt"], data["onu_addr"], exc)

        try:
            from logger import audit
            audit(data["user"], "port_action:eth_lock", data["olt"],
                  f"onu={data['onu_addr']} ports={data['ports']} mode=lock",
                  result=("lock_failed" if lock_error else "completed"))
        except Exception:
            pass

        combined = "\n".join(str(output) for output in (lock_outputs or []) if output)
        if lock_error:
            return {"http_status": 502, "result": combined,
                    "message": "lock failed; verify ONU Ethernet port state"}
        return {"http_status": 200, "result": combined}

    if mode == "unlock":
        unlock_outputs = []
        unlock_error = None
        try:
            unlock_outputs = olt_run_write(
                data["olt"], unlock_cmds, 30, checked=True, cfg=cfg) or []
            _raise_if_error(unlock_outputs)
        except Exception as exc:
            unlock_error = exc
            log.warning("ONU eth unlock failed for %s %s: %r",
                        data["olt"], data["onu_addr"], exc)

        try:
            from logger import audit
            audit(data["user"], "port_action:eth_unlock", data["olt"],
                  f"onu={data['onu_addr']} ports={data['ports']} mode=unlock",
                  result=("unlock_failed" if unlock_error else "completed"))
        except Exception:
            pass

        combined = "\n".join(str(output) for output in (unlock_outputs or []) if output)
        if unlock_error:
            return {"http_status": 502, "result": combined,
                    "message": "unlock failed; verify ONU Ethernet port state"}
        return {"http_status": 200, "result": combined}

    lock_outputs = []
    lock_error = None
    unlock_outputs = []
    unlock_error = None
    try:
        try:
            lock_outputs = olt_run_write(
                data["olt"], lock_cmds, 30, checked=True, cfg=cfg) or []
            _raise_if_error(lock_outputs)
        except Exception as exc:
            # The OLT may have applied only part of the lock sequence.
            lock_error = exc
            log.warning("ONU flap lock failed for %s %s: %r",
                        data["olt"], data["onu_addr"], exc)
        time.sleep(1)
    finally:
        try:
            unlock_outputs = olt_run_write(
                data["olt"], unlock_cmds, 30, checked=True, cfg=cfg) or []
            _raise_if_error(unlock_outputs)
        except Exception as exc:
            unlock_error = exc
            log.error("ONU flap unlock failed for %s %s ports=%s: %r",
                      data["olt"], data["onu_addr"], data["ports"], exc)

    try:
        from logger import audit
        audit(data["user"], "port_action:flap", data["olt"],
              f"onu={data['onu_addr']} ports={data['ports']} pause=1s",
              result=("unlock_failed" if unlock_error else
                      "lock_failed_unlock_attempted" if lock_error else "completed"))
    except Exception:
        pass

    combined = "\n".join(
        str(output) for output in (lock_outputs or []) + (unlock_outputs or []) if output)
    if unlock_error:
        return {"http_status": 500, "result": combined,
                "message": "unlock failed; verify ONU Ethernet port state manually"}
    if lock_error:
        return {"http_status": 502, "result": combined,
                "message": "lock failed; unlock was attempted; verify ONU Ethernet port state"}
    return {"http_status": 200, "result": combined}


async def onu_flap(params: dict, ledger) -> dict:
    data, operation_id = _validate_flap(params)
    payload = {k: v for k, v in data.items() if k != "operation_id"}

    async def run() -> dict:
        return await asyncio.to_thread(_run_flap_sync, data)

    action_name = {"flap": "flap", "lock": "eth_lock", "unlock": "eth_unlock"}[data["mode"]]
    result = await ledger.execute(
        operation_id, payload, run, operation_type="onu_flap",
        metadata={"olt": data["olt"], "target": data["onu_addr"],
                  "actor": data["user"], "action": action_name,
                  "ports": data["ports"], "mode": data["mode"]},
    )
    result["operation_id"] = operation_id
    return result
