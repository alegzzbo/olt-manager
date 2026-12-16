"""Typed, read-only ONU copy-source lookup executed by the OLT owner process.

Only validated OLT names, ONU serial numbers and an optional canonical ONU
interface cross RPC. Device commands are assembled locally from trusted
vendor templates and fixed read-only command patterns.
"""
from __future__ import annotations

import re
from typing import Any


_SN_RE = re.compile(r"^[A-Za-z0-9._:-]{4,64}$")
_ONU_RE = re.compile(r"^gpon-onu_\d+/\d+/\d+:\d+$")
_OLT_RE = re.compile(r"^[^\x00-\x1f\x7f-\x9f]{1,128}$")


def _validate(params: Any) -> tuple[str, list[str], str]:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = params.get("olt")
    sns = params.get("sns")
    force_iface = params.get("force_iface", "")
    if not isinstance(olt, str) or not _OLT_RE.fullmatch(olt) or not olt.strip():
        raise ValueError("valid OLT name is required")
    if not isinstance(sns, list) or not 1 <= len(sns) <= 512:
        raise ValueError("sns must contain 1..512 serial numbers")
    clean = []
    for sn in sns:
        if not isinstance(sn, str) or not _SN_RE.fullmatch(sn.strip()):
            raise ValueError("invalid ONU serial number")
        clean.append(sn.strip().upper())
    if len(set(clean)) != len(clean):
        raise ValueError("duplicate serial numbers are not allowed")
    if force_iface:
        if not isinstance(force_iface, str) or not _ONU_RE.fullmatch(force_iface):
            raise ValueError("invalid force_iface")
    elif not isinstance(force_iface, str):
        raise ValueError("invalid force_iface")
    return olt.strip(), clean, force_iface


def _read_by_sn_sync(olt_name: str, sns: list[str], force_iface: str = "") -> dict:
    # Reuse the established parser/config extraction logic. This module is
    # called only inside the standalone service process, so olt_driver's
    # ConnectionManager singleton is the equipment owner, not a Gunicorn copy.
    from olt_driver import get_olt_config, olt_run
    from routes.copy_onu import _olt_port_cmd, _get_onu_full_config

    cfg = get_olt_config(olt_name)
    prompt = cfg["prompt"]
    onus, errors, conflicts = [], [], []

    for sn in sns:
        try:
            outputs = olt_run(olt_name, [(f"sh gpon onu by sn {sn}", prompt)], 15, cfg=cfg)
            raw = outputs[0] if outputs else ""
            matches = list(dict.fromkeys(re.findall(
                r"gpon-onu_\d+/\d+/\d+:\d+", raw)))
            if not matches:
                errors.append(f"{sn}: не найден на {olt_name}")
                continue
            if len(matches) > 1:
                if force_iface and force_iface in matches:
                    matches = [force_iface]
                else:
                    conflicts.append({
                        "sn": sn, "olt": olt_name, "matches": matches,
                        "reason": f"найден на {len(matches)} портах: {', '.join(matches)}",
                    })
                    continue

            onu_full = matches[0]
            olt_port = "gpon-olt_" + onu_full.replace("gpon-onu_", "").rsplit(":", 1)[0]
            onu_id = onu_full.rsplit(":", 1)[-1]
            port_outputs = olt_run(
                olt_name, [(_olt_port_cmd(cfg, olt_port), prompt)], 30, cfg=cfg)
            port_raw = port_outputs[0] if port_outputs else ""
            profile_match = re.search(
                rf"(?<![\w-])onu\s+{re.escape(onu_id)}\s+profile\s+(.+)", port_raw)
            profile = profile_match.group(1).strip() if profile_match else "line simple"
            config = _get_onu_full_config(
                olt_name, cfg, olt_port, onu_id, sn, profile, port_raw)
            if config:
                onus.append(config)
            else:
                errors.append(f"{sn}: конфиг пустой")
        except Exception as exc:
            # Do not leak credentials, raw device output or exception internals.
            errors.append(f"{sn}: ошибка чтения ({type(exc).__name__})")

    return {"onus": onus, "errors": errors, "conflicts": conflicts}


async def read_by_sn(params: dict) -> dict:
    import asyncio
    olt, sns, force_iface = _validate(params)
    return await asyncio.to_thread(_read_by_sn_sync, olt, sns, force_iface)
