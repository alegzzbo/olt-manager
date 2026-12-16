"""Typed SN/MAC lookup operations for the OLT Connection Service."""
from __future__ import annotations

import asyncio
import re
from typing import Any

_OLT_RE = re.compile(r"^[^;|\x00-\x1f\x7f-\x9f]{1,128}$")
_MAC_RE = re.compile(r"^[0-9a-f]{12}$")
_SN_RE = re.compile(r"^[A-Za-z0-9]{4,32}$")
_FOUND_RE = re.compile(r"gpon-onu_\d+/\d+/\d+:\d+", re.I)


def _olt_name(value: Any) -> str:
    if not isinstance(value, str) or not _OLT_RE.fullmatch(value.strip()):
        raise ValueError("valid OLT name is required")
    return value.strip()


def _search_by_sn_sync(olt: str, sn: str) -> dict:
    from olt_driver import get_olt_config, olt_run
    cfg = get_olt_config(olt)
    outputs = olt_run(
        olt, [(f"sh gpon onu by sn {sn}", cfg["prompt"])], 20, cfg=cfg)
    raw = outputs[0] if outputs else ""
    found = list(dict.fromkeys(_FOUND_RE.findall(raw)))
    return {"found": found, "raw": raw}


def _search_by_mac_sync(olt: str, mac: str) -> dict:
    from olt_driver import get_olt_config
    from snmp import find_onu_by_mac_sync
    cfg = get_olt_config(olt)
    community = cfg.get("community", "")
    if not community or cfg.get("vendor", "zte") not in ("zte", "zte_c620"):
        raise ValueError("MAC search requires SNMP on a supported ZTE OLT")
    rows = find_onu_by_mac_sync(cfg["host"], community, mac, timeout=60.0)
    found = list(dict.fromkeys(
        row["onu_iface"] for row in rows
        if isinstance(row, dict) and isinstance(row.get("onu_iface"), str)))
    return {"found": found, "rows": rows,
            "mac": f"{mac[:4]}.{mac[4:8]}.{mac[8:]}"}


async def search_by_sn(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = _olt_name(params.get("olt"))
    raw_sn = params.get("sn")
    if not isinstance(raw_sn, str) or not _SN_RE.fullmatch(raw_sn.strip()):
        raise ValueError("invalid serial number")
    sn = raw_sn.strip()
    return await asyncio.to_thread(_search_by_sn_sync, olt, sn)


async def search_by_mac(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = _olt_name(params.get("olt"))
    raw = params.get("mac")
    if not isinstance(raw, str):
        raise ValueError("valid MAC address is required")
    mac = re.sub(r"[^0-9a-fA-F]", "", raw).lower()
    if not _MAC_RE.fullmatch(mac):
        raise ValueError("MAC address must contain 12 hexadecimal digits")
    return await asyncio.to_thread(_search_by_mac_sync, olt, mac)
