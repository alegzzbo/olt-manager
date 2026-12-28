"""Typed ONU/OLT state and interface reads owned by the OLT service."""
from __future__ import annotations

import asyncio
import re
import threading
import time
from typing import Any

from olt_service.singleflight import read_once

MAX_STATE_TIME_BATCH = 256
_OFFLINE_TTL = 15
_offline_lock = threading.Lock()
_offline_cache = {}

_OLT_RE = re.compile(r"^[^;\|\x00-\x1f\x7f-\x9f]{1,128}$")
_IDX_RE = re.compile(r"^\d+/\d+/\d+:\d+$")
_ONU_RE = re.compile(r"^gpon-onu_\d+/\d+/\d+:\d+$")
_PORT_RE = re.compile(r"^gpon-olt_\d+/\d+/\d+$")


def _olt(value: Any) -> str:
    if not isinstance(value, str) or not _OLT_RE.fullmatch(value.strip()) or not value.strip():
        raise ValueError("valid OLT name is required")
    return value.strip()


def _indices(value: Any) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_STATE_TIME_BATCH:
        raise ValueError(f"idx_list must be a list of at most {MAX_STATE_TIME_BATCH} indices")
    result = {}
    for item in value:
        if not isinstance(item, str) or not _IDX_RE.fullmatch(item):
            raise ValueError("invalid ONU index")
        result[item] = None
    return list(result)


def _identity(params: Any) -> tuple[str, str]:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = _olt(params.get("olt"))
    onu = params.get("onu")
    if not isinstance(onu, str) or not _ONU_RE.fullmatch(onu):
        raise ValueError("valid canonical ONU interface is required")
    return olt, onu


def _state_all_sync(olt_name: str) -> dict:
    import re as _re
    import snmp_first
    from olt_driver import get_olt_config, olt_run, cmd
    from parsers import parse_onu_state

    cfg = get_olt_config(olt_name)
    states = snmp_first.olt_states(cfg)
    from_snmp = states is not None
    if not from_snmp:
        outs = olt_run(olt_name, [(cmd(cfg, "onu_state", olt_port="").strip(),
                                   cfg["prompt"])], 60, cfg=cfg)
        states = parse_onu_state(outs[0] if outs else "", "")

    idx_re = _re.compile(r"^\d+/(\d+)/(\d+):(\d+)$")
    def key(item):
        match = idx_re.match(item.get("idx", ""))
        return (int(match.group(1)), int(match.group(2)), int(match.group(3))) if match else None

    try:
        from olt_profiles import get_cached_sn_map, get_cached_type_map
        sn_cache = {} if from_snmp else get_cached_sn_map(olt_name)
        type_cache = get_cached_type_map(olt_name)
        for item in states:
            k = key(item)
            if k and k in sn_cache:
                item["sn"] = sn_cache[k]
            if k and k in type_cache:
                item["type"] = type_cache[k]
    except Exception:
        pass

    community = snmp_first.community_of(cfg)
    if community and any(not item.get("sn") for item in states):
        try:
            from snmp import get_all_onus_snmp_sync
            sn_map = get_all_onus_snmp_sync(cfg["host"], community, timeout=10.0)
            for item in states:
                if not item.get("sn"):
                    k = key(item)
                    if k and k in sn_map:
                        item["sn"] = sn_map[k]
        except Exception:
            pass
    return {"states": states}


def _offline_from_history(raw: str) -> str:
    from parsers import parse_onu_detail_info
    _, history = parse_onu_detail_info(raw)
    offline_times = [
        item.get("OfflineTime", "0000-00-00 00:00:00")
        for item in history
        if item.get("OfflineTime", "0000-00-00 00:00:00") != "0000-00-00 00:00:00"
    ]
    return max(offline_times) if offline_times else "N/A"


def _port_state_time_sync(olt_name: str, olt_port: str, indices: list[str]) -> dict:
    from olt_driver import get_olt_config, olt_run
    cfg = get_olt_config(olt_name)
    community = cfg.get("community", "")
    if community and cfg.get("vendor", "zte") in ("zte", "zte_c620"):
        try:
            from snmp import get_port_offline_info_snmp_sync
            offline_map = get_port_offline_info_snmp_sync(
                cfg["host"], community, olt_port, timeout=10.0)
            if offline_map is not None:
                times = {}
                for idx in indices:
                    try:
                        lead = int(idx.rsplit(":", 1)[-1])
                        info = offline_map.get(lead, {})
                        times[idx] = {"time": info.get("time") or "N/A",
                                      "cause": info.get("cause", "")}
                    except Exception:
                        times[idx] = {"time": "N/A", "cause": ""}
                return {"times": times, "source": "snmp"}
        except Exception:
            pass
    if not indices:
        return {"times": {}}
    commands = [(f"sh gpon onu detail-info gpon-onu_{idx}", cfg["prompt"])
                for idx in indices]
    outputs = olt_run(olt_name, commands, max(30, len(commands) * 3), cfg=cfg)
    return {"times": {idx: _offline_from_history(raw)
                      for idx, raw in zip(indices, outputs)},
            "source": "telnet"}


