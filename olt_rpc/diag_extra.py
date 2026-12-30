"""Typed service-owned endpoints for the remaining diagnostic routes."""
from __future__ import annotations

import re
from typing import Any

from olt_service.diag_cache import (
    bypass_diag_cache,
    diag_cache,
    get_diag_cache_ttl,
    host_key,
    is_host_available,
    parse_no_cache_param,
)

_OLT_RE = re.compile(r"^[^\x00-\x1f\x7f-\x9f]{1,128}$")
_ONU_RE = re.compile(r"^gpon-onu_\d+/\d+/\d+:\d+$")
_OID_RE = re.compile(r"^\d+(?:\.\d+){1,127}$")


def _olt(params: dict) -> str:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    name = params.get("olt")
    if not isinstance(name, str) or not _OLT_RE.fullmatch(name) or not name.strip():
        raise ValueError("valid OLT name is required")
    return name.strip()


def _onu(params: dict) -> tuple[str, str]:
    name = _olt(params)
    onu = params.get("onu")
    if not isinstance(onu, str) or not _ONU_RE.fullmatch(onu):
        raise ValueError("valid canonical ONU interface is required")
    return name, onu


def _port(params: dict) -> tuple[str, str]:
    name = _olt(params)
    port = params.get("olt_port")
    if not isinstance(port, str) or not re.fullmatch(r"gpon-olt_\d+/\d+/\d+", port):
        raise ValueError("valid canonical OLT port is required")
    return name, port


def _cfg(name: str) -> dict:
    from olt_driver import get_olt_config
    return get_olt_config(name)


def _raw(output) -> str:
    return output[0] if output else ""


def _onu_config_sync(name: str, onu: str, vport_idx: int) -> dict:
    from olt_driver import cmd, olt_run, onu_to_vport
    cfg = _cfg(name)
    host = host_key(cfg, name)[0]

    def _fetch() -> dict:
        if cfg.get("vendor") == "zte_c620":
            vport = onu_to_vport(onu, vport_idx)
            output = olt_run(name, [
                (cmd(cfg, "run_onu", onu=onu), cfg["prompt"]),
                (cmd(cfg, "run_vport", onu=onu, vport_idx=vport_idx), cfg["prompt"]),
            ], 20, cfg=cfg)
            return {"raw": "\n".join(x for x in output if x and x.strip()),
                    "vport": vport, "vport_idx": vport_idx, "is_c620": True}
        output = olt_run(name, [(f"sh onu running config {onu}", cfg["prompt"])], 15, cfg=cfg)
        return {"raw": _raw(output), "is_c620": False}

    return diag_cache.read(
        "onu",
        host,
        ("onu_config", *host_key(cfg, name), onu, vport_idx),
        _fetch,
        valid=lambda r: bool(r.get("raw")) and not str(r.get("raw", "")).startswith("ERROR:"),
        available=lambda: is_host_available(host),
    )


async def onu_config(params: dict) -> dict:
    import asyncio
    name, onu = _onu(params)
    try:
        idx = int(params.get("vport_idx", 1))
    except (TypeError, ValueError):
        raise ValueError("vport_idx must be an integer from 1 to 64")
    if not 1 <= idx <= 64:
        raise ValueError("vport_idx must be an integer from 1 to 64")
    with bypass_diag_cache(parse_no_cache_param(params)):
        return await asyncio.to_thread(_onu_config_sync, name, onu, idx)


def _iface_config_sync(name: str, onu: str) -> dict:
    from olt_driver import cmd, olt_run
    cfg = _cfg(name)
    host = host_key(cfg, name)[0]

    def _fetch() -> dict:
        command = cmd(cfg, "run_onu", onu=onu) if cfg.get("vendor") == "zte_c620" else f"sh running interface {onu}"
        if not command:
            raise RuntimeError("interface configuration command unavailable")
        output = olt_run(name, [(command, cfg["prompt"])], 15, cfg=cfg)
        return {"raw": _raw(output)}

    return diag_cache.read(
        "onu",
        host,
        ("iface_config", *host_key(cfg, name), onu),
        _fetch,
        valid=lambda r: bool(r.get("raw")) and not str(r.get("raw", "")).startswith("ERROR:"),
        available=lambda: is_host_available(host),
    )


async def iface_config(params: dict) -> dict:
    import asyncio
    name, onu = _onu(params)
    with bypass_diag_cache(parse_no_cache_param(params)):
        return await asyncio.to_thread(_iface_config_sync, name, onu)


