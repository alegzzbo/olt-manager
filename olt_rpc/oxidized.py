"""Typed Oxidized duplicate checks/deletes executed by the OLT owner process.

Oxidized HTTP sync and its DB cache remain in Flask: they do not open OLT
sessions. Only operations that poll or modify OLT equipment cross RPC.
"""
from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from typing import Any

_OLT_RE = re.compile(r"^[^;\|\x00-\x1f\x7f-\x9f]{1,128}$")
_IFACE_RE = re.compile(r"^(gpon|epon|xgpon|xpon)-onu_(\d+)/(\d+)/(\d+):(\d+)$", re.I)
_MAX_LOCATIONS = 2048


def _validate_locations(value: Any) -> list[dict]:
    if not isinstance(value, list) or not 1 <= len(value) <= _MAX_LOCATIONS:
        raise ValueError(f"locations must contain 1..{_MAX_LOCATIONS} items")
    result = []
    seen = set()
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("invalid location")
        olt = item.get("olt_name")
        iface = item.get("onu_iface")
        raw_sn = item.get("sn")
        sn = "" if raw_sn is None else raw_sn
        if not isinstance(olt, str) or not _OLT_RE.fullmatch(olt.strip()):
            raise ValueError("invalid OLT name")
        if not isinstance(iface, str) or not _IFACE_RE.fullmatch(iface.strip()):
            raise ValueError("invalid ONU interface")
        if not isinstance(sn, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{0,64}", sn.strip()):
            raise ValueError("invalid serial number")
        key = (olt.strip(), iface.strip().lower())
        if key in seen:
            continue
        seen.add(key)
        result.append({"olt_name": olt.strip(), "onu_iface": iface.strip().lower(),
                       "sn": sn.strip().upper()})
    return result


def _check_sync(locations: list[dict]) -> dict:
    from olt_driver import get_olt_config, olt_run
    from snmp import snmp_onu_states_get
    from parsers import parse_onu_detail_info, onu_status_from_history

    by_olt = defaultdict(list)
    for loc in locations:
        by_olt[loc["olt_name"]].append(loc["onu_iface"])
    results = []

    for olt_name, ifaces in by_olt.items():
        out = []
        try:
            cfg = get_olt_config(olt_name)
            community = cfg.get("snmp_community") or cfg.get("community", "")
            if not community:
                raise ValueError("no SNMP community")
            states = snmp_onu_states_get(cfg["host"], community, ifaces, timeout=10.0)
            state_map = {s["onu_iface"]: s for s in states}
            for iface in ifaces:
                state = state_map.get(iface)
                last = ((state.get("last_online") or state.get("last_offline") or "")
                        if state else "")
                out.append({"olt_name": olt_name, "onu_iface": iface,
                            "status": state.get("status", "not_found") if state else "not_found",
                            "last_change": last})
        except Exception:
            try:
                cfg = get_olt_config(olt_name)
                commands = [(f"sh gpon onu detail-info {iface}", cfg["prompt"])
                            for iface in ifaces]
                raws = olt_run(olt_name, commands, timeout=15 * len(ifaces), cfg=cfg)
                for iface, raw in zip(ifaces, raws):
                    try:
                        info, history = parse_onu_detail_info(raw)
                        status = onu_status_from_history(history, info)
                        out.append({"olt_name": olt_name, "onu_iface": iface,
                                    "status": status["status"],
                                    "last_change": status["last_change"]})
                    except Exception:
                        out.append({"olt_name": olt_name, "onu_iface": iface,
                                    "status": "error", "last_change": ""})
            except Exception as exc:
                out = [{"olt_name": olt_name, "onu_iface": iface,
                        "status": "error", "last_change": "",
                        "error": type(exc).__name__} for iface in ifaces]
        results.extend(out)
    return {"results": results}


def _delete_sync(locations: list[dict]) -> dict:
    from olt_driver import olt_run_write, get_olt_config, cmd as vendor_cmd
    from parsers import OltOutputError

    by_olt = defaultdict(list)
    for loc in locations:
        by_olt[loc["olt_name"]].append(loc["onu_iface"])

    results = []
    for olt_name, ifaces in by_olt.items():
        deleted = []
        bad = []
        try:
            cfg = get_olt_config(olt_name)
            prompt = cfg["prompt"]
            by_port = defaultdict(list)
            for iface in ifaces:
                match = _IFACE_RE.fullmatch(iface)
                if not match:
                    bad.append({"olt_name": olt_name, "onu_iface": iface,
                                "ok": False, "error": "bad format"})
                    continue
                kind, a, b, c, onu_id = match.groups()
                by_port[(f"{a}/{b}/{c}", f"{kind.lower()}-olt_")].append((int(onu_id), iface))
            if not by_port:
                results.extend(bad)
                continue

            commands = [(vendor_cmd(cfg, "conf_t"), prompt)]
            for (port, olt_prefix), entries in by_port.items():
                commands.append((f"interface {olt_prefix}{port}", prompt))
                for onu_id, iface in sorted(entries):
                    commands.append((f"no onu {onu_id}", prompt))
                    deleted.append(iface)
                commands.append(("exit", prompt))
            commands.append(("exit", prompt))

            outputs = olt_run_write(olt_name, commands, timeout=30, checked=True)
            bad_output = next((x for x in outputs or []
                               if isinstance(x, str) and x.startswith("ERROR:")), None)
            if bad_output:
                raise OltOutputError(bad_output)

            write_cmd = vendor_cmd(cfg, "write")
            write_outputs = olt_run_write(
                olt_name, [(write_cmd, prompt)], timeout=90, checked=True)
            bad_write = next((x for x in write_outputs or []
                              if isinstance(x, str) and x.startswith("ERROR:")), None)
            if bad_write:
                raise OltOutputError(bad_write)

            results.extend({"olt_name": olt_name, "onu_iface": iface, "ok": True}
                           for iface in deleted)
            results.extend(bad)
        except Exception as exc:
            results.extend({"olt_name": olt_name, "onu_iface": iface,
                            "ok": False, "error": type(exc).__name__}
                           for iface in ifaces)
    return {"results": results,
            "ok": sum(1 for x in results if x.get("ok")),
            "failed": sum(1 for x in results if not x.get("ok"))}


async def check_duplicates(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    locations = _validate_locations(params.get("locations"))
    return await asyncio.to_thread(_check_sync, locations)


async def delete_duplicates(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    locations = _validate_locations(params.get("items"))
    return await asyncio.to_thread(_delete_sync, locations)
