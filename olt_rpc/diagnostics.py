"""Typed, read-only diagnostics exposed by the standalone OLT service.

No caller-supplied CLI commands or credentials are accepted over RPC. OLT
credentials are resolved locally by olt_driver from the service's DB access.
"""
from __future__ import annotations

import re
from typing import Any

from olt_service.diag_cache import (
    bypass_diag_cache,
    diag_cache,
    host_key,
    is_host_available,
    parse_no_cache_param,
)

_ONU_RE = re.compile(r"^gpon-onu_\d+/\d+/\d+:\d+$")
_OLT_NAME_RE = re.compile(r"^[^\x00-\x1f\x7f-\x9f]{1,128}$")


def _identity(params: dict[str, Any]) -> tuple[str, str]:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = params.get("olt")
    onu = params.get("onu")
    if (not isinstance(olt, str) or not _OLT_NAME_RE.fullmatch(olt)
            or not olt.strip()):
        raise ValueError("valid OLT name is required")
    if not isinstance(onu, str) or not _ONU_RE.fullmatch(onu):
        raise ValueError("valid canonical ONU interface is required")
    return olt.strip(), onu


def _resolve_cfg(olt_name: str) -> dict:
    from olt_driver import get_olt_config
    return get_olt_config(olt_name)


def _optical_sync(olt_name: str, onu: str) -> dict:
    from olt_driver import cmd, olt_run
    from parsers import parse_signals
    import snmp_first

    cfg = _resolve_cfg(olt_name)
    host = host_key(cfg, olt_name)[0]

    def _fetch() -> dict:
        signals = snmp_first.onu_signals(cfg, onu)
        if signals is not None:
            return {"olt": olt_name, "onu": onu, "signals": signals, "source": "snmp"}
        command = cmd(cfg, "signal", onu=onu)
        if not command:
            raise RuntimeError("optical diagnostic is unavailable for this vendor")
        output = olt_run(olt_name, [(command, cfg["prompt"])], 15, cfg=cfg)
        raw = output[0] if output else ""
        return {"olt": olt_name, "onu": onu, "signals": parse_signals(raw), "source": "telnet"}

    return diag_cache.read(
        "onu",
        host,
        ("onu_optical", *host_key(cfg, olt_name), onu),
        _fetch,
        valid=lambda r: isinstance(r, dict) and bool(r.get("signals")),
        available=lambda: is_host_available(host),
    )


def _mac_sync(olt_name: str, onu: str) -> dict:
    from olt_driver import cmd, olt_run
    from parsers import parse_mac_table, _mac_vendor
    import snmp_first

    cfg = _resolve_cfg(olt_name)
    host = host_key(cfg, olt_name)[0]

    def _fetch() -> dict:
        rows = snmp_first.onu_macs(cfg, onu)
        if rows is not None:
            macs = [{**row, "vendor": _mac_vendor(row["mac"]), "source": "snmp"} for row in rows]
            return {"olt": olt_name, "onu": onu, "macs": macs, "source": "snmp"}
        command = cmd(cfg, "mac_table", onu=onu)
        if not command:
            raise RuntimeError("MAC diagnostic is unavailable for this vendor")
        output = olt_run(olt_name, [(command, cfg["prompt"])], 20, cfg=cfg)
        raw = output[0] if output else ""
        macs = [{**row, "vendor": _mac_vendor(row["mac"]), "source": "telnet"}
                for row in parse_mac_table(raw)]
        return {"olt": olt_name, "onu": onu, "macs": macs, "source": "telnet"}

    return diag_cache.read(
        "onu",
        host,
        ("onu_mac", *host_key(cfg, olt_name), onu),
        _fetch,
        valid=lambda r: isinstance(r, dict) and isinstance(r.get("macs"), list),
        available=lambda: is_host_available(host),
    )