def _apply_cfg_sync(name: str, onu: str, iface_lines: list[str], vport_lines: list[str],
                    pon_lines: list[str], vport_idx: int, do_write: bool) -> dict:
    from olt_driver import cmd, olt_run, olt_run_write, onu_to_vport
    from cli_safe import check_cli_line
    cfg = _cfg(name)
    if vport_lines and cfg.get("vendor") != "zte_c620":
        raise ValueError("vport editing is supported only for ZTE C620")
    iface_lines = [check_cli_line(line, "iface_cmds") for line in iface_lines]
    vport_lines = [check_cli_line(line, "vport_cmds") for line in vport_lines]
    pon_lines = [check_cli_line(line, "pon_mng_cmds") for line in pon_lines]
    prompt = cfg["prompt"]
    context_prompt = prompt if cfg.get("vendor") == "zte_c620" else "(config)#"
    pon_prompt = prompt if cfg.get("vendor") == "zte_c620" else "pon-onu-mng"
    commands = [(cmd(cfg, "conf_t") or "conf t", context_prompt)]
    if iface_lines:
        commands.append((f"interface {onu}", prompt))
        commands.extend((line, prompt) for line in iface_lines)
        commands.append(("!", prompt))
    vport = ""
    if vport_lines:
        vport = onu_to_vport(onu, vport_idx)
        commands.append((f"interface {vport}", prompt))
        commands.extend((line, prompt) for line in vport_lines)
        commands.append(("!", prompt))
    if pon_lines:
        commands.append((f"pon-onu-mng {onu}", pon_prompt))
        commands.extend((line, pon_prompt) for line in pon_lines)
        commands.append(("!", prompt))
    commands.append(("exit", prompt))
    host = host_key(cfg, name)[0]
    with diag_cache.barrier(host):
        if do_write:
            commands.append((cmd(cfg, "write"), prompt))
            output = olt_run_write(name, commands, 90, cfg=cfg)
        else:
            output = olt_run(name, commands, 30, cfg=cfg)
    return {"raw": "\n".join(x for x in output if x), "ok": True, "vport": vport}


async def apply_cfg(params: dict) -> dict:
    import asyncio
    name, onu = _onu(params)
    def lines(key):
        value = params.get(key, "")
        if not isinstance(value, str) or len(value) > 16000:
            raise ValueError(f"{key} must be a string up to 16000 characters")
        return [line.strip() for line in value.splitlines() if line.strip()]
    iface, vport, pon = lines("iface_cmds"), lines("vport_cmds"), lines("pon_mng_cmds")
    if not (iface or vport or pon):
        raise ValueError("at least one configuration command is required")
    idx = params.get("vport_idx", 1)
    if isinstance(idx, bool) or not isinstance(idx, int) or not 1 <= idx <= 64:
        raise ValueError("vport_idx must be an integer from 1 to 64")
    do_write = params.get("do_write", False)
    if not isinstance(do_write, bool):
        raise ValueError("do_write must be boolean")
    return await asyncio.to_thread(_apply_cfg_sync, name, onu, iface, vport, pon, idx, do_write)


def _clock_sync(name: str, action: str) -> dict:
    import datetime, time
    from olt_driver import olt_run
    cfg = _cfg(name)
    if action == "set":
        lt = time.localtime()
        now = datetime.datetime(lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour, lt.tm_min, lt.tm_sec)
        stamp = now.strftime("%H:%M:%S %b ") + str(now.day) + now.strftime(" %Y")
        with diag_cache.barrier(host_key(cfg, name)[0]):
            output = olt_run(name, [(f"clock set {stamp}", cfg["prompt"])], 10, cfg=cfg)
    else:
        output = olt_run(name, [("show clock", cfg["prompt"])], 10, cfg=cfg)
    return {"raw": _raw(output)}


async def olt_clock(params: dict) -> dict:
    import asyncio
    name = _olt(params)
    action = params.get("action", "show")
    if action not in ("show", "set"):
        raise ValueError("action must be show or set")
    return await asyncio.to_thread(_clock_sync, name, action)


def _uptime_sync(name: str) -> dict:
    from olt_driver import olt_run
    from snmp import snmp_uptime_sync
    cfg = _cfg(name)
    host = host_key(cfg, name)[0]

    def _fetch() -> dict:
        community = cfg.get("community", "")
        if community:
            result = snmp_uptime_sync(cfg["host"], community, timeout=5.0)
            if "error" not in result:
                return {"raw": result["uptime_str"], "uptime": result["uptime_str"], "source": "snmp"}
        output = olt_run(name, [("sh system-group", cfg["prompt"])], 10, cfg=cfg)
        raw = _raw(output)
        match = re.search(r"Started before:\s*(.+)", raw)
        return {"raw": raw, "uptime": match.group(1).strip() if match else "N/A", "source": "telnet"}

    return diag_cache.read(
        "olt",
        host,
        ("olt_uptime", *host_key(cfg, name)),
        _fetch,
        valid=lambda r: isinstance(r, dict) and r.get("uptime") not in (None, "", "N/A"),
        available=lambda: is_host_available(host),
    )


