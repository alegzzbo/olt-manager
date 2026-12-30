"""Local Unix-domain-socket RPC server. No network listener and no eval/shell dispatch."""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import socket
import stat
from pathlib import Path
from typing import Awaitable, Callable

log = logging.getLogger(__name__)

from olt_rpc.protocol import (MAX_FRAME_BYTES, RpcProtocolError, decode_message,
                              encode_message, make_response, validate_request)

# Public RPC surface is deliberately narrow. The service owner supplies handlers;
# this module never turns arbitrary client strings into CLI commands.
ALLOWED_METHODS = frozenset({
    "health.ping", "olt.list", "olt.status", "diagnostics.optical",
    "diagnostics.mac", "diagnostics.detail", "onu.register", "onu.delete",
    "onu.action", "port.action", "onu.flap", "onu.migrate",
    "onu.migrate.start", "onu.migrate.status",
    "manager.status", "diagnostics.telnet_stats", "olt.pool.close",
    "events.poll",
    "diagnostics.eth", "diagnostics.state_all", "diagnostics.port_state", "diagnostics.port_admin",
    "diagnostics.port_signals", "diagnostics.olt_ports", "diagnostics.port_state_time",
    "diagnostics.olt_state_time", "diagnostics.onu_interface",
    "diagnostics.port_interface", "diagnostics.search_by_sn",
    "diagnostics.search_by_mac",
    "diagnostics.onu_aggregate", "diagnostics.signal_poll",
    "diagnostics.onu_config", "diagnostics.iface_config",
    "diagnostics.apply_cfg", "diagnostics.olt_clock",
    "diagnostics.olt_uptime", "diagnostics.olt_vlan", "diagnostics.olt_signals_all",
    "diagnostics.snmp_sysinfo", "diagnostics.snmp_interfaces",
    "diagnostics.snmp_walk_debug",
    "incidents.olt_enrichment", "incidents.onus_working", "incidents.onu_states",
    "incidents.port_offline_summary", "incidents.host_alive",
    "reg.free_lead", "reg.check_replace",
    "reg.profiles", "reg.vlan_from_profile", "reg.detect", "reg.unconfigured",
    "onu.copy.read_by_sn", "onu.copy.read_port", "onu.copy.read_port_oxidized", "onu.copy.discover_oxidized_port",
    "oxidized.duplicates.check", "oxidized.duplicates.delete", "oxidized.configure",
    "onu.operation.status",
    "bras.status", "bras.connect", "bras.search", "bras.clear",
    "bras.clear_all", "bras.traffic", "monitor.snapshot", "monitor.reset_olt",
    "monitor.reconcile_pools",
    "uncfg.status", "uncfg.check", "uncfg.remove", "uncfg.configure",
    "signals.configure", "signals.poll_now", "signals.status",
})


