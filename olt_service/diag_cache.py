"""Bounded, process-local diagnostic read cache with singleflight coalescing.

Used inside the active connection owner (either olt-connection.service or the
single Flask worker in legacy mode). Supports configurable per-scope TTLs from
db.load_settings(), write barriers that prevent stale in-flight reads from
poisoning the cache, and cross-endpoint reuse from OLT-wide snapshots to
per-port diagnostics.
"""
from __future__ import annotations

import copy
import contextvars
import hashlib
import logging
import threading
import time
from collections import Counter, OrderedDict
from concurrent.futures import Future
from contextlib import contextmanager
from typing import Any, Callable

log = logging.getLogger(__name__)

_bypass_cache: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "diag_cache_bypass", default=False
)


def is_cache_bypassed() -> bool:
    """Return True when the current execution context requests live data."""
    return bool(_bypass_cache.get())


@contextmanager
def bypass_diag_cache(enabled: bool = True):
    """Temporarily bypass diagnostic read caches and cross-endpoint reuse."""
    if not enabled:
        yield
        return
    token = _bypass_cache.set(True)
    try:
        yield
    finally:
        _bypass_cache.reset(token)


def parse_no_cache_param(params: Any) -> bool:
    """Validate optional boolean no_cache parameter in an RPC payload."""
    if isinstance(params, dict) and "no_cache" in params:
        val = params["no_cache"]
        if not isinstance(val, bool):
            raise ValueError("no_cache must be boolean")
        return val
    return False

DIAG_CACHE_TTL_DEFAULTS: dict[str, int] = {
    "olt": 15,
    "port": 10,
    "onu": 5,
    "bras": 0,
}
DIAG_CACHE_TTL_KEYS: tuple[str, ...] = ("olt", "port", "onu", "bras")
DIAG_CACHE_TTL_MAX = 300
BRAS_CACHE_TAG = "__bras__"


def valid_diag_cache_ttl(value: Any) -> bool:
    """Strictly accept integers in [0, DIAG_CACHE_TTL_MAX] (reject bool/float/str)."""
    return type(value) is int and 0 <= value <= DIAG_CACHE_TTL_MAX


def normalize_diag_cache_ttl(raw: Any) -> dict[str, int]:
    """Return a clean 4-key TTL dict using defaults for missing/invalid values."""
    src = raw if isinstance(raw, dict) else {}
    out: dict[str, int] = {}
    for key in DIAG_CACHE_TTL_KEYS:
        val = src.get(key)
        if type(val) is int:
            out[key] = max(0, min(DIAG_CACHE_TTL_MAX, val))
        else:
            out[key] = DIAG_CACHE_TTL_DEFAULTS[key]
    return out


def get_diag_cache_ttl(scope: str) -> int:
    """Read live TTL in seconds for *scope* from settings, with safe fallback."""
    default = DIAG_CACHE_TTL_DEFAULTS.get(scope, 0)
    try:
        from db import load_settings
        raw = load_settings().get("diag_cache_ttl")
        if isinstance(raw, dict) and scope in raw:
            val = raw[scope]
            if type(val) is int:
                return max(0, min(DIAG_CACHE_TTL_MAX, val))
        return default
    except Exception:
        return default


def host_key(cfg: dict | None, fallback_name: str = "") -> tuple[str, str, str]:
    """Return safe cache identity (host, vendor, community_hash) for an OLT cfg."""
    data = cfg if isinstance(cfg, dict) else {}
    host = str(data.get("host") or fallback_name or "").strip()
    vendor = str(data.get("vendor") or "zte").strip().lower()
    comm = str(data.get("community") or "")
    comm_id = hashlib.sha256(comm.encode("utf-8")).hexdigest()[:16] if comm else ""
    return host, vendor, comm_id