async def olt_uptime(params: dict) -> dict:
    import asyncio
    name = _olt(params)
    with bypass_diag_cache(parse_no_cache_param(params)):
        return await asyncio.to_thread(_uptime_sync, name)


async def olt_vlan(params: dict) -> dict:
    import asyncio
    from olt_driver import read_olt_vlan
    from validators import safe_vlan_id
    name = _olt(params)
    vlan = safe_vlan_id(params.get("vlan"))
    with bypass_diag_cache(parse_no_cache_param(params)):
        return await asyncio.to_thread(read_olt_vlan, name, vlan)


def _signals_all_sync(name: str) -> dict:
    import re
    from olt_driver import olt_run
    from snmp import get_olt_tx_signals_snmp_sync
    cfg = _cfg(name)
    host = host_key(cfg, name)[0]

    def _fetch() -> dict:
        community = cfg.get("snmp_community") or cfg.get("community", "")
        if community:
            try:
                rows = get_olt_tx_signals_snmp_sync(cfg["host"], community, timeout=10.0)
                if rows:
                    return {"signals": rows}
            except Exception:
                pass
        card = _raw(olt_run(name, [("sh card", cfg["prompt"])], 15, cfg=cfg))
        card_re = re.compile(r"^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\S+)\s+\S*\s+(\d+)\s+.*?(INSERVICE)", re.M)
        power_re = re.compile(r"(-?\d+\.?\d*)\(dbm\)")
        slots = []
        for shelf, slot, _card, card_name, ports, _state in card_re.findall(card):
            prefixes = ("GT", "GF") if cfg.get("vendor") == "zte_c620" else ("GT",)
            if int(ports) > 0 and card_name.startswith(prefixes):
                slots.append((shelf, slot, int(ports)))
        commands, ifaces = [], []
        for shelf, slot, count in slots:
            for port in range(1, count + 1):
                iface = f"gpon-olt_{shelf}/{slot}/{port}"
                commands.append((f"sh pon power olt-tx {iface}", cfg["prompt"]))
                ifaces.append(iface)
        output = olt_run(name, commands, 30, cfg=cfg) if commands else []
        rows = []
        for iface, raw in zip(ifaces, output):
            match = power_re.search(raw)
            rows.append({"iface": iface, "power": match.group(1) if match else "N/A"})
        return {"signals": rows}

    return diag_cache.read(
        "olt",
        host,
        ("olt_signals", *host_key(cfg, name)),
        _fetch,
        valid=lambda r: isinstance(r, dict) and bool(r.get("signals")),
        available=lambda: is_host_available(host),
    )


async def olt_signals_all(params: dict) -> dict:
    import asyncio
    name = _olt(params)
    with bypass_diag_cache(parse_no_cache_param(params)):
        return await asyncio.to_thread(_signals_all_sync, name)


def _snmp_sysinfo_sync(name: str) -> dict:
    from snmp import snmp_sys_info_sync
    cfg = _cfg(name)
    host = host_key(cfg, name)[0]
    return diag_cache.read(
        "olt",
        host,
        ("snmp_sysinfo", *host_key(cfg, name)),
        lambda: snmp_sys_info_sync(cfg["host"], cfg.get("community", "")),
        valid=lambda r: isinstance(r, dict) and "error" not in r,
        available=lambda: is_host_available(host),
    )


async def snmp_sysinfo(params: dict) -> dict:
    import asyncio
    name = _olt(params)
    with bypass_diag_cache(parse_no_cache_param(params)):
        return await asyncio.to_thread(_snmp_sysinfo_sync, name)


def _snmp_interfaces_sync(name: str, interval: float) -> dict:
    from snmp import snmp_interfaces_with_traffic_sync
    cfg = _cfg(name)
    community = cfg.get("community", "")
    if not community:
        raise ValueError("SNMP community is not configured for this OLT")
    rows = snmp_interfaces_with_traffic_sync(cfg["host"], community, interval)
    return {"interfaces": rows, "total": len(rows), "interval": interval}


async def snmp_interfaces(params: dict) -> dict:
    import asyncio
    name = _olt(params)
    interval = params.get("interval", 5)
    if isinstance(interval, bool) or not isinstance(interval, (int, float)):
        raise ValueError("interval must be numeric")
    interval = max(3.0, min(30.0, float(interval)))
    return await asyncio.to_thread(_snmp_interfaces_sync, name, interval)


