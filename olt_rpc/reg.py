"""Typed registration-workflow reads executed by the OLT Connection Service."""
from __future__ import annotations

import asyncio
import re
from typing import Any

_OLT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_. -]{0,127}$")
_VLAN_RE = re.compile(r"^[0-9]{1,4}$")


def _olt(value: Any) -> str:
    if not isinstance(value, str) or not _OLT_RE.fullmatch(value.strip()):
        raise ValueError("valid OLT name is required")
    return value.strip()


def _port(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("valid GPON OLT port is required")
    value = re.sub(r"(?<![\w-])([a-z]*pon)_olt-(?=\d)", r"\1-olt_", value.strip(), flags=re.I)
    if not re.fullmatch(r"gpon-olt_\d+/\d+/\d+", value):
        raise ValueError("valid GPON OLT port is required")
    return value


def _sn(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("valid ONU serial number is required")
    value = value.strip()
    if not re.fullmatch(r"[A-Za-z0-9]{4,32}", value):
        raise ValueError("valid ONU serial number is required")
    return value


def _free_lead_sync(olt_name: str, olt_port: str) -> dict:
    from olt_driver import get_olt_config, olt_run, cmd
    from parsers import parse_free_lead

    cfg = get_olt_config(olt_name)
    community = cfg.get("community", "")
    if community and cfg.get("vendor", "zte") in ("zte", "zte_c620"):
        try:
            from snmp import get_free_lead_snmp_sync
            lead = get_free_lead_snmp_sync(
                cfg["host"], community, olt_port, timeout=5.0)
            if lead is not None:
                return {"lead": lead, "source": "snmp"}
        except Exception:
            # Preserve the route's established SNMP-first/Telnet-fallback behavior.
            pass
    output = olt_run(
        olt_name, [(cmd(cfg, "onu_state", olt_port=olt_port), cfg["prompt"])],
        15, cfg=cfg)
    return {"lead": parse_free_lead(output[0] if output else ""),
            "source": "telnet"}


def _check_replace_sync(olt_name: str, replace_sn: str,
                        target_vlan: str, selected_port: str) -> dict:
    from olt_driver import get_olt_config, olt_run, cmd
    cfg = get_olt_config(olt_name)
    prompt = cfg["prompt"]

    outputs = olt_run(
        olt_name, [(f"sh gpon onu by sn {replace_sn}", prompt)], 15, cfg=cfg)
    raw = outputs[0] if outputs else ""
    found = list(dict.fromkeys(re.findall(r"gpon-onu_\d+/\d+/\d+:\d+", raw)))
    if not found:
        return {"found": [], "config_vlans": [], "vlan_match": True}

    same_port = [
        onu for onu in found
        if onu.startswith("gpon-onu_" + selected_port.removeprefix("gpon-olt_") + ":")
    ] if selected_port else []
    candidates = same_port if same_port else found
    target_onu = candidates[0]

    if cfg.get("vendor") == "zte_c620":
        details = olt_run(
            olt_name,
            [(cmd(cfg, "run_onu", onu=target_onu), prompt),
             (cmd(cfg, "run_vport", onu=target_onu), prompt)],
            20, cfg=cfg)
        config_raw = "\n".join(item for item in details if item and item.strip())
    else:
        details = olt_run(
            olt_name, [(f"sh onu running config {target_onu}", prompt)],
            15, cfg=cfg)
        config_raw = details[0] if details else ""

    patterns = (
        r"vlan\s+\S+\s+gemport\s+\d+\s+(?:cos\s+\d+\s+)?vlan\s+(\d+)",
        r"vlan-filter\s+ethuni\s+\S+\s+pri\s+\d+\s+vlan\s+(\d+)",
        r"onu-vlan\s+ethuni\s+\S+\s+up-mode\s+add\s+up-pri\s+\d+\s+up-vlan\s+(\d+)",
        r"service-port\s+\d+\s+vport\s+\d+\s+user-vlan\s+(\d+)",
        r"service-port\s+\d+\s+user-vlan\s+(?:\S+\s+)?vlan\s+(\d+)",
        r"def-vlan\s+(\d+)",
    )
    config_vlans = list(dict.fromkeys(
        value for pattern in patterns
        for value in re.findall(pattern, config_raw, re.I)
    ))
    vlan_match = (not config_vlans or not target_vlan or
                  all(value == target_vlan for value in config_vlans))
    return {
        "found": found, "same_port": same_port, "target_onu": target_onu,
        "config_raw": config_raw, "config_vlans": config_vlans,
        "vlan_match": vlan_match,
    }


async def free_lead(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = _olt(params.get("olt"))
    port = _port(params.get("olt_port"))
    return await asyncio.to_thread(_free_lead_sync, olt, port)


async def check_replace(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = _olt(params.get("olt"))
    sn = _sn(params.get("replace_sn"))
    vlan = params.get("target_vlan", "")
    if vlan not in (None, ""):
        vlan = str(vlan).strip()
        if not _VLAN_RE.fullmatch(vlan) or not (1 <= int(vlan) <= 4094):
            raise ValueError("target_vlan must be between 1 and 4094")
    else:
        vlan = ""
    selected_port = params.get("selected_port", "")
    if selected_port:
        selected_port = _port(selected_port)
    return await asyncio.to_thread(
        _check_replace_sync, olt, sn, vlan, selected_port)


# Delta 4D5B: profile/VLAN discovery and ONU auto-detection reads.

_PROFILE_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")


def _profile(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("valid profile name is required")
    value = value.strip()
    if not _PROFILE_RE.fullmatch(value):
        raise ValueError("valid profile name is required")
    return value


def _parse_remote_profiles(raw: str) -> list[str]:
    profiles = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line or line.startswith("-"):
            continue
        low = line.lower()
        if low.startswith(("%error", "invalid input", "error:")) or line.endswith(("#", ">")):
            continue
        match = re.match(r"^profile(?:\s+name)?\s*:\s*(\S+)$", line, re.I)
        if match:
            profiles.append(match.group(1))
            continue
        if low.startswith("profile"):
            continue
        if " " in line:
            if any(word in low for word in ("not found", "ambiguous", "unknown", "no ", "total")):
                continue
            profiles.append(line.split()[0])
        else:
            profiles.append(line)
    return profiles


def _extract_profile_vlan(raw: str) -> str:
    patterns = (
        r"def-vlan\s+(\d+)",
        r"service\s+\S+\s+gemport\s+\d+\s+vlan\s+(\d+)",
        r"service\s+\S+\s+gemport\s+\d+\s+\S+\s+\S+\s+vlan\s+(\d+)",
        r"vlan-filter\s+ethuni\s+\S+\s+pri\s+\d+\s+vlan\s+(\d+)",
        r"\bvlan\s+(\d{2,4})\b",
    )
    for pattern in patterns:
        match = re.search(pattern, raw or "", re.I)
        if match:
            vlan = int(match.group(1))
            if 1 <= vlan <= 4094:
                return str(vlan)
    return ""


def _get_profile_vlan(olt_name: str, profile: str, cfg: dict) -> str:
    if not profile:
        return ""
    from olt_driver import olt_run
    try:
        output = olt_run(
            olt_name,
            [(f"sh pon onu-profile gpon remote {profile} cfg", cfg["prompt"])],
            10, cfg=cfg)
        return _extract_profile_vlan(output[0] if output else "")
    except Exception:
        return ""


def _profiles_sync(olt_name: str) -> dict:
    from olt_driver import get_olt_config, olt_run, cmd
    from olt_profiles import get_profiles_cached, usable_profile_names, parse_onu_types
    cfg = get_olt_config(olt_name)
    cached = get_profiles_cached(olt_name)
    profiles = usable_profile_names(cached, cfg.get("vendor") == "zte_c620")
    if profiles:
        return {"profiles": profiles, "source": "oxidized"}
    if cfg.get("vendor") == "zte_c620":
        output = olt_run(
            olt_name, [(cmd(cfg, "onu_types"), cfg["prompt"])], 20, cfg=cfg)
        return {"profiles": sorted(parse_onu_types(output[0] if output else "")),
                "source": "telnet"}
    output = olt_run(
        olt_name, [("show pon onu-profile gpon remote", cfg["prompt"])],
        15, cfg=cfg)
    return {"profiles": _parse_remote_profiles(output[0] if output else ""),
            "source": "telnet"}


def _c620_vlan_sync(olt_name: str) -> tuple[str, str]:
    from db import load_settings
    from olt_profiles import vlan_by_name
    settings = load_settings()
    wanted = (settings.get("reg_vlan_name") or "PPPOE").strip()
    telnet_cmd = settings.get("c620_vlan_cmd")
    telnet_cmd = ("show running-config-vlan", "show vlan") if telnet_cmd is None else str(telnet_cmd).strip()
    return vlan_by_name(olt_name, wanted, telnet_cmd)


def _vlan_from_profile_sync(olt_name: str, profile: str) -> dict:
    from olt_driver import get_olt_config
    from olt_profiles import get_profiles_cached
    cached = get_profiles_cached(olt_name)
    if profile in cached and (cached[profile] or {}).get("vlan"):
        return {"vlan": cached[profile]["vlan"], "source": "oxidized"}
    cfg = get_olt_config(olt_name)
    if cfg.get("vendor") == "zte_c620":
        vlan, source = _c620_vlan_sync(olt_name)
        return {"vlan": vlan, "source": source or "none"}
    return {"vlan": _get_profile_vlan(olt_name, profile, cfg),
            "source": "telnet"}


def _detect_sync(olt_name: str, sn: str) -> dict:
    from olt_driver import get_olt_config, olt_run, cmd
    from olt_profiles import get_profiles_cached, usable_profile_names
    result = {
        "onu_type": "",
        "line_profile": "ZTEG-F620G" if sn.upper().startswith("ZTEGC") else "CDATA",
        "service_profile": "",
        "profiles": [],
        "vlan": "",
    }
    if not olt_name:
        return result
    try:
        cfg = get_olt_config(olt_name)
        cached = get_profiles_cached(olt_name)
        profiles = usable_profile_names(cached, cfg.get("vendor") == "zte_c620")
        if profiles:
            pass
        elif cfg.get("vendor") == "zte_c620":
            from olt_profiles import parse_onu_types
            output = olt_run(
                olt_name, [(cmd(cfg, "onu_types"), cfg["prompt"])], 20, cfg=cfg)
            profiles = sorted(parse_onu_types(output[0] if output else ""))
        else:
            output = olt_run(
                olt_name, [("show pon onu-profile gpon remote", cfg["prompt"])],
                15, cfg=cfg)
            profiles = _parse_remote_profiles(output[0] if output else "")
        result["profiles"] = profiles

        if cfg.get("vendor") == "zte_c620":
            wanted = "4ETH-bridge" if sn.upper().startswith("ZTEGC") else "1ETH-bridge"
            onu_type = wanted if (not profiles or wanted in profiles) else profiles[0]
            has_service = bool(cached) and (cached.get(onu_type) or {}).get("kind", "service") == "service"
            line_profile = "XGPON" if onu_type.upper().startswith("XGPON") else "GPON"
            result.update({
                "onu_type": onu_type,
                "line_profile": line_profile,
                "service_profile": onu_type if has_service else "",
            })
            try:
                vlan, source = _c620_vlan_sync(olt_name)
                if vlan:
                    result["vlan"] = vlan
                    result["vlan_source"] = source
            except Exception:
                pass
            return result

        # Keep the existing SN-prefix matching/fallback order.
        hints = {
            "ZTEGC": ["620", "bridge-620", "f620"],
            "ZTEG": ["cdata", "cdata-bridge"],
            "HWTC": ["cdata", "cdata-bridge"],
            "GPON": ["cdata", "cdata-bridge"],
        }
        wanted = next((words for prefix, words in hints.items()
                       if sn.upper().startswith(prefix)), None)
        service_profile = ""
        if profiles:
            if wanted:
                for word in wanted:
                    service_profile = next((p for p in profiles if p.lower() == word.lower()), "")
                    if service_profile:
                        break
                if not service_profile:
                    for word in wanted:
                        service_profile = next((p for p in profiles if word.lower() in p.lower()), "")
                        if service_profile:
                            break
            if not service_profile:
                for word in ("cdata", "cdata-bridge"):
                    service_profile = next((p for p in profiles if p.lower() == word), "")
                    if service_profile:
                        break
                if not service_profile:
                    for word in ("cdata", "cdata-bridge"):
                        service_profile = next((p for p in profiles if word in p.lower()), "")
                        if service_profile:
                            break
            if not service_profile:
                service_profile = profiles[0]
        result["service_profile"] = service_profile
        if service_profile:
            if cached and service_profile in cached and (cached[service_profile] or {}).get("vlan"):
                result["vlan"] = cached[service_profile]["vlan"]
            else:
                result["vlan"] = _get_profile_vlan(olt_name, service_profile, cfg)
    except Exception:
        # Match the route's established partial-result behavior on device errors.
        pass
    return result


async def profiles(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    return await asyncio.to_thread(_profiles_sync, _olt(params.get("olt")))


async def vlan_from_profile(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = _olt(params.get("olt"))
    raw_profile = params.get("profile", "")
    if raw_profile in (None, ""):
        return {"vlan": ""}
    profile = _profile(raw_profile)
    return await asyncio.to_thread(_vlan_from_profile_sync, olt, profile)


async def detect(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt_value = params.get("olt", "")
    olt = "" if olt_value in (None, "") else _olt(olt_value)
    sn_value = params.get("sn", "")
    if not isinstance(sn_value, str):
        raise ValueError("valid ONU serial number is required")
    sn = sn_value.strip()
    if sn and not re.fullmatch(r"[A-Za-z0-9]{4,32}", sn):
        raise ValueError("valid ONU serial number is required")
    return await asyncio.to_thread(_detect_sync, olt, sn)


# Delta 4D5D-D1: unconfigured ONU discovery is owned by Connection Service.
def _unconfigured_sync(olt_name: str) -> dict:
    from olt_driver import get_olt_config, olt_run, cmd
    from parsers import parse_uncfg_onus, resolve_onu_type
    from db import load_settings

    cfg = get_olt_config(olt_name)
    vendor = cfg.get("vendor", "zte")
    community = cfg.get("community", "")
    model_map = load_settings().get("onu_model_map", [])
    if community and vendor in ("zte", "zte_c620"):
        try:
            from snmp import snmp_uncfg_onus_sync
            rows = snmp_uncfg_onus_sync(cfg["host"], community, timeout=15.0)
            # A successful empty C620 SNMP response is authoritative.
            if rows or vendor == "zte_c620":
                onus = []
                for row in rows:
                    if not row.get("sn"):
                        continue
                    model = row.get("model", "")
                    onus.append({
                        "sn": row["sn"],
                        "port": f"gpon-olt_{row['pon_port']}" if row.get("pon_port") else "",
                        "lead": 0,
                        "onu_iface": "",
                        "model": model,
                        "version": row.get("version", ""),
                        "suggested_type": resolve_onu_type(model, model_map, vendor),
                        "state": "discovered",
                    })
                return {"onus": onus, "source": "snmp"}
        except Exception:
            pass

    outputs = olt_run(
        olt_name, [(cmd(cfg, "uncfg"), cfg["prompt"])], 30, cfg=cfg)
    onus = parse_uncfg_onus(outputs[0] if outputs else "")
    for onu in onus:
        onu["suggested_type"] = resolve_onu_type(
            onu.get("model", ""), model_map, vendor)
    return {"onus": onus, "source": "telnet"}


async def unconfigured(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = _olt(params.get("olt"))
    return await asyncio.to_thread(_unconfigured_sync, olt)