def is_host_available(host: str) -> bool:
    """Return False when *host* is marked down or its OLT pool is resetting."""
    if not host or host == BRAS_CACHE_TAG:
        return True
    try:
        from connection_manager import cm, host_is_down
        if host_is_down(host):
            return False
        reset_states = getattr(cm, "_reset_states", {})
        if isinstance(reset_states, dict) and reset_states.get(host) in ("closing", "connecting"):
            return False
    except Exception:
        return True
    return True


class _ReadSlot:
    """Handle yielded by DiagReadCache.fetch() for scope-preserving caching."""

    __slots__ = ("hit", "value", "_has_value")

    def __init__(self, hit: bool, value: Any = None):
        self.hit = hit
        self.value = value
        self._has_value = False

    def set(self, value: Any) -> Any:
        self.value = value
        self._has_value = True
        return value


class _Stored:
    """Immutable within the cache. Port lists refer to rows of the same snapshot."""
    __slots__ = ("value", "ports")

    def __init__(self, key, value):
        self.value = copy.deepcopy(value)
        self.ports = None
        if key and key[0] == "port_admin_all" and isinstance(self.value, dict):
            if self.value.get("supported") is False:
                self.ports = {}
            elif self.value.get("ports"):
                self.ports = {r["olt_port"]: r for r in self.value["ports"]
                              if isinstance(r, dict) and "olt_port" in r}
        if key and key[0] == "olt_states":
            rows = self.value.get("states") if isinstance(self.value, dict) else self.value
            if isinstance(rows, list) and rows:
                self.ports = {}
                for row in rows:
                    if isinstance(row, dict):
                        port, sep, _ = str(row.get("idx", "")).partition(":")
                        if sep:
                            self.ports.setdefault(port, []).append(row)
                for group in self.ports.values():
                    group.sort(key=_lead_sort_key)


