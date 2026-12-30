"""Typed PON-port state and optical-signal reads owned by Connection Service."""
from __future__ import annotations

import asyncio
import re
from typing import Any

from olt_service.diag_cache import (
    bypass_diag_cache,
    diag_cache,
    host_key,
    is_host_available,
    parse_no_cache_param,
    port_admin_all_key,
    port_admin_key,
    port_states_key,
    reuse_port_admin_from_olt,
    reuse_port_states_from_olt,
)

_OLT_RE = re.compile(r"^[^;|\x00-\x1f\x7f-\x9f]{1,128}$")
_PORT_RE = re.compile(r"^gpon-olt_\d+/\d+/\d+$")


def _validate_olt(params: Any) -> str:
    if not isinstance(params, dict):
        raise ValueError("invalid parameters")
    olt = params.get("olt")
    if not isinstance(olt, str) or not olt.strip() or not _OLT_RE.fullmatch(olt.strip()):
        raise ValueError("valid OLT name is required")
    return olt.strip()


def _validate(params: Any) -> tuple[str, str]:
    olt = _validate_olt(params)
    port = params.get("olt_port")
    if not isinstance(port, str) or not _PORT_RE.fullmatch(port):
        raise ValueError("valid GPON OLT port is required")
    return olt, port


def _port_state_sync(olt_name: str, olt_port: str) -> dict:
    import snmp_first
    from olt_driver import get_olt_config, olt_run, cmd
    from parsers import parse_onu_state

    cfg = get_olt_config(olt_name)
    reused = reuse_port_states_from_olt(cfg, olt_port, olt_name)
    if reused is not None:
        return {"states": reused, "source": "olt_cache"}
    host = host_key(cfg, olt_name)[0]

    def _fetch() -> dict:
        states = snmp_first.port_states(cfg, olt_port)
        if states is not None:
            return {"states": states, "source": "snmp"}

        outputs = olt_run(
            olt_name, [(cmd(cfg, "onu_state", olt_port=olt_port), cfg["prompt"])],
            30, cfg=cfg)
        raw = outputs[0] if outputs else ""
        states = parse_onu_state(raw, "", strict=True)
        if not states:
            return {"states": [], "source": "telnet"}

        community = snmp_first.community_of(cfg)
        if community:
            try:
                from snmp import get_port_onus_snmp_sync
                snmp_onus = get_port_onus_snmp_sync(
                    cfg["host"], community, olt_port, timeout=5.0)
                sn_map = {item["lead"]: item["sn"] for item in snmp_onus}
                for item in states:
                    try:
                        lead = int(str(item.get("idx", "")).rsplit(":", 1)[-1])
                        if lead in sn_map:
                            item["sn"] = sn_map[lead]
                    except (TypeError, ValueError, KeyError):
                        continue
                if sn_map:
                    return {"states": states, "source": "telnet+snmp"}
            except Exception:
                pass

        base = olt_run(
            olt_name, [(cmd(cfg, "baseinfo", olt_port=olt_port), cfg["prompt"])],
            30, cfg=cfg)
        return {"states": parse_onu_state(raw, base[0] if base else ""),
                "source": "telnet"}

    return diag_cache.read(
        "port",
        host,
        port_states_key(cfg, olt_port, olt_name),
        _fetch,
        valid=lambda r: isinstance(r, dict) and isinstance(r.get("states"), list),
        available=lambda: is_host_available(host),
    )