def olt_offline_by_idx(cfg: dict, community: str) -> dict:
    """Share one successful SNMP walk across concurrent and consecutive batches."""
    from snmp import detect_platform_sync, get_olt_offline_info_snmp_sync, _decode_port_ifindex
    from olt_service.ownership import assert_flask_direct_olt_access_allowed
    assert_flask_direct_olt_access_allowed()
    host = cfg["host"]
    key = (host, community, cfg.get("vendor", "zte"))

    def lookup():
        with _offline_lock:
            cached = _offline_cache.get(key)
            if cached and time.monotonic() < cached[0]:
                return cached[1].copy()
        family = "c600" if detect_platform_sync(host, community, 3.0) == "c600" else "c300"
        info = get_olt_offline_info_snmp_sync(host, community, timeout=10.0)
        result = {}
        for (port, lead), value in (info or {}).items():
            stamp = value.get("time") or ""
            idx = f"{_decode_port_ifindex(port, family)}:{lead}"
            result[idx] = stamp if stamp and not stamp.startswith("0000-00-00") else "N/A"
        if result:
            with _offline_lock:
                if len(_offline_cache) >= 16 and key not in _offline_cache:
                    del _offline_cache[min(_offline_cache, key=lambda k: _offline_cache[k][0])]
                _offline_cache[key] = (time.monotonic() + _OFFLINE_TTL, result.copy())
        return result

    return read_once(("olt_offline", *key), lookup)


def _olt_state_time_sync(olt_name: str, indices: list[str]) -> dict:
    from olt_driver import get_olt_config, olt_run
    cfg = get_olt_config(olt_name)
    times = {}
    community = snmp_first_community(cfg)
    if community:
        try:
            by_idx = olt_offline_by_idx(cfg, community)
            times = {idx: by_idx[idx] for idx in indices if idx in by_idx}
        except Exception:
            pass
    rest = [idx for idx in indices if idx not in times]
    if rest:
        commands = [(f"sh gpon onu detail-info gpon-onu_{idx}", cfg["prompt"])
                    for idx in rest]
        outputs = olt_run(olt_name, commands, max(30, len(commands) * 3), cfg=cfg)
        for idx, raw in zip(rest, outputs):
            times[idx] = _offline_from_history(raw)
    return {"times": times}


def snmp_first_community(cfg: dict) -> str:
    import snmp_first
    return snmp_first.community_of(cfg)


def _interface_sync(olt_name: str, interface: str) -> dict:
    from olt_driver import get_olt_config, olt_run
    cfg = get_olt_config(olt_name)
    output = olt_run(olt_name, [(f"sh interface {interface}", cfg["prompt"])],
                     20, cfg=cfg)
    return {"raw": output[0] if output else ""}


async def state_all(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = _olt(params.get("olt"))
    return await asyncio.to_thread(_state_all_sync, olt)


async def port_state_time(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = _olt(params.get("olt"))
    port = params.get("olt_port")
    if not isinstance(port, str) or not _PORT_RE.fullmatch(port):
        raise ValueError("valid GPON OLT port is required")
    indices = _indices(params.get("idx_list", []))
    return await asyncio.to_thread(_port_state_time_sync, olt, port, indices)


async def olt_state_time(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = _olt(params.get("olt"))
    indices = _indices(params.get("idx_list", []))
    return await asyncio.to_thread(_olt_state_time_sync, olt, indices)


async def onu_interface(params: dict) -> dict:
    olt, onu = _identity(params)
    return await asyncio.to_thread(_interface_sync, olt, onu)


async def port_interface(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = _olt(params.get("olt"))
    port = params.get("olt_port")
    if not isinstance(port, str) or not _PORT_RE.fullmatch(port):
        raise ValueError("valid GPON OLT port is required")
    return await asyncio.to_thread(_interface_sync, olt, port)