class DiagReadCache:
    """Process-local LRU + TTL read cache with singleflight and write barriers."""

    def __init__(self, limit: int | None = None, clock: Callable[[], float] = time.monotonic):
        self._limits = {"olt": 128, "port": 256, "onu": 512, "bras": 128, "offline": 512}
        if limit is not None:
            self._limits = dict.fromkeys(self._limits, max(1, int(limit)))
        self._clock = clock
        self._lock = threading.Lock()
        self._buckets = {name: OrderedDict() for name in self._limits}
        self._pending: dict[tuple, tuple[str, tuple[int, int], Future]] = {}
        self._global_gen = 0
        self._host_gen: Counter[str] = Counter()
        self._active_writes: Counter[str] = Counter()
        self._stats: Counter[str] = Counter()
        self._invalidation_hooks: list[Callable[[str | None], None]] = []

    def _evict_host_locked(self, host: str) -> None:
        for cache in self._buckets.values():
            for k, (tag, _, _) in list(cache.items()):
                if tag == host:
                    del cache[k]
        for k, (tag, _, _) in list(self._pending.items()):
            if tag == host:
                del self._pending[k]

    def _run_hooks(self, host: str | None) -> None:
        with self._lock:
            hooks = list(self._invalidation_hooks)
        for hook in hooks:
            try:
                hook(host)
            except Exception as exc:
                log.debug("diag_cache invalidation hook failed: %s", exc)

    @staticmethod
    def _bucket_name(scope, key):
        if key and key[0] == "onu_offline_time":
            return "offline"
        if key and key[0] == "port_offline_summary":
            return "port"
        return scope

    def _store_locked(self, scope, host, key, stored):
        name = self._bucket_name(scope, key)
        cache = self._buckets[name]
        cache[key] = (host, self._clock(), stored)
        cache.move_to_end(key)
        if len(cache) > self._limits[name]:
            cache.popitem(last=False)
            self._stats[f"evictions_{name}"] += 1

    def register_invalidation_hook(self, hook: Callable[[str | None], None]) -> None:
        with self._lock:
            if hook not in self._invalidation_hooks:
                self._invalidation_hooks.append(hook)

    def record_reuse_hit(self) -> None:
        with self._lock:
            self._stats["reuse_hits"] += 1

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            data = dict(self._stats)
            data["entries"] = sum(map(len, self._buckets.values()))
            for name, cache in self._buckets.items():
                data[f"entries_{name}"] = len(cache)
                data.setdefault(f"evictions_{name}", 0)
            data["pending"] = len(self._pending)
            return data

    def get(
        self,
        scope: str,
        host: str,
        key: tuple,
        *,
        ttl: int | None = None,
        available: Callable[[], bool] | None = None,
    ) -> tuple[bool, Any]:
        return self._lookup(scope, host, key, ttl, available)

    def port_slice(self, host, key, port, ttl):
        hit, value = self._lookup("olt", host, key, ttl, lambda: is_host_available(host), port)
        return value if hit else None

    def _lookup(self, scope, host, key, ttl, available, port=None):
        if is_cache_bypassed():
            return False, None
        effective_ttl = get_diag_cache_ttl(scope) if ttl is None else max(0, int(ttl))
        if effective_ttl <= 0:
            return False, None
        if available is not None and not available():
            return False, None
        cache = self._buckets[self._bucket_name(scope, key)]
        now = self._clock()
        with self._lock:
            if self._active_writes[host] > 0:
                return False, None
            entry = cache.get(key)
            if entry is None:
                return False, None
            tag, stored_at, value = entry
            if tag != host or now - stored_at >= effective_ttl:
                del cache[key]
                return False, None
            cache.move_to_end(key)
        if port is not None:
            if value.ports is None:
                return False, None
            if key[0] == "port_admin_all":
                if value.value.get("supported") is False:
                    return True, {"supported": False}
                row = value.ports.get(port, {})
                return True, {"ifindex": row.get("ifindex"), "if_admin_status": row.get("if_admin_status")}
            return True, copy.deepcopy(value.ports.get(port, []))
        return True, copy.deepcopy(value.value)

    def put(self, host: str, key: tuple, value: Any) -> None:
        """Store a value under *host* if no write barrier is active."""
        stored = _Stored(key, value)
        with self._lock:
            if self._active_writes[host] > 0:
                return
            self._store_locked("olt", host, key, stored)

    def read(
        self,
        scope: str,
        host: str,
        key: tuple,
        operation: Callable[[], Any],
        *,
        valid: Callable[[Any], bool] = lambda _: True,
        ttl: int | None = None,
        available: Callable[[], bool] | None = None,
    ) -> Any:
        """Read through TTL cache and coalesce concurrent identical operations."""
        cache = self._buckets[self._bucket_name(scope, key)]
        force_fresh = is_cache_bypassed()
        effective_ttl = get_diag_cache_ttl(scope) if ttl is None else max(0, int(ttl))
        avail = True if available is None else bool(available())
        bypass = False
        refresh_only = False
        leader = False
        future: Future | None = None
        gen: tuple[int, int] = (0, 0)

        hit: _Stored | None = None
        with self._lock:
            self._stats["requests"] += 1
            if self._active_writes[host] > 0 or not avail:
                self._stats["bypass"] += 1
                bypass = True
            elif force_fresh:
                self._stats["bypass"] += 1
                self._stats["executed"] += 1
                gen = (self._global_gen, self._host_gen[host])
                refresh_only = True
            else:
                if effective_ttl > 0:
                    entry = cache.get(key)
                    if entry is not None:
                        tag, stored_at, cached_val = entry
                        if tag == host and self._clock() - stored_at < effective_ttl:
                            cache.move_to_end(key)
                            self._stats["hits"] += 1
                            hit = cached_val
                        else:
                            del cache[key]
                if hit is None:
                    pending = self._pending.get(key)
                    if pending is not None:
                        future = pending[2]
                        self._stats["joined"] += 1
                    else:
                        gen = (self._global_gen, self._host_gen[host])
                        future = Future()
                        self._pending[key] = (host, gen, future)
                        leader = True
                        self._stats["executed"] += 1

        if hit is not None:
            return copy.deepcopy(hit.value)
        if bypass:
            return operation()
        if refresh_only:
            try:
                result = operation()
            except BaseException:
                with self._lock:
                    self._stats["errors"] += 1
                raise
            still_available = True if available is None else bool(available())
            should_store = effective_ttl > 0 and still_available and bool(valid(result))
            stored = _Stored(key, result) if should_store else None
            if should_store:
                with self._lock:
                    if (
                        self._active_writes[host] == 0
                        and (self._global_gen, self._host_gen[host]) == gen
                    ):
                        self._store_locked(scope, host, key, stored)
            return result
        if not leader:
            assert future is not None
            return copy.deepcopy(future.result())

        assert future is not None
        try:
            result = operation()
            still_available = True if available is None else bool(available())
            should_store = effective_ttl > 0 and still_available and bool(valid(result))
            stored = _Stored(key, result) if should_store else None
            with self._lock:
                if (
                    should_store
                    and self._active_writes[host] == 0
                    and (self._global_gen, self._host_gen[host]) == gen
                ):
                    self._store_locked(scope, host, key, stored)
            future.set_result(copy.deepcopy(result))
            return result
        except BaseException as exc:
            with self._lock:
                self._stats["errors"] += 1
            future.set_exception(exc)
            raise
        finally:
            with self._lock:
                cur = self._pending.get(key)
                if cur is not None and cur[2] is future:
                    del self._pending[key]

    @contextmanager
    def fetch(
        self,
        scope: str,
        host: str,
        key: tuple,
        *,
        valid: Callable[[Any], bool] = lambda _: True,
        ttl: int | None = None,
        available: Callable[[], bool] | None = None,
    ):
        """Scope-preserving context manager equivalent to read()."""
        cache = self._buckets[self._bucket_name(scope, key)]
        force_fresh = is_cache_bypassed()
        effective_ttl = get_diag_cache_ttl(scope) if ttl is None else max(0, int(ttl))
        avail = True if available is None else bool(available())
        bypass = False
        refresh_only = False
        leader = False
        future: Future | None = None
        gen: tuple[int, int] = (0, 0)
        hit_val: Any = None
        cache_hit = False

        with self._lock:
            self._stats["requests"] += 1
            if self._active_writes[host] > 0 or not avail:
                self._stats["bypass"] += 1
                bypass = True
            elif force_fresh:
                self._stats["bypass"] += 1
                self._stats["executed"] += 1
                gen = (self._global_gen, self._host_gen[host])
                refresh_only = True
            else:
                if effective_ttl > 0:
                    entry = cache.get(key)
                    if entry is not None:
                        tag, stored_at, cached_val = entry
                        if tag == host and self._clock() - stored_at < effective_ttl:
                            cache.move_to_end(key)
                            self._stats["hits"] += 1
                            hit_val = cached_val.value
                            cache_hit = True
                        else:
                            del cache[key]
                if not cache_hit:
                    pending = self._pending.get(key)
                    if pending is not None:
                        future = pending[2]
                        self._stats["joined"] += 1
                    else:
                        gen = (self._global_gen, self._host_gen[host])
                        future = Future()
                        self._pending[key] = (host, gen, future)
                        leader = True
                        self._stats["executed"] += 1

        if cache_hit:
            yield _ReadSlot(True, copy.deepcopy(hit_val))
            return
        if bypass:
            yield _ReadSlot(False)
            return
        if refresh_only:
            slot = _ReadSlot(False)
            try:
                yield slot
            except BaseException:
                with self._lock:
                    self._stats["errors"] += 1
                raise
            else:
                if slot._has_value:
                    result = slot.value
                    still_available = True if available is None else bool(available())
                    should_store = effective_ttl > 0 and still_available and bool(valid(result))
                    stored = _Stored(key, result) if should_store else None
                    if should_store:
                        with self._lock:
                            if (
                                self._active_writes[host] == 0
                                and (self._global_gen, self._host_gen[host]) == gen
                            ):
                                self._store_locked(scope, host, key, stored)
            return
        if not leader:
            assert future is not None
            yield _ReadSlot(True, copy.deepcopy(future.result()))
            return

        assert future is not None
        slot = _ReadSlot(False)
        try:
            yield slot
        except BaseException as exc:
            with self._lock:
                self._stats["errors"] += 1
            future.set_exception(exc)
            raise
        else:
            if not slot._has_value:
                future.set_exception(RuntimeError("diagnostic read aborted without result"))
                return
            result = slot.value
            still_available = True if available is None else bool(available())
            should_store = effective_ttl > 0 and still_available and bool(valid(result))
            stored = _Stored(key, result) if should_store else None
            with self._lock:
                if (
                    should_store
                    and self._active_writes[host] == 0
                    and (self._global_gen, self._host_gen[host]) == gen
                ):
                    self._store_locked(scope, host, key, stored)
            future.set_result(copy.deepcopy(result))
        finally:
            with self._lock:
                cur = self._pending.get(key)
                if cur is not None and cur[2] is future:
                    del self._pending[key]

    def invalidate(self, host: str | None = None) -> None:
        """Invalidate cached entries globally (host=None) or for one *host*."""
        with self._lock:
            if host is None:
                self._global_gen += 1
                for cache in self._buckets.values():
                    cache.clear()
                self._pending.clear()
            else:
                self._host_gen[host] += 1
                self._stats["invalidations"] += 1
                self._evict_host_locked(host)
        self._run_hooks(host)

    def clear(self) -> None:
        self.invalidate(None)

    @contextmanager
    def barrier(self, host: str):
        """Bypass caching and prevent concurrent reads from populating stale data."""
        with self._lock:
            self._active_writes[host] += 1
            self._host_gen[host] += 1
            self._stats["invalidations"] += 1
            self._evict_host_locked(host)
        self._run_hooks(host)
        try:
            yield
        finally:
            with self._lock:
                self._host_gen[host] += 1
                self._evict_host_locked(host)
                self._active_writes[host] -= 1
                if self._active_writes[host] <= 0:
                    del self._active_writes[host]
            self._run_hooks(host)


