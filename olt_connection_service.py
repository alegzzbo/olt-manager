"""Stage 5B Beta: separate process owning one ConnectionManager instance.

The service starts without opening equipment connections. It exposes read-only
supervision endpoints and an explicit pool-close operation. Production command
routing from Flask remains disabled until a separately tested client adapter is
installed; this prevents Gunicorn and this process from both owning OLT sessions.
"""
from __future__ import annotations

import asyncio
import logging
import os
import signal
import time
from typing import Any

from olt_rpc.server import RpcServer
from olt_service.lock import OwnershipLock
from olt_service.config import load_olt_inventory

log = logging.getLogger(__name__)


def reconcile_service_pools(manager: Any, settings: dict) -> dict:
    """Reconcile service-owned OLT pools synchronously against *settings*."""
    global_creds = settings.get("olt_credentials", {}) if isinstance(settings, dict) else {}
    if not isinstance(global_creds, dict):
        global_creds = {}
    try:
        default_pool_size = max(1, int(settings.get("olt_pool_size", 1))) if isinstance(settings, dict) else 1
    except (TypeError, ValueError):
        default_pool_size = 1

    desired: dict[str, tuple[str, str, int]] = {}
    desired_vendors: dict[str, str] = {}
    for item in (settings.get("olts", []) if isinstance(settings, dict) else []):
        if not isinstance(item, dict) or not item.get("host"):
            continue
        host = str(item["host"]).strip()
        if not host:
            continue
        user = str(item.get("username") or global_creds.get("username") or "")
        pw = str(item.get("password") or global_creds.get("password") or "")
        vendor = str(item.get("vendor") or "zte").lower()
        try:
            psize = max(1, int(item.get("pool_size") or default_pool_size))
        except (TypeError, ValueError):
            psize = default_pool_size
        desired[host] = (user, pw, psize)
        desired_vendors[host] = vendor

    prev_vendors = getattr(manager, "_olt_vendors", None)
    if not isinstance(prev_vendors, dict):
        prev_vendors = {}
    try:
        from snmp import forget_platform
    except Exception:
        forget_platform = None

    pools = getattr(manager, "_olt_pools", {})
    existing_hosts = list(pools.keys()) if isinstance(pools, dict) else []
    reset_hosts, closed_hosts = [], []
    for host in existing_hosts:
        if host in desired:
            vendor_changed = host in prev_vendors and prev_vendors[host] != desired_vendors[host]
            pool = pools.get(host)
            sessions = getattr(pool, "sessions", None)
            if not vendor_changed and isinstance(sessions, list) and sessions:
                s0 = sessions[0]
                cur_user = getattr(s0, "user", None)
                cur_pw = getattr(s0, "pw", None)
                if (cur_user, cur_pw, len(sessions)) == desired[host]:
                    continue
            if forget_platform is not None:
                try:
                    forget_platform(host)
                except Exception:
                    pass
            manager.reset_olt_pool(host, restore=True)
            reset_hosts.append(host)
        else:
            if forget_platform is not None:
                try:
                    forget_platform(host)
                except Exception:
                    pass
            manager.close_pool_sync(host)
            closed_hosts.append(host)
    for host, vendor in desired_vendors.items():
        if host in prev_vendors and prev_vendors[host] != vendor and forget_platform is not None:
            try:
                forget_platform(host)
            except Exception:
                pass
    try:
        manager._olt_vendors = desired_vendors
    except (AttributeError, TypeError):
        pass
    return {"reset": reset_hosts, "closed": closed_hosts}


def configure_service_oxidized_timer(manager: Any, settings: dict) -> dict:
    """Configure Oxidized auto-sync timer inside the service-owned ConnectionManager."""
    manager.stop_oxidized_timer()
    oxd = settings.get("oxidized", {}) if isinstance(settings, dict) else {}
    if not isinstance(oxd, dict):
        oxd = {}
    url = str(oxd.get("url") or "").strip()
    if not (oxd.get("auto_sync") and url):
        return {"enabled": False}
    try:
        interval = max(60, min(86400, int(oxd.get("auto_sync_interval", 3600))))
    except (TypeError, ValueError):
        interval = 3600
    manager.start_oxidized_timer(interval)
    return {"enabled": True, "interval": interval}


