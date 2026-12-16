"""Read-only discovery of OLT connection targets for the standalone service.

This module deliberately returns metadata only. Credentials remain inside the
service process and are never included in RPC responses or logs.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any, Callable


class ConfigUnavailable(RuntimeError):
    """The authoritative settings database could not be read safely."""


def _read_authoritative_settings() -> dict:
    # Do not accept db.load_settings() fallback defaults on a database outage:
    # an empty fallback could be mistaken for an intentional removal of all OLTs.
    from db import _load_settings_from_db

    status: dict[str, Any] = {}
    settings = _load_settings_from_db(status=status)
    if not status.get("db_ok"):
        raise ConfigUnavailable("settings database is unavailable")
    if not isinstance(settings, dict):
        raise ConfigUnavailable("settings database returned invalid settings")
    return settings


def load_olt_inventory(loader: Callable[[], dict] | None = None) -> dict:
    """Return a safe, deduplicated inventory and opaque configuration revision.

    Multiple logical OLT entries may share one management IP. The current
    ConnectionManager owns pools by host, so only one connection target per
    host is returned. The first configured entry wins, matching existing
    warm-up behaviour. No username, password, community, or command templates
    are returned.
    """
    settings = (loader or _read_authoritative_settings)()
    if not isinstance(settings, dict):
        raise ConfigUnavailable("invalid settings snapshot")

    raw_olts = settings.get("olts", [])
    if not isinstance(raw_olts, list):
        raise ConfigUnavailable("invalid OLT configuration")

    inventory: list[dict[str, Any]] = []
    seen_hosts: set[str] = set()
    fingerprint_payload: list[dict[str, Any]] = []

    for item in raw_olts:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        host = str(item.get("host") or "").strip()
        if not name or not host:
            continue

        # Keep the full configuration only in the hash input. It can include
        # credentials, but the digest is non-reversible and never logged.
        fingerprint_payload.append(item)
        if host in seen_hosts:
            continue
        seen_hosts.add(host)

        try:
            pool_size = max(1, min(16, int(item.get("pool_size") or settings.get("olt_pool_size") or 2)))
        except (TypeError, ValueError):
            pool_size = 2

        inventory.append({
            "name": name,
            "host": host,
            "vendor": str(item.get("vendor") or "zte").strip().lower(),
            "pool_size": pool_size,
        })

    # Include global credentials and defaults in the revision: changing a
    # fallback password must invalidate the service's observed config revision.
    revision_input = {
        "olts": fingerprint_payload,
        "olt_credentials": settings.get("olt_credentials", {}),
        "olt_pool_size": settings.get("olt_pool_size", 2),
        "olt_keepalive_reconnect": settings.get("olt_keepalive_reconnect", True),
    }
    encoded = json.dumps(revision_input, sort_keys=True, ensure_ascii=False,
                         separators=(",", ":"), default=str).encode("utf-8")
    revision = hashlib.sha256(encoded).hexdigest()
    return {"revision": revision, "count": len(inventory), "olts": inventory}