diag_cache = DiagReadCache()


# ─── Key builders & OLT → Port cross-endpoint reuse ──────────────────────────

def olt_states_key(cfg: dict | None, olt_name: str = "") -> tuple:
    return ("olt_states", *host_key(cfg, olt_name))


def port_states_key(cfg: dict | None, olt_port: str, olt_name: str = "") -> tuple:
    return ("port_state", *host_key(cfg, olt_name), olt_port)


def port_offline_key(cfg: dict | None, olt_port: str, olt_name: str = "") -> tuple:
    return ("port_offline", *host_key(cfg, olt_name), olt_port)


def onu_offline_time_key(cfg: dict | None, idx: str, olt_name: str = "") -> tuple:
    return ("onu_offline_time", host_key(cfg, olt_name)[0], idx)


def port_admin_all_key(cfg: dict | None, olt_name: str = "") -> tuple:
    return ("port_admin_all", *host_key(cfg, olt_name))


def port_admin_key(cfg: dict | None, olt_port: str, olt_name: str = "") -> tuple:
    return ("port_admin", *host_key(cfg, olt_name), olt_port)


def _lead_sort_key(row: dict) -> tuple[int, str]:
    idx = str(row.get("idx", ""))
    try:
        return (int(idx.rsplit(":", 1)[-1]), idx)
    except (TypeError, ValueError):
        return (10**9, idx)