class RpcServer:
    def __init__(self, socket_path: str, token: str,
                 handlers: dict[str, Callable[[dict], Awaitable[object]]], *,
                 socket_mode: int = 0o660, max_clients: int = 64):
        if not token or len(token) < 32:
            raise ValueError("RPC token must contain at least 32 characters")
        if socket_mode & 0o007:
            raise ValueError("world permissions are forbidden for RPC socket")
        unknown = set(handlers) - ALLOWED_METHODS
        if unknown:
            raise ValueError(f"unsupported RPC handlers: {sorted(unknown)}")
        self.path = Path(socket_path)
        self.token = token
        self.handlers = dict(handlers)
        self.socket_mode = socket_mode
        self._sem = asyncio.Semaphore(max_clients)
        self._server = None
        # Lifecycle is owned by the event loop running start()/close().
        # Accepted client tasks are tracked so manager resources are not torn
        # down while an RPC handler is still using them.
        self._state = "NEW"
        self._active_clients: set[asyncio.Task] = set()
        self._clients_drained = asyncio.Event()
        self._clients_drained.set()
        self._close_lock = asyncio.Lock()

    @property
    def state(self) -> str:
        return self._state

    @property
    def active_clients(self) -> int:
        return len(self._active_clients)

    async def start(self):
        if self._state != "NEW":
            raise RuntimeError(f"RPC server cannot start from state {self._state}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            st = self.path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(st.st_mode):
                raise RuntimeError("refusing to replace non-socket RPC path")
            self.path.unlink()
        self._server = await asyncio.start_unix_server(self._client_connected, path=str(self.path),
                                                       limit=MAX_FRAME_BYTES + 1)
        os.chmod(self.path, self.socket_mode)
        self._state = "RUNNING"
        return self

    async def close(self, *, timeout: float | None = None):
        """Stop accepting connections and drain every accepted client.

        A timeout does not cancel in-flight RPC handlers: cancelling a write
        handler could make an equipment operation's outcome ambiguous. The
        listener remains closed and a later close() call may finish the drain.
        """
        async with self._close_lock:
            if self._state == "STOPPED":
                return
            self._state = "STOPPING"
            server = self._server
            if server:
                # close() stops accepting immediately. wait_closed() is
                # intentionally deferred until after the RPC drain: on newer
                # asyncio versions it also waits for accepted connections.
                server.close()
            try:
                st = self.path.lstat()
                if stat.S_ISSOCK(st.st_mode):
                    self.path.unlink()
            except FileNotFoundError:
                pass

            if timeout is None:
                await self._clients_drained.wait()
            else:
                await asyncio.wait_for(self._clients_drained.wait(), timeout=max(0.0, timeout))
            if server:
                await server.wait_closed()
                self._server = None
            self._state = "STOPPED"

    def _client_connected(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        # This synchronous callback runs at accept time, so close() cannot miss
        # a connection whose coroutine task has not started yet.
        task = asyncio.create_task(self._serve_client(reader, writer))
        self._active_clients.add(task)
        self._clients_drained.clear()
        task.add_done_callback(self._client_done)

    def _client_done(self, task: asyncio.Task) -> None:
        self._active_clients.discard(task)
        if not self._active_clients:
            self._clients_drained.set()

    async def _serve_client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        async with self._sem:
            request_id = "unknown"
            try:
                frame = await asyncio.wait_for(reader.readline(), timeout=10.0)
                if not frame or len(frame) > MAX_FRAME_BYTES or not frame.endswith(b"\n"):
                    raise RpcProtocolError("missing, incomplete or oversized frame")
                request = validate_request(decode_message(frame[:-1]))
                request_id = request["id"]
                if self._state != "RUNNING":
                    response = make_response(request_id, error=("unavailable", "RPC server is shutting down"))
                elif not hmac.compare_digest(request["token"].encode(), self.token.encode()):
                    response = make_response(request_id, error=("unauthorized", "authentication failed"))
                elif request["method"] not in self.handlers:
                    response = make_response(request_id, error=("not_found", "RPC method unavailable"))
                else:
                    try:
                        handler_timeout = min(
                            900.0, max(150.0, float(request.get("timeout", 150.0))))
                        result = await asyncio.wait_for(
                            self.handlers[request["method"]](request["params"]),
                            timeout=handler_timeout)
                        response = make_response(request_id, result=result)
                    except asyncio.TimeoutError:
                        response = make_response(request_id, error=("timeout", "operation timed out"))
                    except (ValueError, TypeError):
                        response = make_response(request_id, error=("bad_request", "invalid operation parameters"))
                    except Exception as exc:
                        rpc_code = getattr(exc, "rpc_error_code", None)
                        if rpc_code in ("olt_not_found", "olt_unreachable"):
                            response = make_response(request_id, error=(rpc_code, str(exc)))
                        else:
                            log.exception("RPC handler %s failed", request["method"])
                            # Do not expose credentials, command output or tracebacks over RPC.
                            response = make_response(request_id, error=("internal", "operation failed"))
                try:
                    writer.write(encode_message(response))
                    await writer.drain()
                except (ConnectionError, OSError):
                    # The peer may time out or disconnect while the handler
                    # finishes; this must not leak an unhandled task exception.
                    pass
            except (RpcProtocolError, asyncio.TimeoutError, UnicodeError):
                try:
                    writer.write(encode_message(make_response(request_id, error=("bad_request", "invalid RPC request"))))
                    await writer.drain()
                except Exception:
                    pass
            finally:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
