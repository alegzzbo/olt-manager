"""Synchronous Flask-side adapter for read-only OLT RPC methods.

This adapter is opt-in in Delta 1. It does not replace the production
ConnectionManager until the later, explicitly approved cutover stage.
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from typing import Any

from olt_rpc.client import RpcClient, RpcError
from olt_rpc.protocol import RpcProtocolError

_BASE_RPC_CLIENT = RpcClient
_BASE_RPC_CLIENT_CALL = RpcClient.call


class OltRpcUnavailable(RuntimeError):
    """The owning Connection Service cannot complete an RPC request."""


class OltRpcBadRequest(ValueError):
    """The service rejected a typed RPC request as invalid input."""


class OltRpcNotFound(LookupError):
    """The OLT reported that the requested entity does not exist."""


class OltRpcOltUnreachable(ConnectionError):
    """The target OLT is unreachable; the Connection Service itself is healthy."""


def _mark_rpc_unavailable() -> bool:
    """Mark the active Flask request and report whether one was available."""
    try:
        from flask import g, has_request_context
        if has_request_context():
            g.olt_rpc_unavailable = True
            return True
    except Exception:
        # The adapter is also used by non-Flask callers; absence of a request
        # context must not alter the RPC error or weaken service ownership.
        pass
    return False


class OltReadOnlyRpcAdapter:
    def __init__(self, socket_path: str | None = None, token: str | None = None,
                 timeout: float = 30.0):
        self.socket_path = socket_path or os.environ.get(
            "OLT_RPC_SOCKET", "/run/olt-connection/rpc.sock")
        self.token = token if token is not None else os.environ.get("OLT_RPC_TOKEN", "")
        if not isinstance(self.token, str) or len(self.token) < 32:
            # Outside a request, an explicitly supplied bad argument is a
            # constructor validation error (legacy Delta 1 contract). During
            # a Flask request it represents unusable RPC credentials: mark
            # the request and fail closed as an availability error (B3).
            if token is not None and not _mark_rpc_unavailable():
                raise ValueError("OLT RPC token must be a string of at least 32 characters")
            if token is None:
                _mark_rpc_unavailable()
            raise OltRpcUnavailable("OLT Connection Service RPC credentials are not configured")
        self.timeout = timeout

    def _call(self, method: str, params: dict | None = None, *, timeout: float | None = None) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError("synchronous RPC adapter cannot run inside an active event loop")

        client = RpcClient(self.socket_path, self.token,
                           timeout=self.timeout if timeout is None else timeout)
        try:
            # Older installations only have async call(). Choose before sending:
            # retrying a failed call_sync could execute a write twice.
            if (not callable(getattr(client, "call_sync", None))
                    or RpcClient is not _BASE_RPC_CLIENT or RpcClient.call is not _BASE_RPC_CLIENT_CALL):
                return asyncio.run(client.call(method, params or {}))
            return client.call_sync(method, params or {})
        except RpcError as exc:
            # A typed validation or OLT-domain error is not a service outage.
            if exc.code == "bad_request":
                raise OltRpcBadRequest(str(exc)) from exc
            if exc.code == "olt_not_found":
                raise OltRpcNotFound(str(exc)) from exc
            if exc.code == "olt_unreachable":
                raise OltRpcOltUnreachable(str(exc)) from exc
            _mark_rpc_unavailable()
            raise OltRpcUnavailable("OLT Connection Service RPC operation failed") from exc
        except (OSError, TimeoutError, RpcProtocolError) as exc:
            _mark_rpc_unavailable()
            raise OltRpcUnavailable("OLT Connection Service RPC is unavailable") from exc

    def inventory(self) -> dict:
        return self._call("olt.list")

    def status(self, host: str | None = None) -> dict:
        params = {"host": host} if host else {}
        return self._call("olt.status", params)

    def optical(self, olt: str, onu: str, *, no_cache: bool = False) -> dict:
        params = {"olt": olt, "onu": onu}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.optical", params)

    def mac(self, olt: str, onu: str, *, no_cache: bool = False) -> dict:
        params = {"olt": olt, "onu": onu}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.mac", params)

    def detail(self, olt: str, onu: str, *, no_cache: bool = False) -> dict:
        params = {"olt": olt, "onu": onu}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.detail", params, timeout=60.0)

    def eth(self, olt: str, onu: str, *, no_cache: bool = False) -> dict:
        params = {"olt": olt, "onu": onu}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.eth", params, timeout=30.0)

    def state_all(self, olt: str, *, no_cache: bool = False) -> dict:
        params = {"olt": olt}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.state_all", params, timeout=90.0)

    def port_admin(self, olt: str, olt_port: str | None, *, no_cache: bool = False) -> dict:
        if olt_port is None:
            params = {"olt": olt, "all_ports": True}
            if no_cache:
                params["no_cache"] = True
            return self._call("diagnostics.port_admin", params, timeout=30.0)
        params = {"olt": olt, "olt_port": olt_port}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.port_admin", params, timeout=10.0)

    def port_state(self, olt: str, olt_port: str, *, no_cache: bool = False) -> dict:
        params = {"olt": olt, "olt_port": olt_port}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.port_state", params, timeout=45.0)

    def port_signals(self, olt: str, olt_port: str, *, no_cache: bool = False) -> dict:
        params = {"olt": olt, "olt_port": olt_port}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.port_signals", params, timeout=45.0)

    def olt_ports(self, olt: str, *, no_cache: bool = False) -> dict:
        params = {"olt": olt}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.olt_ports", params, timeout=45.0)

    def port_state_time(self, olt: str, olt_port: str, idx_list: list[str], *, no_cache: bool = False) -> dict:
        params = {"olt": olt, "olt_port": olt_port, "idx_list": idx_list}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.port_state_time", params, timeout=180.0)

    def olt_state_time(self, olt: str, idx_list: list[str], *, no_cache: bool = False) -> dict:
        params = {"olt": olt, "idx_list": idx_list}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.olt_state_time", params, timeout=180.0)

    def onu_interface(self, olt: str, onu: str, *, no_cache: bool = False) -> dict:
        params = {"olt": olt, "onu": onu}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.onu_interface", params, timeout=30.0)

    def port_interface(self, olt: str, olt_port: str, *, no_cache: bool = False) -> dict:
        params = {"olt": olt, "olt_port": olt_port}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.port_interface", params, timeout=30.0)

    def search_by_sn(self, olt: str, sn: str) -> dict:
        return self._call("diagnostics.search_by_sn",
                          {"olt": olt, "sn": sn}, timeout=30.0)

    def search_by_mac(self, olt: str, mac: str) -> dict:
        return self._call("diagnostics.search_by_mac",
                          {"olt": olt, "mac": mac}, timeout=75.0)

    # Delta 4D5E-B2: remaining diagnostics are executed by the service owner.
    def onu_aggregate(self, olt: str, onu: str, *, no_cache: bool = False) -> dict:
        params = {"olt": olt, "onu": onu}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.onu_aggregate", params, timeout=60.0)

    def signal_poll(self, olt: str, onu: str, *, no_cache: bool = False) -> dict:
        params = {"olt": olt, "onu": onu}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.signal_poll", params, timeout=30.0)

    def onu_config(self, olt: str, onu: str, vport_idx: int = 1, *, no_cache: bool = False) -> dict:
        params = {"olt": olt, "onu": onu, "vport_idx": vport_idx}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.onu_config", params, timeout=45.0)

    def iface_config(self, olt: str, onu: str, *, no_cache: bool = False) -> dict:
        params = {"olt": olt, "onu": onu}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.iface_config", params, timeout=30.0)

    def apply_cfg(self, params: dict) -> dict:
        return self._call("diagnostics.apply_cfg", params, timeout=120.0)

    def olt_clock(self, olt: str, action: str = "show") -> dict:
        return self._call("diagnostics.olt_clock", {"olt": olt, "action": action}, timeout=30.0)

    def olt_vlan(self, olt: str, vlan: int, *, no_cache: bool = False) -> dict:
        params = {"olt": olt, "vlan": vlan}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.olt_vlan", params, timeout=30.0)

    def olt_uptime(self, olt: str, *, no_cache: bool = False) -> dict:
        params = {"olt": olt}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.olt_uptime", params, timeout=30.0)

    def olt_signals_all(self, olt: str, *, no_cache: bool = False) -> dict:
        params = {"olt": olt}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.olt_signals_all", params, timeout=90.0)

    def snmp_sysinfo(self, olt: str, *, no_cache: bool = False) -> dict:
        params = {"olt": olt}
        if no_cache:
            params["no_cache"] = True
        return self._call("diagnostics.snmp_sysinfo", params, timeout=30.0)

    def snmp_interfaces(self, olt: str, interval: float = 5.0) -> dict:
        return self._call("diagnostics.snmp_interfaces", {
            "olt": olt, "interval": interval,
        }, timeout=90.0)

    def snmp_walk_debug(self, olt: str, oid: str) -> dict:
        return self._call("diagnostics.snmp_walk_debug", {
            "olt": olt, "oid": oid,
        }, timeout=60.0)

    # Delta 4D5D-D3C: incident enrichment and SNMP probes are service-owned.
    def incidents_olt_enrichment(self, olt: str, ports: list[str] | None = None,
                                 window_min: int = 15, started_at: str | None = None,
                                 timeout: float = 2.0) -> dict:
        params = {"olt": olt, "ports": ports or [], "window_min": window_min,
                  "timeout": timeout}
        if started_at is not None:
            params["started_at"] = started_at
        return self._call("incidents.olt_enrichment", params, timeout=45.0)

    def incidents_port_offline_summary(self, olt: str, olt_port: str,
                                       window_min: int | None = None,
                                       timeout: float = 5.0) -> dict:
        params = {"olt": olt, "olt_port": olt_port, "timeout": timeout}
        if window_min is not None:
            params["window_min"] = window_min
        return self._call("incidents.port_offline_summary", params, timeout=30.0)

    def incidents_onus_working(self, olt: str, ifaces: list[str]) -> dict:
        return self._call("incidents.onus_working", {"olt": olt, "ifaces": ifaces}, timeout=15.0)

    def incidents_onu_states(self, olt: str, port: str) -> dict:
        return self._call("incidents.onu_states", {"olt": olt, "port": port}, timeout=30.0)

    def incidents_host_alive(self, host: str, timeout: float = 2.0) -> dict:
        return self._call("incidents.host_alive", {
            "host": host, "timeout": timeout,
        }, timeout=10.0)

    def reg_free_lead(self, olt: str, olt_port: str) -> dict:
        return self._call("reg.free_lead",
                          {"olt": olt, "olt_port": olt_port}, timeout=30.0)

    def reg_check_replace(self, olt: str, replace_sn: str,
                          target_vlan: str = "", selected_port: str = "") -> dict:
        return self._call("reg.check_replace", {
            "olt": olt, "replace_sn": replace_sn,
            "target_vlan": target_vlan, "selected_port": selected_port,
        }, timeout=60.0)

    def reg_profiles(self, olt: str) -> dict:
        return self._call("reg.profiles", {"olt": olt}, timeout=45.0)

    def reg_vlan_from_profile(self, olt: str, profile: str) -> dict:
        return self._call("reg.vlan_from_profile",
                          {"olt": olt, "profile": profile}, timeout=45.0)

    def reg_detect(self, olt: str, sn: str) -> dict:
        return self._call("reg.detect", {"olt": olt, "sn": sn}, timeout=60.0)

    def reg_unconfigured(self, olt: str) -> dict:
        return self._call("reg.unconfigured", {"olt": olt}, timeout=45.0)

    def poll_events(self, *, cursor: str | int = "0-0", instance_id: str | None = None,
                    limit: int = 100) -> dict:
        return self._call("events.poll", {"cursor": cursor,
                                          "instance_id": instance_id,
                                          "limit": limit})

    # Delta 4B: BRAS and connection-monitor operations are routed through the
    # service-owned ConnectionManager. The service constructs every CLI command.
    def bras_status(self) -> dict:
        return self._call("bras.status")

    def bras_connect(self) -> dict:
        return self._call("bras.connect", timeout=60.0)

    def bras_search(self, query: str, *, no_cache: bool = False) -> dict:
        params = {"query": query}
        if no_cache:
            params["no_cache"] = True
        return self._call("bras.search", params, timeout=75.0)

    def bras_clear(self, bras: str, interface: str) -> dict:
        return self._call("bras.clear", {"bras": bras, "interface": interface}, timeout=75.0)

    def bras_clear_all(self, sessions: list[dict]) -> dict:
        return self._call("bras.clear_all", {"sessions": sessions}, timeout=150.0)

    def bras_traffic(self, bras: str, interface: str) -> dict:
        return self._call("bras.traffic", {"bras": bras, "interface": interface}, timeout=75.0)

    def monitor_snapshot(self, probe: bool = False) -> dict:
        return self._call("monitor.snapshot", {"probe": bool(probe)})

    def monitor_reset_olt(self, host: str) -> dict:
        return self._call("monitor.reset_olt", {"host": host})

    def monitor_reconcile_pools(self) -> dict:
        return self._call("monitor.reconcile_pools", {})

    def uncfg_configure(self) -> dict:
        return self._call("uncfg.configure", {})

    def oxidized_configure(self) -> dict:
        return self._call("oxidized.configure", {})

    def signals_configure(self) -> dict:
        return self._call("signals.configure", {})

    def signals_poll_now(self, olt: str | None = None) -> dict:
        params = {"olt": olt} if olt is not None else {}
        return self._call("signals.poll_now", params, timeout=15.0)

    def signals_status(self) -> dict:
        return self._call("signals.status", {}, timeout=10.0)

    # Delta 4D1: ONU registration is executed only by the service-owned manager.
    # Keep these methods alongside Delta 4D2 diagnostics methods.
    def onu_read_by_sn(self, olt: str, sns: list[str], force_iface: str = "") -> dict:
        return self._call("onu.copy.read_by_sn", {
            "olt": olt, "sns": sns, "force_iface": force_iface,
        }, timeout=180.0)

    def onu_read_port(self, olt: str, olt_port: str, phase_filter: str = "all",
                      *, user: str = "", task_id: str | None = None) -> dict:
        params = {"olt": olt, "olt_port": olt_port,
                  "phase_filter": phase_filter, "user": user}
        if task_id is not None:
            params["task_id"] = task_id
        return self._call("onu.copy.read_port", params, timeout=600.0)

    def onu_copy_discover_oxidized_port(self, olt: str, olt_port: str,
                                        phase_filter: str = "all") -> dict:
        return self._call("onu.copy.discover_oxidized_port", {
            "olt": olt, "olt_port": olt_port, "phase_filter": phase_filter,
        }, timeout=90.0)

    def onu_read_port_oxidized(self, olt: str, olt_port: str,
                               phase_filter: str = "all") -> dict:
        return self._call("onu.copy.read_port_oxidized", {
            "olt": olt, "olt_port": olt_port, "phase_filter": phase_filter,
        }, timeout=150.0)

    # Delta 4D4C: Oxidized duplicate operations execute against OLT only
    # inside the service process. Inputs are typed locations, never CLI text.
    def oxidized_duplicates_check(self, locations: list[dict]) -> dict:
        return self._call("oxidized.duplicates.check",
                          {"locations": locations}, timeout=180.0)

    def oxidized_duplicates_delete(self, items: list[dict]) -> dict:
        return self._call("oxidized.duplicates.delete",
                          {"items": items}, timeout=240.0)

    def onu_register(self, params: dict) -> dict:
        return self._call("onu.register", params, timeout=150.0)

    def onu_delete(self, params: dict) -> dict:
        return self._call("onu.delete", params, timeout=90.0)

    def onu_action(self, params: dict) -> dict:
        timeout = 120.0 if params.get("action") == "save" else 90.0
        return self._call("onu.action", params, timeout=timeout)

    def port_action(self, params: dict) -> dict:
        timeout = 120.0 if params.get("action") == "save" else 90.0
        return self._call("port.action", params, timeout=timeout)

    def onu_flap(self, params: dict) -> dict:
        return self._call("onu.flap", params, timeout=120.0)

    def onu_operation_status(self, operation_id: str) -> dict:
        return self._call("onu.operation.status", {"operation_id": operation_id})

    # Delta 4D3A: asynchronous migration job API. The start call returns quickly;
    # callers poll status or subscribe to service events in a later tranche.
    def onu_migrate_start(self, params: dict) -> dict:
        return self._call("onu.migrate.start", params, timeout=30.0)

    def onu_migrate_status(self, operation_id: str) -> dict:
        return self._call("onu.migrate.status", {"operation_id": operation_id})

    # Delta 4C: Uncfg is read/triggered/updated only by the equipment owner.
    def uncfg_status(self) -> dict:
        return self._call("uncfg.status")

    def uncfg_check(self) -> dict:
        return self._call("uncfg.check", timeout=30.0)

    def uncfg_remove(self, olt: str, sn: str) -> dict:
        return self._call("uncfg.remove", {"olt": olt, "sn": sn}, timeout=30.0)
