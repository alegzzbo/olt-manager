"""Explicit ownership policy for OLT connection lifecycle tasks.

The Flask process may continue serving HTTP and BRAS functionality when the
standalone Connection Service owns OLT sessions, but it must not warm, probe,
or schedule OLT work through its local ConnectionManager.
"""
from __future__ import annotations

import os


def flask_owns_olt_connections(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return str(env.get("OLT_CONNECTION_OWNER", "flask")).strip().lower() != "service"




class OltOwnershipError(RuntimeError):
    """Raised when a Flask process attempts direct OLT I/O in service-owner mode."""


def olt_connection_process(environ=None) -> str:
    """Return the process role; web processes default to Flask for safe blocking."""
    env = os.environ if environ is None else environ
    role = str(env.get("OLT_CONNECTION_PROCESS", "flask")).strip().lower()
    return role if role in {"flask", "service"} else "flask"


def flask_direct_olt_access_allowed(environ=None) -> bool:
    """Direct OLT I/O is forbidden in Flask whenever the service owns connections."""
    env = os.environ if environ is None else environ
    owner = str(env.get("OLT_CONNECTION_OWNER", "flask")).strip().lower()
    if owner != "service":
        return True
    return olt_connection_process(env) == "service"


def assert_flask_direct_olt_access_allowed(environ=None) -> None:
    """Fail closed before any direct Telnet/SNMP/TCP operation from Flask."""
    if not flask_direct_olt_access_allowed(environ):
        # A route may catch Exception and try to turn it into an ordinary 500.
        # Mark the request so the app's after_request hook upgrades every such
        # response to the contractually correct 503.
        try:
            from flask import g, has_request_context
            if has_request_context():
                g.olt_ownership_violation = True
        except Exception:
            # The guard is also used in non-Flask contexts (e.g. background
            # workers); absence of Flask context must never weaken the block.
            pass
        raise OltOwnershipError(
            "direct OLT access is disabled in this Flask process; "
            "route the operation through the OLT Connection Service RPC"
        )


def flask_olt_warmup_enabled(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return flask_owns_olt_connections(env) and env.get("OLT_WARMUP", "1") != "0"


def flask_olt_health_enabled(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return flask_owns_olt_connections(env) and env.get("OLT_HEALTH", "1") != "0"


def flask_olt_rogue_timer_enabled(environ=None) -> bool:
    return flask_owns_olt_connections(environ)


def olt_rpc_route_enabled(feature_flag: str = "OLT_RPC_ROUTING", environ=None) -> bool:
    """Select RPC for a route; service ownership always forces the RPC path."""
    env = os.environ if environ is None else environ
    owner = str(env.get("OLT_CONNECTION_OWNER", "flask")).strip().lower()
    return owner == "service" or str(env.get(feature_flag, "0")).strip() == "1"



def incident_background_owner_allowed(environ=None) -> bool:
    """Only the configured connection owner runs the periodic incident worker."""
    env = os.environ if environ is None else environ
    owner = str(env.get("OLT_CONNECTION_OWNER", "flask")).strip().lower()
    process = str(env.get("OLT_CONNECTION_PROCESS", "flask")).strip().lower()
    expected = "service" if owner == "service" else "flask"
    return process == expected