def build_handlers(manager: Any, inventory_state: dict | None = None, operation_ledger=None, event_relay=None) -> dict:
    """Build the narrow RPC surface while preserving Beta and Gamma callers.

    ``build_handlers(manager)`` is the Stage 5B Beta contract. Gamma tests and
    integrations may optionally pass ``{"snapshot": ...}``; production keeps
    the latest snapshot on the service-owned manager instance.
    """
    inventory_state = inventory_state if inventory_state is not None else None
    if event_relay is None:
        event_relay = getattr(manager, "_rpc_event_relay", None)
    if operation_ledger is None:
        # The service process may attach a durable ledger to its manager before
        # handler construction. Direct callers retain the Beta/Gamma default.
        operation_ledger = getattr(manager, "_operation_ledger", None)
    if operation_ledger is None:
        from olt_rpc.operations import OperationLedger
        operation_ledger = OperationLedger()
    async def health_ping(params: dict) -> dict:
        return {"service": "olt-connection", "state": "beta-ready",
                "equipment_manager": "attached", "pid": os.getpid()}

    async def olt_list(params: dict) -> dict:
        snapshot = (inventory_state.get("snapshot") if inventory_state is not None
                    else getattr(manager, "_olt_inventory_snapshot", None))
        if snapshot is None:
            return {"state": "unavailable", "count": 0, "olts": []}
        return {"state": "observed", **snapshot}

    async def manager_status(params: dict) -> dict:
        return await asyncio.to_thread(manager.status_snapshot)

    async def telnet_stats(params: dict) -> dict:
        return await asyncio.to_thread(manager.telnet_read_stats)

    from olt_rpc.diagnostics import optical, mac, detail, eth, olt_status
    from olt_rpc.state import (state_all as diagnostics_state_all,
                               port_state_time as diagnostics_port_state_time,
                               olt_state_time as diagnostics_olt_state_time,
                               onu_interface as diagnostics_onu_interface,
                               port_interface as diagnostics_port_interface)
    from olt_rpc.port_reads import (port_state as diagnostics_port_state,
                                    port_admin as diagnostics_port_admin,
                                    port_signals as diagnostics_port_signals,
                                    olt_ports as diagnostics_olt_ports)
    from olt_rpc.diag_search import search_by_sn, search_by_mac
    from olt_rpc.diag_extra import (
        onu_aggregate, signal_poll, onu_config, iface_config, apply_cfg,
        olt_clock, olt_uptime, olt_vlan, olt_signals_all, snmp_sysinfo,
        snmp_interfaces, snmp_walk_debug,
    )
    from olt_rpc.incidents import (
        olt_enrichment as incidents_olt_enrichment,
        onus_working as incidents_onus_working,
        onu_states as incidents_onu_states,
        port_offline_summary as incidents_port_offline_summary,
        host_alive as incidents_host_alive,
    )
    from olt_rpc.reg import free_lead as reg_free_lead, check_replace as reg_check_replace
    from olt_rpc.reg import profiles as reg_profiles, vlan_from_profile as reg_vlan_from_profile, detect as reg_detect
    from olt_rpc.reg import unconfigured as reg_unconfigured

    from olt_rpc.copy_read import read_by_sn as onu_read_by_sn

    async def onu_read_by_sn_handler(params: dict) -> dict:
        return await onu_read_by_sn(params)

    from olt_rpc.copy_oxidized import read_port_oxidized as onu_read_port_oxidized

    async def onu_read_port_oxidized_handler(params: dict) -> dict:
        return await onu_read_port_oxidized(params)

    from olt_rpc.copy_port import read_port as onu_read_port
    from olt_rpc.copy_oxidized import discover_port as onu_copy_discover_oxidized_port

    from olt_rpc.oxidized import check_duplicates, delete_duplicates

    async def oxidized_duplicates_check(params: dict) -> dict:
        return await check_duplicates(params)

    async def oxidized_duplicates_delete(params: dict) -> dict:
        return await delete_duplicates(params)

    async def onu_read_port_handler(params: dict) -> dict:
        return await onu_read_port(params, event_relay=event_relay)

    async def onu_register(params: dict) -> dict:
        from olt_rpc.operations import register_onu
        return await register_onu(params, operation_ledger)

    async def onu_delete(params: dict) -> dict:
        from olt_rpc.operations import delete_onu
        return await delete_onu(params, operation_ledger)

    async def onu_action(params: dict) -> dict:
        from olt_rpc.actions import onu_action as execute_onu_action
        return await execute_onu_action(params, operation_ledger)

    async def port_action(params: dict) -> dict:
        from olt_rpc.actions import port_action as execute_port_action
        return await execute_port_action(params, operation_ledger)

    async def onu_flap(params: dict) -> dict:
        from olt_rpc.actions import onu_flap as execute_onu_flap
        return await execute_onu_flap(params, operation_ledger)

    async def onu_migrate(params: dict) -> dict:
        # Legacy synchronous operation remains available for compatibility.
        from olt_rpc.migration import migrate_onus
        return await migrate_onus(params, operation_ledger)

    from olt_rpc.migration import MigrationJobManager
    migration_jobs = getattr(manager, "_migration_job_manager", None)
    if migration_jobs is None:
        migration_jobs = MigrationJobManager(operation_ledger, event_relay=event_relay)
        # Real ConnectionManager instances retain the job manager across
        # handler construction. Lightweight test doubles / immutable objects
        # may not allow attributes; the closure still safely owns this instance.
        try:
            setattr(manager, "_migration_job_manager", migration_jobs)
        except (AttributeError, TypeError):
            pass

    async def onu_migrate_start(params: dict) -> dict:
        return await migration_jobs.start(params)

    async def onu_migrate_status(params: dict) -> dict:
        operation_id = params.get("operation_id")
        return await migration_jobs.status(operation_id)

    async def onu_operation_status(params: dict) -> dict:
        operation_id = params.get("operation_id")
        if not isinstance(operation_id, str) or not operation_id:
            raise ValueError("operation_id is required")
        return await operation_ledger.status(operation_id)

    async def events_poll(params: dict) -> dict:
        if event_relay is None:
            return {"instance_id": None, "events": [], "next_cursor": 0, "dropped_total": 0}
        return event_relay.poll(cursor=params.get("cursor", 0),
                                instance_id=params.get("instance_id"),
                                limit=params.get("limit", 100))


    def _service_settings() -> dict:
        from db import load_settings
        settings = load_settings()
        if not isinstance(settings, dict):
            raise RuntimeError("settings unavailable")
        return settings

    async def bras_status(params: dict) -> dict:
        return await asyncio.to_thread(manager.bras_status)

    async def bras_connect(params: dict) -> dict:
        settings = await asyncio.to_thread(_service_settings)
        cfgs = settings.get("bras", [])
        if not isinstance(cfgs, list):
            raise ValueError("invalid BRAS configuration")
        return await asyncio.to_thread(manager.init_bras, cfgs)

    async def bras_search(params: dict) -> dict:
        query = params.get("query")
        if not isinstance(query, str):
            raise ValueError("query is required")
        query = query.strip()
        if not query or len(query) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in query):
            raise ValueError("invalid search query")
        import re
        is_mac = bool(re.fullmatch(
            r"(?:[0-9a-fA-F]{4}\.){2}[0-9a-fA-F]{4}|"
            r"(?:[0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}|[0-9a-fA-F]{12}", query))
        if not is_mac and not re.fullmatch(r"[\w.@:+-]{1,128}", query, re.UNICODE):
            raise ValueError("invalid search query")
        from olt_service.diag_cache import bypass_diag_cache, parse_no_cache_param
        no_cache = parse_no_cache_param(params)
        with bypass_diag_cache(no_cache):
            sessions, errors = await asyncio.to_thread(manager.bras_search, query)
        return {"sessions": sessions, "errors": errors}

    def _validated_bras_target(data: dict, settings: dict) -> tuple[str, str]:
        from validators import safe_bras_name, safe_bras_interface
        if not isinstance(data, dict):
            raise ValueError("invalid request")
        name = safe_bras_name(data.get("bras"), settings)
        iface = safe_bras_interface(data.get("interface"))
        return name, iface

    async def bras_clear(params: dict) -> dict:
        settings = await asyncio.to_thread(_service_settings)
        name, iface = _validated_bras_target(params, settings)
        command = f"clear subscriber session identifier interface {iface}"
        output = await asyncio.to_thread(manager.bras_cmd, name, command, 30)
        return {"result": output or ""}

    async def bras_clear_all(params: dict) -> dict:
        settings = await asyncio.to_thread(_service_settings)
        sessions = params.get("sessions")
        if not isinstance(sessions, list) or not sessions or len(sessions) > 200:
            raise ValueError("sessions must contain 1..200 entries")
        clean = []
        for item in sessions:
            name, iface = _validated_bras_target(item, settings)
            clean.append({"bras": name, "interface": iface})
        ok, fail = await asyncio.to_thread(manager.bras_clear_all, clean)
        return {"ok": int(ok), "fail": int(fail)}

    async def bras_traffic(params: dict) -> dict:
        settings = await asyncio.to_thread(_service_settings)
        name, iface = _validated_bras_target(params, settings)
        command = f"show interfaces {iface}"
        output = await asyncio.to_thread(manager.bras_cmd, name, command, 60)
        if not output:
            from connection_manager import OltUnreachable
            raise OltUnreachable("Нет ответа от BRAS")
        from parsers import parse_traffic
        return parse_traffic(output)

    async def monitor_snapshot(params: dict) -> dict:
        settings = await asyncio.to_thread(_service_settings)
        olts = [o for o in settings.get("olts", []) if isinstance(o, dict) and o.get("host")]
        bras = [b for b in settings.get("bras", []) if isinstance(b, dict) and b.get("host")]
        probe = params.get("probe", False)
        if not isinstance(probe, bool):
            raise ValueError("probe must be boolean")
        return await asyncio.to_thread(manager.monitor_snapshot, olts, bras, probe)

    async def monitor_reset_olt(params: dict) -> dict:
        settings = await asyncio.to_thread(_service_settings)
        host = params.get("host")
        allowed = {str(o.get("host")) for o in settings.get("olts", [])
                   if isinstance(o, dict) and o.get("host")}
        if not isinstance(host, str) or host not in allowed:
            raise ValueError("unknown OLT host")
        await asyncio.to_thread(manager.reset_olt_pool, host, restore=True)
        return {"host": host, "state": "accepted"}

    async def monitor_reconcile_pools(params: dict) -> dict:
        """Reconcile service-owned pools after the web app saves OLT settings."""
        settings = await asyncio.to_thread(_service_settings)
        return await asyncio.to_thread(reconcile_service_pools, manager, settings)

    async def oxidized_configure(params: dict) -> dict:
        """Apply current DB Oxidized auto-sync settings in the service process."""
        settings = await asyncio.to_thread(_service_settings)
        return await asyncio.to_thread(configure_service_oxidized_timer, manager, settings)

    async def signals_configure(params: dict) -> dict:
        """Apply current DB optical signal monitor settings in the service process."""
        from db import invalidate_settings_cache
        from olt_service.signal_monitor import signal_monitor
        invalidate_settings_cache()
        settings = await asyncio.to_thread(_service_settings)
        return await asyncio.to_thread(signal_monitor.configure_from_settings, settings)

    async def signals_poll_now(params: dict) -> dict:
        """Trigger immediate optical signal poll for one OLT or all eligible ZTE OLTs."""
        olt = params.get("olt")
        if olt is not None:
            if not isinstance(olt, str) or not olt.strip() or len(olt) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in olt):
                raise ValueError("valid OLT name is required")
            olt = olt.strip()
        from olt_service.signal_monitor import signal_monitor
        return await asyncio.to_thread(signal_monitor.trigger_poll, olt)

    async def signals_status(params: dict) -> dict:
        from olt_service.signal_monitor import signal_monitor
        return await asyncio.to_thread(signal_monitor.status)

    async def uncfg_configure(params: dict) -> dict:
        """Apply the current DB rogue-polling settings in the service process."""
        if os.environ.get("OLT_ENABLE_SERVICE_MONITORS") != "1":
            manager.stop_rogue_timer()
            return {"enabled": False, "reason": "service monitors disabled"}
        settings = await asyncio.to_thread(_service_settings)
        manager.stop_rogue_timer()
        if not settings.get("rogue_enabled"):
            return {"enabled": False}
        try:
            interval = max(30, min(86400, int(settings.get("rogue_check_interval", 300))))
        except (TypeError, ValueError):
            interval = 300
        manager.start_rogue_timer(interval)
        return {"enabled": True, "interval": interval}

    async def uncfg_status(params: dict) -> dict:
        return await asyncio.to_thread(manager.get_rogue)

    async def uncfg_check(params: dict) -> dict:
        # The service builds credentials and vendor commands from its own DB.
        # RPC callers cannot supply hosts, credentials, or CLI command strings.
        settings = await asyncio.to_thread(_service_settings)
        from olt_driver import get_olt_config, cmd as vcmd
        tasks = []
        seen_hosts = set()
        for item in settings.get("olts", []):
            if not isinstance(item, dict) or not item.get("name"):
                continue
            try:
                cfg = await asyncio.to_thread(get_olt_config, item["name"])
                host = cfg.get("host")
                if not host or host in seen_hosts:
                    continue
                seen_hosts.add(host)
                tasks.append({
                    "name": cfg["name"], "host": host,
                    "community": cfg.get("community", ""),
                    "vendor": cfg.get("vendor", "zte"),
                    "username": cfg["username"], "password": cfg["password"],
                    "prompt": cfg["prompt"],
                    "username_prompt": cfg["username_prompt"],
                    "password_prompt": cfg["password_prompt"],
                    "uncfg_cmd": vcmd(cfg, "uncfg"),
                })
            except Exception:
                # A single malformed/unavailable OLT must not abort other scans.
                continue
        if not tasks:
            return {"ok": True, "olts": 0}
        manager.check_uncfg_tasks(tasks)
        return {"ok": True, "olts": len(tasks)}

    async def uncfg_remove(params: dict) -> dict:
        import re
        olt = params.get("olt")
        sn = params.get("sn")
        if not isinstance(olt, str) or not olt.strip() or len(olt) > 128:
            raise ValueError("valid OLT name is required")
        if not isinstance(sn, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{4,64}", sn):
            raise ValueError("valid ONU serial number is required")
        sn = sn.upper()
        lock = getattr(manager, "_rogue_lock", None)
        if lock is None:
            raise RuntimeError("uncfg cache unavailable")
        with lock:
            entry = getattr(manager, "_rogue", {}).get(olt, {})
            old = entry.get("rogues", [])
            new = [row for row in old if str(row.get("sn", "")).upper() != sn]
            if len(new) != len(old):
                manager._rogue[olt]["rogues"] = new
        def delete_cache():
            from db import db_conn, execute
            with db_conn() as conn:
                execute(conn, "DELETE FROM uncfg_cache WHERE olt_name=? AND sn=?", (olt, sn))
        await asyncio.to_thread(delete_cache)
        sio = getattr(manager, "_sio", None)
        if sio:
            raw = await asyncio.to_thread(manager.get_rogue)
            checked = {k: v for k, v in raw.items()
                       if "checked_at" in v or "error" in v}
            total = sum(len(v.get("rogues", [])) for v in checked.values())
            sio.emit("rogue_update", {"results": checked, "total": total}, to="operators")
        return {"olt": olt, "sn": sn, "removed": len(new) != len(old)}

    async def close_pool(params: dict) -> dict:
        host = params.get("host")
        if not isinstance(host, str) or not host or len(host) > 255:
            raise ValueError("valid host is required")
        await asyncio.to_thread(manager.close_pool_sync, host)
        return {"host": host, "state": "closed"}

    return {
        "health.ping": health_ping,
        "olt.list": olt_list,
        "olt.status": lambda params: olt_status(manager, params),
        "diagnostics.optical": optical,
        "diagnostics.mac": mac,
        "diagnostics.detail": detail,
        "diagnostics.eth": eth,
        "diagnostics.state_all": diagnostics_state_all,
        "diagnostics.port_state": diagnostics_port_state,
        "diagnostics.port_admin": diagnostics_port_admin,
        "diagnostics.port_signals": diagnostics_port_signals,
        "diagnostics.olt_ports": diagnostics_olt_ports,
        "diagnostics.port_state_time": diagnostics_port_state_time,
        "diagnostics.olt_state_time": diagnostics_olt_state_time,
        "diagnostics.onu_interface": diagnostics_onu_interface,
        "diagnostics.port_interface": diagnostics_port_interface,
        "diagnostics.search_by_sn": search_by_sn,
        "diagnostics.search_by_mac": search_by_mac,
        "diagnostics.onu_aggregate": onu_aggregate,
        "diagnostics.signal_poll": signal_poll,
        "diagnostics.onu_config": onu_config,
        "diagnostics.iface_config": iface_config,
        "diagnostics.apply_cfg": apply_cfg,
        "diagnostics.olt_clock": olt_clock,
        "diagnostics.olt_uptime": olt_uptime,
        "diagnostics.olt_vlan": olt_vlan,
        "diagnostics.olt_signals_all": olt_signals_all,
        "diagnostics.snmp_sysinfo": snmp_sysinfo,
        "diagnostics.snmp_interfaces": snmp_interfaces,
        "diagnostics.snmp_walk_debug": snmp_walk_debug,
        "incidents.olt_enrichment": incidents_olt_enrichment,
        "incidents.onus_working": incidents_onus_working,
        "incidents.onu_states": incidents_onu_states,
        "incidents.port_offline_summary": incidents_port_offline_summary,
        "incidents.host_alive": incidents_host_alive,
        "reg.free_lead": reg_free_lead,
        "reg.check_replace": reg_check_replace,
        "reg.profiles": reg_profiles,
        "reg.vlan_from_profile": reg_vlan_from_profile,
        "reg.detect": reg_detect,
        "reg.unconfigured": reg_unconfigured,
        "onu.copy.read_by_sn": onu_read_by_sn_handler,
        "onu.copy.read_port": onu_read_port_handler,
        "onu.copy.read_port_oxidized": onu_read_port_oxidized_handler,
        "onu.copy.discover_oxidized_port": onu_copy_discover_oxidized_port,
        "oxidized.duplicates.check": oxidized_duplicates_check,
        "oxidized.duplicates.delete": oxidized_duplicates_delete,
        "manager.status": manager_status,
        "diagnostics.telnet_stats": telnet_stats,
        "onu.register": onu_register,
        "onu.delete": onu_delete,
        "onu.action": onu_action,
        "port.action": port_action,
        "onu.flap": onu_flap,
        "onu.migrate": onu_migrate,
        "onu.migrate.start": onu_migrate_start,
        "onu.migrate.status": onu_migrate_status,
        "onu.operation.status": onu_operation_status,
        "olt.pool.close": close_pool,
        "events.poll": events_poll,
        "bras.status": bras_status,
        "bras.connect": bras_connect,
        "bras.search": bras_search,
        "bras.clear": bras_clear,
        "bras.clear_all": bras_clear_all,
        "bras.traffic": bras_traffic,
        "monitor.snapshot": monitor_snapshot,
        "monitor.reset_olt": monitor_reset_olt,
        "monitor.reconcile_pools": monitor_reconcile_pools,
        "uncfg.status": uncfg_status,
        "uncfg.configure": uncfg_configure,
        "uncfg.check": uncfg_check,
        "uncfg.remove": uncfg_remove,
        "oxidized.configure": oxidized_configure,
        "signals.configure": signals_configure,
        "signals.poll_now": signals_poll_now,
        "signals.status": signals_status,
    }


async def _warmup_bras_startup(manager: Any, *, settings_loader=None) -> dict:
    """Warm up BRAS Telnet connections in the standalone Connection Service."""
    try:
        if settings_loader is None:
            from db import load_settings
            settings_loader = load_settings
        settings = await asyncio.to_thread(settings_loader)
        cfgs = settings.get("bras", []) if isinstance(settings, dict) else []
        if not isinstance(cfgs, list) or not cfgs:
            return {}
        return await asyncio.to_thread(manager.init_bras, cfgs)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.warning("BRAS startup warmup failed: %s", exc)
        return {}


async def _drain_rpc(server: RpcServer, manager: Any) -> None:
    started = time.monotonic()
    log.info("Connection shutdown: draining RPC, active clients=%d", server.active_clients)
    await server.close()
    # A migration returns its task ID immediately. A timed-out RPC can also
    # leave a shielded write running. Keep the manager and Redis relay alive
    # until both the jobs and their journal updates have finished.
    log.info("Connection shutdown: RPC drained in %.3fs, waiting for ONU operations",
             time.monotonic() - started)
    started = time.monotonic()
    await manager._migration_job_manager.drain()
    await manager._operation_ledger.drain()
    log.info("Connection shutdown: ONU operations drained in %.3fs", time.monotonic() - started)


async def _run() -> None:
    started = time.monotonic()
    # Explicitly distinguish the service process from Flask even though both
    # read the shared EnvironmentFile and use OLT_CONNECTION_OWNER=service.
    os.environ["OLT_CONNECTION_PROCESS"] = "service"
    socket_path = os.environ.get("OLT_RPC_SOCKET", "/run/olt-connection/rpc.sock")
    lock_path = os.environ.get("OLT_CONNECTION_LOCK", "/run/olt-connection/owner.lock")
    token = os.environ.get("OLT_RPC_TOKEN", "")
    if len(token) < 32:
        raise RuntimeError("OLT_RPC_TOKEN must be configured (at least 32 characters)")

    ownership = OwnershipLock(lock_path)
    ownership.acquire()
    cm = None
    server = None
    bras_warmup_task = None
    try:
        # Import the module singleton in this process: exactly one manager instance
        # is created here. Do not start production routing from Gunicorn yet.
        from connection_manager import cm as manager
        cm = manager
        cm._olt_inventory_snapshot = None
        from olt_service.redis_events import RedisStreamEventRelay
        # ConnectionManager keeps its existing synchronous _sio.emit interface,
        # while events are durably appended to Redis Streams.
        cm._sio = RedisStreamEventRelay()
        # The same Redis-backed relay serves both ConnectionManager.emit() and
        # the RPC events.poll endpoint consumed by Flask.
        cm._rpc_event_relay = cm._sio
        # Durable write journal is initialized before the RPC listener accepts writes.
        # Any operation left in `running` by a previous process is marked uncertain;
        # it is never replayed automatically after restart.
        from olt_service.operation_journal import OperationJournal
        from olt_rpc.operations import OperationLedger
        journal = OperationJournal()
        await asyncio.to_thread(journal.mark_interrupted)
        # Attach the durable ledger to the service-owned manager, then preserve the
        # original one-argument build_handlers(cm) integration contract.
        cm._operation_ledger = OperationLedger(journal=journal)
        server = RpcServer(socket_path, token, build_handlers(cm))
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop.set)
            except NotImplementedError:
                pass

        await server.start()
        log.info("Connection startup: RPC listening after %.3fs", time.monotonic() - started)
        # Incident recovery/RCA is a background producer too. Run its periodic
        # worker beside the service-owned ConnectionManager, never in Gunicorn.
        from db import schema_init_lock, load_settings
        from incidents import ensure_tables as ensure_incident_tables, start_background as start_incident_background
        from olt_service.signal_monitor import ensure_signal_tables, signal_monitor

        def _init_inc_tables():
            with schema_init_lock():
                ensure_incident_tables()
                ensure_signal_tables()

        await asyncio.to_thread(_init_inc_tables)
        await asyncio.to_thread(start_incident_background)
        # OLT health/Uncfg loops are intentionally opt-in. They must not run
        # until Delta 4 has transferred every Flask OLT operation to this
        # process; otherwise both processes could open Telnet sessions.
        from olt_service.monitors import start_service_monitors
        monitor_state = start_service_monitors(cm)
        if monitor_state.get("enabled"):
            log.info(
                "service OLT monitors enabled: health_targets=%s bras_targets=%s uncfg=%s signals=%s",
                monitor_state["health_targets"],
                monitor_state.get("bras_health_targets", 0),
                monitor_state["uncfg_enabled"],
                monitor_state.get("signal_monitor_enabled", False))
        from olt_service.ownership import olt_rpc_route_enabled
        if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
            bras_warmup_task = asyncio.create_task(_warmup_bras_startup(cm))
            try:
                await asyncio.to_thread(lambda: configure_service_oxidized_timer(cm, load_settings()))
            except Exception as exc:
                log.warning("Oxidized service timer init failed: %s", exc)
            if not monitor_state.get("enabled"):
                try:
                    await asyncio.to_thread(signal_monitor.configure_from_settings)
                except Exception as exc:
                    log.warning("Signal monitor service init failed: %s", exc)
        # Read-only config discovery remains active regardless of monitor mode.
        while not stop.is_set():
            try:
                cm._olt_inventory_snapshot = await asyncio.to_thread(load_olt_inventory)
            except Exception as exc:
                # Preserve the last known good snapshot on DB outages. Never
                # interpret a failed DB read as removal of every configured OLT.
                log.warning(
                    "OLT inventory refresh failed: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(stop.wait(), timeout=30.0)
            except asyncio.TimeoutError:
                pass
    finally:
        stopping = time.monotonic()
        try:
            if server is not None:
                await _drain_rpc(server, cm)
            if bras_warmup_task is not None:
                if not bras_warmup_task.done():
                    log.info("Connection shutdown: waiting for BRAS startup")
                    try:
                        await asyncio.wait_for(bras_warmup_task, timeout=15.0)
                    except asyncio.TimeoutError:
                        bras_warmup_task.cancel()
                        await asyncio.gather(bras_warmup_task, return_exceptions=True)
                else:
                    await asyncio.gather(bras_warmup_task, return_exceptions=True)
        finally:
            try:
                log.info("Connection shutdown: stopping incident worker")
                try:
                    from incidents import stop_background as stop_incident_background
                    await asyncio.to_thread(stop_incident_background)
                except Exception:
                    log.exception("incident worker shutdown failed")
                try:
                    from olt_service.signal_monitor import signal_monitor
                    await asyncio.to_thread(signal_monitor.stop, 5.0)
                except Exception:
                    log.exception("signal monitor shutdown failed")
                if cm is not None:
                    closing = time.monotonic()
                    log.info("Connection shutdown: closing %d OLT pools and %d BRAS clients",
                             len(cm._olt_pools), len(cm._bras))
                    await asyncio.to_thread(cm.shutdown)
                    log.info("Connection shutdown: manager closed in %.3fs, total %.3fs",
                             time.monotonic() - closing, time.monotonic() - stopping)
            finally:
                ownership.release()


def main() -> None:
    # Show lifecycle timings without enabling verbose per-session logging.
    logging.basicConfig()
    log.setLevel(getattr(logging, os.environ.get("OLT_LOG_LEVEL", "INFO").upper(), logging.INFO))
    logging.getLogger("connection_manager.interfaces").setLevel(log.level)
    asyncio.run(_run())


if __name__ == "__main__":
    main()