def reuse_port_states_from_olt(
    cfg: dict | None,
    olt_port: str,
    olt_name: str = "",
) -> list[dict] | None:
    """Return port ONU states sliced from a fresh OLT-wide state cache, or None."""
    if is_cache_bypassed() or get_diag_cache_ttl("port") <= 0:
        return None
    ttl = get_diag_cache_ttl("olt")
    host = host_key(cfg, olt_name)[0]
    filtered = diag_cache.port_slice(host, olt_states_key(cfg, olt_name),
                                      olt_port.removeprefix("gpon-olt_"), ttl)
    if filtered is None:
        return None
    diag_cache.record_reuse_hit()
    return filtered


def reuse_port_offline_from_olt(
    cfg: dict | None,
    community: str,
    idx_list: list[str],
    olt_name: str = "",
) -> dict | None:
    """Return SNMP port offline times/causes from a fresh OLT-wide walk, or None."""
    if is_cache_bypassed() or get_diag_cache_ttl("port") <= 0 or get_diag_cache_ttl("olt") <= 0:
        return None
    host, vendor, _ = host_key(cfg, olt_name)
    if not is_host_available(host):
        return None
    if community and vendor in ("zte", "zte_c620"):
        from olt_rpc.state import cached_olt_offline_info
        info_map = cached_olt_offline_info(cfg or {}, community, idx_list)
        if info_map is not None:
            times = {}
            for idx in idx_list:
                info = info_map.get(idx)
                if isinstance(info, dict):
                    times[idx] = {
                        "time": info.get("time") or "N/A",
                        "cause": info.get("cause", ""),
                    }
                elif isinstance(info, str):
                    times[idx] = {"time": info or "N/A", "cause": ""}
                else:
                    times[idx] = {"time": "N/A", "cause": ""}
            diag_cache.record_reuse_hit()
            return {"times": times, "source": "snmp"}
    return None