def _port_signals_sync(olt_name: str, olt_port: str) -> dict:
    import logging
    from olt_driver import get_olt_config, olt_run, cmd
    from parsers import parse_port_signals

    log = logging.getLogger(__name__)
    cfg = get_olt_config(olt_name)
    host = host_key(cfg, olt_name)[0]

    def _fetch() -> dict:
        community = cfg.get("community", "")
        if community and cfg.get("vendor", "zte") in ("zte", "zte_c620"):
            try:
                from snmp import snmp_port_signals_sync, get_port_onus_snmp_sync
                entries = snmp_port_signals_sync(
                    cfg["host"], community, olt_port, timeout=20.0)
                if entries:
                    snmp_onus = get_port_onus_snmp_sync(
                        cfg["host"], community, olt_port, timeout=5.0)
                    sn_map = {item["lead"]: item["sn"] for item in snmp_onus}
                    for entry in entries:
                        try:
                            lead = int(str(entry.get("onu_iface", "")).rsplit(":", 1)[-1])
                            if lead in sn_map:
                                entry["sn"] = sn_map[lead]
                        except (TypeError, ValueError, KeyError):
                            continue
                    return {"entries": entries, "source": "snmp"}
            except Exception as exc:
                log.warning("port signals SNMP failed for %s %s: %s",
                            olt_name, olt_port, type(exc).__name__)

        outputs = olt_run(
            olt_name, [(cmd(cfg, "port_signal_rx", olt_port=olt_port), cfg["prompt"])],
            30, cfg=cfg)
        return {"entries": parse_port_signals(outputs[0] if outputs else ""),
                "source": "telnet"}

    return diag_cache.read(
        "port",
        host,
        ("port_signals", *host_key(cfg, olt_name), olt_port),
        _fetch,
        valid=lambda r: isinstance(r, dict) and bool(r.get("entries")),
        available=lambda: is_host_available(host),
    )


def read_port_admin(olt_name: str, olt_port: str | None) -> dict:
    """Shared by the local owner and the Connection Service worker."""
    from olt_driver import get_olt_config
    from snmp import get_gpon_admin

    cfg = get_olt_config(olt_name)
    vendor = cfg.get("vendor", "zte")
    if vendor not in ("zte", "zte_c620"):
        return {"supported": False}
    community = cfg.get("community")
    if not community:
        raise ValueError("SNMP community не настроен для этой OLT")
    host = cfg["host"]
    if olt_port is None:
        return diag_cache.read(
            "olt",
            host,
            port_admin_all_key(cfg, olt_name),
            lambda: asyncio.run(get_gpon_admin(host, community, None, vendor)),
            valid=lambda r: isinstance(r, dict) and (bool(r.get("ports")) or r.get("supported") is False),
            available=lambda: is_host_available(host),
        )
    reused = reuse_port_admin_from_olt(cfg, olt_port, olt_name)
    if reused is not None:
        return reused
    return diag_cache.read(
        "port",
        host,
        port_admin_key(cfg, olt_port, olt_name),
        lambda: asyncio.run(get_gpon_admin(host, community, olt_port, vendor)),
        valid=lambda r: isinstance(r, dict) and (r.get("ifindex") is not None or r.get("supported") is False),
        available=lambda: is_host_available(host),
    )


async def port_admin(params: dict) -> dict:
    if isinstance(params, dict) and params.get("all_ports") is True:
        if "olt_port" in params:
            raise ValueError("specify one port or all ports")
        with bypass_diag_cache(parse_no_cache_param(params)):
            return await asyncio.to_thread(read_port_admin, _validate_olt(params), None)
    olt, port = _validate(params)
    with bypass_diag_cache(parse_no_cache_param(params)):
        return await asyncio.to_thread(read_port_admin, olt, port)


async def port_state(params: dict) -> dict:
    olt, port = _validate(params)
    with bypass_diag_cache(parse_no_cache_param(params)):
        return await asyncio.to_thread(_port_state_sync, olt, port)


async def port_signals(params: dict) -> dict:
    olt, port = _validate(params)
    with bypass_diag_cache(parse_no_cache_param(params)):
        return await asyncio.to_thread(_port_signals_sync, olt, port)


def _olt_ports_sync(olt_name: str) -> dict:
    from olt_driver import get_olt_config
    from snmp import get_gpon_ports_sync

    cfg = get_olt_config(olt_name)
    community = cfg.get("community", "")
    if not community:
        raise ValueError("SNMP community not configured for this OLT")
    host = cfg["host"]
    return diag_cache.read(
        "olt",
        host,
        ("olt_ports", *host_key(cfg, olt_name)),
        lambda: {"ports": get_gpon_ports_sync(host, community), "source": "snmp"},
        valid=lambda r: isinstance(r, dict) and bool(r.get("ports")),
        available=lambda: is_host_available(host),
    )


async def olt_ports(params: dict) -> dict:
    olt = _validate_olt(params)
    with bypass_diag_cache(parse_no_cache_param(params)):
        return await asyncio.to_thread(_olt_ports_sync, olt)