async def snmp_walk_debug(params: dict) -> dict:
    import asyncio
    from gufo.snmp.aio import SnmpSession
    name = _olt(params)
    oid = params.get("oid")
    if not isinstance(oid, str) or not _OID_RE.fullmatch(oid):
        raise ValueError("valid numeric OID is required")
    if len(oid) > 512:
        raise ValueError("OID is too long")
    def load_cfg():
        cfg = _cfg(name)
        if not cfg.get("community"):
            raise ValueError("SNMP community is not configured for this OLT")
        return cfg
    cfg = await asyncio.to_thread(load_cfg)
    async def walk():
        rows = []
        async with SnmpSession(addr=cfg["host"], community=cfg["community"], timeout=15.0) as session:
            async for full_oid, value in session.getnext(oid):
                if full_oid != oid and not full_oid.startswith(oid + "."):
                    break
                suffix = full_oid[len(oid)+1:] if full_oid.startswith(oid + ".") else full_oid
                if isinstance(value, (bytes, bytearray)):
                    hex_str = value.hex(" ").upper()
                    ascii_str = value.decode("ascii", errors="replace")
                    display = f"Hex-STRING: {hex_str}"
                    if ascii_str.strip():
                        display += f"  (ASCII: {ascii_str!r})"
                else:
                    display = str(value)
                rows.append({"oid": full_oid, "suffix": suffix,
                             "value": display, "raw_type": type(value).__name__})
                if len(rows) >= 1000:
                    break
        return {"oid": oid, "host": cfg["host"], "rows": rows, "count": len(rows)}
    return await walk()


def _signal_poll_sync(name: str, onu: str) -> dict:
    import snmp_first
    from olt_driver import cmd, olt_run
    from parsers import parse_signals
    cfg = _cfg(name)
    host = host_key(cfg, name)[0]

    def _fetch() -> dict:
        signals = snmp_first.onu_signals(cfg, onu)
        if signals is not None:
            return {"signals": signals, "online": bool(signals), "raw": ""}
        command = cmd(cfg, "signal", onu=onu)
        output = olt_run(name, [(command, cfg["prompt"])], 15, cfg=cfg)
        raw = _raw(output)
        signals = parse_signals(raw)
        return {"signals": signals, "online": bool(signals), "raw": raw}

    return diag_cache.read(
        "onu",
        host,
        ("signal_poll", *host_key(cfg, name), onu),
        _fetch,
        valid=lambda r: isinstance(r, dict) and bool(r.get("online") and r.get("signals")),
        available=lambda: is_host_available(host),
    )


async def signal_poll(params: dict) -> dict:
    import asyncio
    name, onu = _onu(params)
    with bypass_diag_cache(parse_no_cache_param(params)):
        return await asyncio.to_thread(_signal_poll_sync, name, onu)


async def onu_aggregate(params: dict) -> dict:
    import asyncio
    from olt_rpc.diagnostics import _detail_sync, _eth_sync
    from parsers import onu_status_from_history
    name, onu = _onu(params)
    no_cache = parse_no_cache_param(params)
    with bypass_diag_cache(no_cache):
        detail, eth = await asyncio.gather(
            asyncio.to_thread(_detail_sync, name, onu),
            asyncio.to_thread(_eth_sync, name, onu),
        )
        info, history = detail["info"], detail["history"]
        status = onu_status_from_history(history, info)
        port_path = onu.split(":", 1)[0].replace("gpon-onu_", "gpon-olt_")
        cfg = _cfg(name)
        host = host_key(cfg, name)[0]
        port_summary = None
        if status["status"] not in ("working", "unknown"):
            sum_key = ("port_offline_summary", *host_key(cfg, name), port_path)
            hit, cached_summary = diag_cache.get(
                "port", host, sum_key, available=lambda: is_host_available(host))
            if hit:
                port_summary = cached_summary
            else:
                try:
                    from olt_rpc.incidents import port_offline_summary
                    incident = await port_offline_summary({"olt": name, "olt_port": port_path, "timeout": 4.0})
                    port_summary = incident.get("summary")
                    if port_summary and get_diag_cache_ttl("port") > 0:
                        diag_cache.put(host, sum_key, port_summary)
                except Exception:
                    port_summary = None
    return {
        "offline_cause": status["status"] if status["status"] not in ("working", "unknown") else "",
        "port_causes": port_summary,
        "mass_dying_gasp": bool(port_summary and port_summary.get("mass") == "DyingGasp"),
        "info": info, "history": history, "signals": detail.get("signals") or {},
        "macs": [{**row, "source": row.get("source", "rpc")} for row in detail.get("macs", [])],
        "eth_ifaces": eth.get("eth_ifaces", []),
        "raw_detail": detail.get("raw_detail", ""), "raw_signal": "",
        "vendor": cfg["vendor"], "onu_status": status["status"],
        "last_change": status.get("last_change"),
    }