def reuse_telnet_offline_times(
    cfg: dict | None,
    idx_list: list[str],
    olt_name: str = "",
    *,
    scopes: tuple[str, ...] = ("olt", "port"),
) -> dict[str, str]:
    """Return cached per-ONU Telnet offline timestamps found in any active scope."""
    if is_cache_bypassed():
        return {}
    active_scopes = [(s, ttl) for s in scopes if (ttl := get_diag_cache_ttl(s)) > 0]
    if not active_scopes or not idx_list:
        return {}
    host = host_key(cfg, olt_name)[0]
    if not is_host_available(host):
        return {}
    found: dict[str, str] = {}
    for idx in idx_list:
        key = onu_offline_time_key(cfg, idx, olt_name)
        for scope, ttl in active_scopes:
            hit, value = diag_cache.get(scope, host, key, ttl=ttl)
            if hit and isinstance(value, str):
                found[idx] = value
                break
    if found:
        diag_cache.record_reuse_hit()
    return found


def store_telnet_offline_times(
    cfg: dict | None,
    times_map: dict[str, str],
    olt_name: str = "",
    *,
    scope: str = "olt",
) -> None:
    """Cache per-ONU Telnet offline timestamps when *scope* TTL > 0."""
    if not times_map or get_diag_cache_ttl(scope) <= 0:
        return
    host = host_key(cfg, olt_name)[0]
    if not is_host_available(host):
        return
    for idx, stamp in times_map.items():
        if isinstance(stamp, str) and stamp:
            diag_cache.put(host, onu_offline_time_key(cfg, idx, olt_name), stamp)


def reuse_port_admin_from_olt(
    cfg: dict | None,
    olt_port: str,
    olt_name: str = "",
) -> dict | None:
    """Return single-port ifAdminStatus from a fresh all-ports cache, or None."""
    if is_cache_bypassed() or get_diag_cache_ttl("port") <= 0:
        return None
    host = host_key(cfg, olt_name)[0]
    row = diag_cache.port_slice(host, port_admin_all_key(cfg, olt_name),
                                olt_port, get_diag_cache_ttl("olt"))
    if row is not None:
        diag_cache.record_reuse_hit()
    return row