def _detail_sync(olt_name: str, onu: str) -> dict:
    """Return the same full ONU diagnostic payload used by the REST API."""
    from olt_driver import cmd, olt_run
    from parsers import (
        OltOnuNotFoundError, OltOutputError,
        parse_onu_detail_info, parse_signals, parse_mac_table, _mac_vendor,
    )
    import snmp_first

    cfg = _resolve_cfg(olt_name)
    host = host_key(cfg, olt_name)[0]

    def _fetch() -> dict:
        detail_command = cmd(cfg, "detail_info", onu=onu)
        if not detail_command:
            raise RuntimeError("ONU detail diagnostic is unavailable for this vendor")
        output = olt_run(olt_name, [(detail_command, cfg["prompt"])], 30, cfg=cfg)
        raw_detail = output[0] if output else ""
        if isinstance(raw_detail, str) and raw_detail.startswith("ERROR:"):
            from connection_manager import OltUnreachable
            if "недоступна" in raw_detail:
                raise OltUnreachable(raw_detail[len("ERROR: "):])
            raise OltOutputError(raw_detail)
        info, history = parse_onu_detail_info(raw_detail)
        if info.get("_olt_error"):
            raise OltOnuNotFoundError(f"OLT: {info['_olt_error']}")

        signals = snmp_first.onu_signals(cfg, onu)
        mac_rows = snmp_first.onu_macs(cfg, onu)
        fallback = []
        if signals is None:
            signal_command = cmd(cfg, "signal", onu=onu)
            if signal_command:
                fallback.append((signal_command, cfg["prompt"]))
        if mac_rows is None:
            mac_command = cmd(cfg, "mac_table", onu=onu)
            if mac_command:
                fallback.append((mac_command, cfg["prompt"]))
        if fallback:
            rows = iter(olt_run(olt_name, fallback, 30, cfg=cfg))
            if signals is None:
                signals = parse_signals(next(rows, ""))
            if mac_rows is None:
                mac_rows = parse_mac_table(next(rows, ""))
        signals = signals or {}
        mac_rows = mac_rows or []
        macs = [{**row, "vendor": _mac_vendor(row["mac"])} for row in mac_rows]

        offline = []
        for event in history:
            raw = event.get("OfflineTime")
            if not raw or raw == "0000-00-00 00:00:00":
                continue
            try:
                import datetime
                parsed = datetime.datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            except (TypeError, ValueError):
                continue
            if parsed.utcoffset() is not None:
                offline.append(parsed)
        last_offline = max(offline).isoformat() if offline else None
        return {"olt": olt_name, "onu": onu, "info": info, "history": history,
                "raw_detail": raw_detail, "last_offline_at": last_offline,
                "signals": signals, "macs": macs}

    return diag_cache.read(
        "onu",
        host,
        ("onu_detail", *host_key(cfg, olt_name), onu),
        _fetch,
        valid=lambda r: isinstance(r, dict) and not (r.get("info") or {}).get("_olt_error"),
        available=lambda: is_host_available(host),
    )

async def optical(params: dict) -> dict:
    import asyncio
    olt, onu = _identity(params)
    with bypass_diag_cache(parse_no_cache_param(params)):
        return await asyncio.to_thread(_optical_sync, olt, onu)


async def mac(params: dict) -> dict:
    import asyncio
    olt, onu = _identity(params)
    with bypass_diag_cache(parse_no_cache_param(params)):
        return await asyncio.to_thread(_mac_sync, olt, onu)


async def olt_status(manager, params: dict) -> dict:
    import asyncio
    snapshot = await asyncio.to_thread(manager.status_snapshot)
    host = params.get("host") if isinstance(params, dict) else None
    if host is None:
        return snapshot
    if not isinstance(host, str) or not host or len(host) > 255 or any(c in host for c in "\r\n\x00"):
        raise ValueError("valid host is required")
    pools = snapshot.get("pools", {})
    return {"host": host, "pool": pools.get(host),
            "health": snapshot.get("health", {}).get(host)}


async def detail(params: dict) -> dict:
    import asyncio
    olt, onu = _identity(params)
    with bypass_diag_cache(parse_no_cache_param(params)):
        return await asyncio.to_thread(_detail_sync, olt, onu)


def _eth_sync(olt_name: str, onu: str) -> dict:
    from olt_driver import cmd, olt_run
    from parsers import parse_eth_interfaces

    cfg = _resolve_cfg(olt_name)
    host = host_key(cfg, olt_name)[0]

    def _fetch() -> dict:
        command = cmd(cfg, "eth_interfaces", onu=onu)
        if not command:
            raise RuntimeError("Ethernet interface diagnostic is unavailable for this vendor")
        output = olt_run(olt_name, [(command, cfg["prompt"])], 15, cfg=cfg)
        raw = output[0] if output else ""
        return {"olt": olt_name, "onu": onu,
                "eth_ifaces": parse_eth_interfaces(raw), "raw": raw}

    return diag_cache.read(
        "onu",
        host,
        ("onu_eth", *host_key(cfg, olt_name), onu),
        _fetch,
        valid=lambda r: bool(r.get("raw")) and not str(r.get("raw", "")).startswith("ERROR:"),
        available=lambda: is_host_available(host),
    )


async def eth(params: dict) -> dict:
    import asyncio
    olt, onu = _identity(params)
    with bypass_diag_cache(parse_no_cache_param(params)):
        return await asyncio.to_thread(_eth_sync, olt, onu)
