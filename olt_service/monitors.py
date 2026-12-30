"""Background OLT and BRAS monitoring owned by the standalone connection service.

This module starts OLT health, BRAS health, and Uncfg polling inside the
service process. Activation is gated by an explicit ownership flag so the
service cannot accidentally start a second Telnet owner while Flask still uses
its in-process ConnectionManager.
"""
from __future__ import annotations

import os
from typing import Callable


class MonitorOwnershipError(RuntimeError):
    pass


def build_olt_health_targets(settings: dict) -> list[dict]:
    """Build one health target per management IP, preserving first OLT alias."""
    olts = settings.get("olts", []) if isinstance(settings, dict) else []
    if not isinstance(olts, list):
        raise ValueError("invalid OLT settings")
    targets = []
    seen = set()
    for olt in olts:
        if not isinstance(olt, dict):
            continue
        name = str(olt.get("name") or "").strip()
        host = str(olt.get("host") or "").strip()
        if not name or not host or host in seen:
            continue
        seen.add(host)
        targets.append({"kind": "olt", "name": name, "host": host})
    return targets


def build_bras_health_targets(settings: dict) -> list[dict]:
    """Build one health target per configured BRAS IP/host."""
    if not isinstance(settings, dict) or settings.get("bras") is None:
        return []
    bras_list = settings.get("bras")
    if not isinstance(bras_list, list):
        raise ValueError("invalid BRAS settings")
    targets = []
    seen = set()
    for bras in bras_list:
        if not isinstance(bras, dict):
            continue
        host = str(bras.get("host") or "").strip()
        name = str(bras.get("name") or host).strip()
        if not host or host in seen:
            continue
        seen.add(host)
        targets.append({"kind": "bras", "name": name, "host": host})
    return targets


def start_service_monitors(manager, *,
                           settings_loader: Callable[[], dict] | None = None,
                           environ=None) -> dict:
    """Start OLT health + Uncfg timers in the service process.

    Must only be enabled after Delta 4 has moved all Flask OLT operations to
    this service. The explicit owner guard prevents accidental dual ownership.
    """
    env = os.environ if environ is None else environ
    if env.get("OLT_ENABLE_SERVICE_MONITORS") != "1":
        return {"enabled": False, "reason": "disabled"}
    if env.get("OLT_CONNECTION_OWNER") != "service":
        raise MonitorOwnershipError(
            "service monitors require OLT_CONNECTION_OWNER=service; "
            "do not enable while Flask owns OLT connections"
        )

    if settings_loader is None:
        from db import load_settings
        settings_loader = load_settings

    settings = settings_loader()
    if not isinstance(settings, dict):
        raise ValueError("settings loader returned invalid settings")

    # The target callback re-reads DB settings every health interval, so added,
    # removed or renamed OLTs/BRAS are reflected without restarting the service.
    def targets():
        current = settings_loader()
        return build_olt_health_targets(current) + build_bras_health_targets(current)

    manager.start_health(targets)

    rogue_enabled = bool(settings.get("rogue_enabled"))
    if rogue_enabled:
        try:
            interval = max(30, min(86400, int(settings.get("rogue_check_interval", 300))))
        except (TypeError, ValueError):
            interval = 300
        manager.start_rogue_timer(interval)

    from olt_service.signal_monitor import normalize_signal_monitor_settings, signal_monitor
    sig_cfg = normalize_signal_monitor_settings(settings.get("signal_monitor"))
    signal_monitor.configure_from_settings(settings)

    return {
        "enabled": True,
        "health_targets": len(build_olt_health_targets(settings)),
        "bras_health_targets": len(build_bras_health_targets(settings)),
        "uncfg_enabled": rogue_enabled,
        "uncfg_interval": interval if rogue_enabled else None,
        "signal_monitor_enabled": sig_cfg["enabled"],
    }
