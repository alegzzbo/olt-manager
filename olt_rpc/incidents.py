"""Connection-Service-owned OLT reachability and SNMP incident enrichment."""
from __future__ import annotations

import asyncio
import datetime
import re
import socket
import subprocess
from typing import Any

_OLT_RE = re.compile(r"^[^;|\x00-\x1f\x7f-\x9f]{1,128}$")
_PORT_RE = re.compile(r"^gpon-olt_\d+/\d+/\d+$")
_ONU_RE = re.compile(r"gpon-onu_([0-9]{1,3})/([0-9]{1,3})/([0-9]{1,3}):([0-9]{1,4})")
_IFACE_RE = re.compile(r"^[A-Za-z0-9_./:-]{1,64}$")
_HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.:-]{0,252}$")


def _olt(value: Any) -> str:
    if not isinstance(value, str) or not _OLT_RE.fullmatch(value.strip()):
        raise ValueError("valid OLT name is required")
    return value.strip()


def _window(value: Any, default: int = 15) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 1440:
        raise ValueError("window_min must be between 1 and 1440")
    return value


def _ports(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > 64:
        raise ValueError("ports must contain at most 64 ports")
    out = []
    for port in value:
        if not isinstance(port, str) or ".." in port or not _IFACE_RE.fullmatch(port):
            raise ValueError("invalid OLT port")
        if port not in out:
            out.append(port)
    # The existing incident contract uses OLT-wide SNMP when more than
    # eight GPON ports are affected; preserve that behavior rather than rejecting it.
    if len(out) > 8:
        return [] if any(_PORT_RE.fullmatch(p) for p in out) else out[:8]
    return out


def _host_alive(host: str, timeout: float = 2.0) -> bool:
    if not isinstance(host, str) or not _HOST_RE.fullmatch(host):
        return False
    for port in (23, 22, 80, 443):
        try:
            with socket.create_connection((host, port), timeout=max(.2, min(timeout, 5.0))):
                return True
        except ConnectionRefusedError:
            return True
        except OSError:
            continue
    try:
        return subprocess.run(["ping", "-c", "1", "-W", "2", "--", host],
                              capture_output=True, timeout=5).returncode == 0
    except Exception:
        return False


def _incident_settings() -> dict:
    """Read only the incident thresholds; avoid importing Flask incident workers."""
    try:
        from db import load_settings
        values = (load_settings().get("incidents") or {})
    except Exception:
        values = {}
    try:
        mass_min = max(1, int(values.get("mass_min", 5)))
    except (TypeError, ValueError):
        mass_min = 5
    try:
        mass_ratio = float(values.get("mass_ratio", .6))
        if mass_ratio > 1:
            mass_ratio /= 100
        mass_ratio = min(1.0, max(0.0, mass_ratio))
    except (TypeError, ValueError):
        mass_ratio = .6
    try:
        window_min = int(values.get("window_min", 15))
        if not 1 <= window_min <= 1440:
            window_min = 15
    except (TypeError, ValueError):
        window_min = 15
    return {"mass_min": mass_min, "mass_ratio": mass_ratio,
            "window_min": window_min}


def _summarize(data: dict, since: str, mass_min: int, mass_ratio: float) -> dict:
    causes: dict[str, int] = {}
    for value in (data or {}).values():
        stamp = value.get("time", "")
        if not stamp or stamp < since:
            continue
        cause = value.get("cause") or "Unknown"
        causes[cause] = causes.get(cause, 0) + 1
    total = sum(causes.values())
    out = {"total": total, "causes": causes, "mass": "", "ratio": 0.0}
    if total:
        top, count = max(causes.items(), key=lambda item: item[1])
        out["ratio"] = round(count / total, 2)
        if count >= mass_min and count / total >= mass_ratio:
            out["mass"] = top
    return out


def _since(window_min: int, started_at: str | None = None) -> str:
    if started_at:
        try:
            base = datetime.datetime.strptime(started_at, "%Y-%m-%d %H:%M:%S")
        except (TypeError, ValueError):
            raise ValueError("started_at must use YYYY-MM-DD HH:MM:SS")
    else:
        base = datetime.datetime.now()
    return (base - datetime.timedelta(minutes=window_min)).strftime("%Y-%m-%d %H:%M:%S")


def _enrich_sync(olt: str, ports: list[str], window_min: int,
                 started_at: str | None, timeout: float) -> dict:
    from olt_driver import get_olt_config
    try:
        cfg = get_olt_config(olt)
    except ValueError:
        return {"configured": False, "reach": "unknown_olt", "snmp": None}

    host = cfg.get("host", "")
    reach = "up" if _host_alive(host, timeout) else "down"
    summary = None
    snmp_error = ""
    community = cfg.get("community")
    gpon_ports = [p for p in ports if _PORT_RE.fullmatch(p)]
    non_gpon_only = bool(ports) and not gpon_ports
    if reach == "up" and community and not non_gpon_only and cfg.get("vendor", "zte") in ("zte", "zte_c620"):
        try:
            from snmp import get_port_offline_info_snmp_sync, get_olt_offline_info_snmp_sync
            since = _since(window_min, started_at)
            data = {}
            if gpon_ports:
                snmp_timeout = max(timeout, 5.0)
                for port in gpon_ports:
                    rows = get_port_offline_info_snmp_sync(host, community, port, snmp_timeout)
                    for lead, value in (rows or {}).items():
                        data[(port, lead)] = value
            else:
                snmp_timeout = max(timeout, 10.0)
                data = get_olt_offline_info_snmp_sync(host, community, snmp_timeout)
            settings = _incident_settings()
            summary = _summarize(data, since, settings["mass_min"], settings["mass_ratio"])
        except Exception as exc:
            snmp_error = str(exc)[:250]
    return {"configured": True, "reach": reach, "snmp": summary,
            "snmp_error": snmp_error}


def onus_working_sync(olt: str, ifaces: list[str]) -> bool:
    """Require a fresh working phase for every requested ONU on this OLT."""
    from olt_driver import get_olt_config
    from snmp import snmp_onu_states_get

    if not isinstance(ifaces, list) or not 1 <= len(ifaces) <= 2048:
        raise ValueError("ifaces must contain 1..2048 ONU interfaces")
    for iface in ifaces:
        match = _ONU_RE.fullmatch(iface) if isinstance(iface, str) else None
        if not match or not all(1 <= int(n) <= 255 for n in match.groups()[:3]) or not int(match[4]):
            raise ValueError("invalid GPON ONU interface")
    cfg = get_olt_config(_olt(olt))
    if not cfg.get("community") or cfg.get("vendor", "zte") not in ("zte", "zte_c620"):
        return False
    states = snmp_onu_states_get(cfg["host"], cfg["community"], ifaces, timeout=10.0, phase_only=True)
    return ({s["onu_iface"] for s in states} == set(ifaces)
            and all(s["status"] == "working" for s in states))


def onu_states_sync(olt: str, port: str) -> dict:
    """Фазы ONU порта и время их последнего отключения (SNMP)."""
    from olt_driver import get_olt_config
    from snmp import get_port_states_snmp_sync, get_port_offline_info_snmp_sync

    if not isinstance(port, str) or not _PORT_RE.fullmatch(port):
        raise ValueError("valid GPON OLT port is required")
    cfg = get_olt_config(_olt(olt))
    if not cfg.get("community") or not str(cfg.get("vendor", "zte")).startswith("zte"):
        return {"states": [], "offline": {}}
    states = get_port_states_snmp_sync(cfg["host"], cfg["community"], port)
    offline = get_port_offline_info_snmp_sync(cfg["host"], cfg["community"], port)
    return {"states": states,
            "offline": {str(lead): v.get("time", "") for lead, v in offline.items()}}


async def onu_states(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    return await asyncio.to_thread(onu_states_sync, params.get("olt"), params.get("port"))


async def onus_working(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    result = await asyncio.to_thread(onus_working_sync, params.get("olt"), params.get("ifaces"))
    return {"working": result}


async def olt_enrichment(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = _olt(params.get("olt"))
    ports = _ports(params.get("ports"))
    window = _window(params.get("window_min"), 15)
    started_at = params.get("started_at")
    if started_at is not None and not isinstance(started_at, str):
        raise ValueError("started_at must be a string")
    timeout = params.get("timeout", 2.0)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("timeout must be numeric")
    timeout = max(.2, min(float(timeout), 5.0))
    return await asyncio.to_thread(_enrich_sync, olt, ports, window, started_at, timeout)


async def port_offline_summary(params: dict) -> dict:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = _olt(params.get("olt"))
    port = params.get("olt_port")
    if not isinstance(port, str) or not _PORT_RE.fullmatch(port):
        raise ValueError("valid GPON OLT port is required")
    window_value = params.get("window_min")
    if window_value is None:
        window_value = _incident_settings()["window_min"]
    result = await olt_enrichment({"olt": olt, "ports": [port],
                                   "window_min": _window(window_value, 15),
                                   "timeout": params.get("timeout", 5.0)})
    return {"summary": result.get("snmp"), "reach": result.get("reach"),
            "snmp_error": result.get("snmp_error", "")}



async def host_alive(params: dict) -> dict:
    """Probe only configured OLT or incident-topology switch hosts."""
    import asyncio
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    host = params.get("host")
    if not isinstance(host, str) or not _HOST_RE.fullmatch(host):
        raise ValueError("valid host is required")
    timeout = params.get("timeout", 2.0)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
        raise ValueError("timeout must be numeric")
    timeout = max(0.2, min(float(timeout), 5.0))

    from db import load_settings
    settings = await asyncio.to_thread(load_settings)
    allowed = {
        str(item.get("host") or "").strip()
        for item in settings.get("olts", [])
        if isinstance(item, dict) and item.get("host")
    }
    incident_settings = settings.get("incidents") or {}
    topology = incident_settings.get("topology") or {}
    for item in (topology.get("switches") or {}).values():
        if isinstance(item, dict) and item.get("ip"):
            allowed.add(str(item["ip"]).strip())
    if host not in allowed:
        raise ValueError("host is not present in configured OLT/switch topology")
    alive = await asyncio.to_thread(_host_alive, host, timeout)
    return {"host": host, "alive": bool(alive)}
