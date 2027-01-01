"""Typed read-only copy-source discovery for one OLT GPON port."""
from __future__ import annotations

import asyncio
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from olt_rpc.onu_select import select_port_onus

_OLT_RE = re.compile(r"^[^\x00-\x1f\x7f-\x9f]{1,128}$")
_PORT_RE = re.compile(r"^gpon-olt_\d+/\d+/\d+$")
_USER_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,64}$")
_TASK_RE = re.compile(r"^[A-Fa-f0-9-]{8,36}$")


def validate_read_port(params: Any) -> tuple[str, str, str, str, str]:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = params.get("olt")
    port = params.get("olt_port")
    phase_filter = params.get("phase_filter", "all")
    user = params.get("user", "")
    task_id = params.get("task_id") or uuid.uuid4().hex[:8]
    if not isinstance(olt, str) or not _OLT_RE.fullmatch(olt) or not olt.strip():
        raise ValueError("valid OLT name is required")
    if not isinstance(port, str) or not _PORT_RE.fullmatch(port):
        raise ValueError("valid GPON OLT port is required")
    if phase_filter not in ("all", "not_working"):
        raise ValueError("phase_filter must be all or not_working")
    if not isinstance(user, str) or (user and not _USER_RE.fullmatch(user)):
        raise ValueError("invalid user")
    if not isinstance(task_id, str) or not _TASK_RE.fullmatch(task_id):
        raise ValueError("invalid task_id")
    return olt.strip(), port, phase_filter, user, task_id


def _emit(relay, user: str, task_id: str, msg: str, *,
          done: bool = False, error: str = "", onus=None, errors=None) -> None:
    if relay is None:
        return
    payload = {"task_id": task_id, "msg": msg, "done": done, "error": error}
    if onus is not None:
        payload["onus"] = onus
    if errors is not None:
        payload["errors"] = errors
    try:
        relay.emit("copy_read_progress", payload,
                   to=f"user:{user}" if user else "operators")
    except Exception:
        # Redis notification failure must not abort read-only device work.
        pass


def port_config_groups(cfg, selected, profiles, emit):
    """Submit at most two reads at once, only on an already warm pool."""
    from olt_service.ownership import assert_flask_direct_olt_access_allowed
    assert_flask_direct_olt_access_allowed()
    from connection_manager import cm

    total = len(selected)
    emit(f'🔍 Читаем конфиги {total} ONU...')
    index = 0
    while index < total:
        paired = index + 1 < total and cm.idle_olt_sessions(cfg.get('host', '')) >= 2
        group = []
        for onu_id, info in selected[index:index + (2 if paired else 1)]:
            index += 1
            emit(f'[{index}/{total}] {info["sn"]}...')
            group.append((onu_id, info['sn'], profiles.get(onu_id, 'line simple')))
        yield group


def _read_port_sync(olt_name: str, olt_port: str, phase_filter: str,
                    user: str, task_id: str, relay=None) -> dict:
    import logging
    import re
    import snmp_first
    from olt_driver import get_olt_config, olt_run
    from routes.copy_onu import (_olt_port_cmd, _is_c620,
                                 _get_onu_full_config)
    log = logging.getLogger(__name__)
    try:
        cfg = get_olt_config(olt_name)
        prompt = cfg["prompt"]
        _emit(relay, user, task_id,
              f"📡 Чтение состояния порта {olt_port} (SNMP)...")
        snmp_state_map = {}
        try:
            states = snmp_first.port_states(cfg, olt_port, for_copy=True)
        except Exception as exc:
            log.warning("ONU read SNMP state lookup failed: %s", type(exc).__name__)
            states = []
        for state in states or []:
            try:
                lead = int(state["idx"].rsplit(":", 1)[-1])
                snmp_state_map[lead] = state
            except (KeyError, TypeError, ValueError):
                continue

        _emit(relay, user, task_id, "📋 Чтение конфигурации порта...")
        port_outputs = olt_run(
            olt_name, [(_olt_port_cmd(cfg, olt_port), prompt)], 120, cfg=cfg)
        port_raw = port_outputs[0] if port_outputs else ""
        sn_map = {
            match.group(1): {"type": match.group(2), "sn": match.group(3)}
            for match in re.finditer(
                r"onu\s+(\d+)\s+type\s+(\S+)\s+sn\s+(\S+)", port_raw)
        }
        profile_map = {
            match.group(1): match.group(2).strip()
            for match in re.finditer(
                r"(?<![\w-])onu\s+(\d+)\s+profile\s+(.+)", port_raw)
        }
        default_type = "1ETH-bridge" if _is_c620(cfg) else "CDATA"
        for lead, state in snmp_state_map.items():
            key = str(lead)
            if key not in sn_map and state.get("sn"):
                sn_map[key] = {"type": default_type, "sn": state["sn"]}
            elif key in sn_map and state.get("sn"):
                sn_map[key]["sn"] = state["sn"]

        state_raw = ""
        if not states and phase_filter != "all":
            outputs = olt_run(
                olt_name, [(f"sh gpon onu state {olt_port}", prompt)], 30, cfg=cfg)
            state_raw = outputs[0] if outputs else ""
        allowed_ids, warning = select_port_onus(phase_filter, sn_map, states, state_raw)
        selected = [(key, value) for key, value in sn_map.items() if key in allowed_ids]
        onus, errors = [], [warning] if warning else []

        def read_one(args):
            return _get_onu_full_config(olt_name, cfg, olt_port, *args, port_raw)

        def progress(msg):
            _emit(relay, user, task_id, msg)

        # Reuse the RPC worker and start one helper only on the first pair.
        with ThreadPoolExecutor(max_workers=1) as worker:
            for group in port_config_groups(cfg, selected, profile_map, progress):
                if len(group) == 2:
                    first = worker.submit(read_one, group[0])
                    second = read_one(group[1])
                    configs = [first.result(), second]
                else:
                    configs = [read_one(group[0])]
                for (onu_id, sn, _), config in zip(group, configs):
                    if config:
                        onus.append(config)
                    else:
                        errors.append(f"onu {onu_id} sn {sn}: конфиг пустой")
        return {"task_id": task_id, "onus": onus, "errors": errors}
    except Exception as exc:
        log.exception("service ONU port read failed")
        message = f"Ошибка чтения ({type(exc).__name__})"
        return {"task_id": task_id, "onus": [], "errors": [message], "error": message}


async def read_port(params: dict, event_relay=None) -> dict:
    olt, port, phase_filter, user, task_id = validate_read_port(params)
    return await asyncio.to_thread(
        _read_port_sync, olt, port, phase_filter, user, task_id, event_relay)
