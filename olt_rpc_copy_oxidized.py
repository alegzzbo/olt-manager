"""Typed OLT metadata lookup for the Oxidized-backed copy-port reader."""
from __future__ import annotations

import asyncio
import re
from typing import Any

_OLT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_. -]{0,127}$")
_PORT_RE = re.compile(r"^gpon-olt_\d+/\d+/\d+$")


def _validate(params: Any) -> tuple[str, str, str]:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = params.get("olt")
    port = params.get("olt_port")
    phase_filter = params.get("phase_filter", "all")
    if not isinstance(olt, str) or not _OLT_RE.fullmatch(olt) or not olt.strip():
        raise ValueError("valid OLT name is required")
    if not isinstance(port, str) or not _PORT_RE.fullmatch(port):
        raise ValueError("valid GPON OLT port is required")
    if phase_filter not in ("all", "not_working"):
        raise ValueError("invalid phase_filter")
    return olt.strip(), port, phase_filter


def _discover_port_sync(olt_name: str, olt_port: str, phase_filter: str) -> dict:
    """Return parsed metadata only; never expose raw CLI text over RPC."""
    import logging
    import re
    import snmp_first
    from olt_driver import get_olt_config, olt_run
    from routes.copy_onu import _olt_port_cmd, _is_c620

    log = logging.getLogger(__name__)
    cfg = get_olt_config(olt_name)
    prompt = cfg["prompt"]
    try:
        port_states = snmp_first.port_states(cfg, olt_port)
    except Exception as exc:
        log.warning("copy Oxidized port SNMP lookup failed: %s", type(exc).__name__)
        port_states = None

    state_raw = ""
    if port_states is None:
        state_outputs = olt_run(
            olt_name, [(f"sh gpon onu state {olt_port}", prompt)], 30, cfg=cfg)
        state_raw = state_outputs[0] if state_outputs else ""

    port_outputs = olt_run(
        olt_name, [(_olt_port_cmd(cfg, olt_port), prompt)], 60, cfg=cfg)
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

    allowed_ids = set()
    if port_states is not None:
        pairs = []
        for state in port_states or []:
            try:
                pairs.append((str(state["idx"]).rsplit(":", 1)[-1],
                              str(state["phase"]).lower()))
            except (KeyError, TypeError):
                continue
    else:
        pairs = []
        for line in state_raw.splitlines():
            match = re.match(
                r"\s*\d+/\d+/\d+:(\d+)\s+\S+\s+\S+\s+(\S+)",
                line)
            if match:
                pairs.append((match.group(1), match.group(2).lower()))

    for onu_id, phase in pairs:
        if phase_filter == "all" or phase != "working":
            allowed_ids.add(onu_id)
    if not allowed_ids:
        allowed_ids = set(sn_map)

    # Metadata only: no prompt, credentials, command text, or raw device output.
    return {
        "sn_map": sn_map,
        "profile_map": profile_map,
        "allowed_ids": sorted(allowed_ids, key=lambda value: int(value)),
        "vendor": cfg.get("vendor", ""),
    }


async def discover_port(params: dict) -> dict:
    olt, port, phase_filter = _validate(params)
    return await asyncio.to_thread(_discover_port_sync, olt, port, phase_filter)



def _read_port_oxidized_sync(olt_name: str, olt_port: str, phase_filter: str) -> dict:
    """Return ONU identity/state and Oxidized-backed configuration blocks."""
    import logging
    import re
    import snmp_first
    from db import load_settings
    from olt_driver import get_olt_config, olt_run
    from routes.oxidized import _oxidized_get
    from routes.copy_onu import (
        _olt_port_cmd, _canon, _parse_onu_type_lines, _parse_interface_lines,
        _parse_pon_mng_block, _parse_vport_lines, _parse_bind_profiles,
        onu_to_vport,
    )

    log = logging.getLogger(__name__)
    settings = load_settings()
    oxidized_url = (settings.get("oxidized") or {}).get("url", "").strip()
    if not oxidized_url:
        raise RuntimeError("Oxidized URL is not configured")

    cfg = get_olt_config(olt_name)
    prompt = cfg["prompt"]
    try:
        port_states = snmp_first.port_states(cfg, olt_port)
    except Exception as exc:
        log.warning("ONU Oxidized read SNMP state lookup failed: %s", type(exc).__name__)
        port_states = None

    state_raw = ""
    if port_states is None:
        state_outputs = olt_run(
            olt_name, [(f"sh gpon onu state {olt_port}", prompt)], 30, cfg=cfg)
        state_raw = state_outputs[0] if state_outputs else ""

    port_outputs = olt_run(
        olt_name, [(_olt_port_cmd(cfg, olt_port), prompt)], 60, cfg=cfg)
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

    allowed_ids: set[str] = set()
    if port_states is not None:
        pairs = []
        for row in port_states or []:
            try:
                pairs.append((str(row["idx"]).rsplit(":", 1)[-1],
                              str(row["phase"]).lower()))
            except (KeyError, TypeError):
                continue
    else:
        pairs = []
        for line in state_raw.splitlines():
            match = re.match(r"\s*\d+/\d+/\d+:(\d+)\s+\S+\s+\S+\s+(\S+)", line)
            if match:
                pairs.append((match.group(1), match.group(2).lower()))
    for onu_id, phase in pairs:
        if phase_filter == "all" or phase != "working":
            allowed_ids.add(onu_id)
    if not allowed_ids:
        allowed_ids = set(sn_map)

    nodes_response = _oxidized_get(oxidized_url, "/nodes.json", 30)
    nodes = {node["name"]: node.get("group", "") for node in nodes_response.json()}
    group = nodes.get(olt_name, "")
    path = f"/node/fetch/{group}/{olt_name}" if group else f"/node/fetch/{olt_name}"
    oxidized_config = _canon(_oxidized_get(oxidized_url, path, 30).text)

    port_num = olt_port.removeprefix("gpon-olt_")
    onus, errors = [], []
    for onu_id, info in sn_map.items():
        if onu_id not in allowed_ids:
            continue
        onu_full = f"gpon-onu_{port_num}:{onu_id}"
        onu_type_lines = _parse_onu_type_lines(port_raw, onu_id)
        iface_lines = _parse_interface_lines(oxidized_config, onu_full)
        pon_lines = _parse_pon_mng_block(oxidized_config, onu_full)
        vport_lines = _parse_vport_lines(oxidized_config, onu_to_vport(onu_full))
        bind = _parse_bind_profiles(port_raw, onu_id)
        if not onu_type_lines and not iface_lines and not pon_lines and not vport_lines:
            errors.append(f"onu {onu_id} sn {info['sn']}: нет данных в Oxidized")
            continue
        onus.append({
            "onu_id": onu_id, "sn": info["sn"], "type": info["type"],
            "profile": profile_map.get(onu_id, "line simple"),
            "olt_port": olt_port, "onu_port": onu_full,
            "source_olt": olt_name, "onu_type_lines": onu_type_lines,
            "interface_lines": iface_lines, "pon_mng_lines": pon_lines,
            "vport_lines": vport_lines, "bind": bind, "source": "oxidized",
        })
    return {"onus": onus, "errors": errors, "source": "oxidized"}


async def read_port_oxidized(params: dict) -> dict:
    olt, port, phase_filter = _validate(params)
    return await asyncio.to_thread(_read_port_oxidized_sync, olt, port, phase_filter)
