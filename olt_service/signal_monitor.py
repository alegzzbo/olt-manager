"""GPON optical attenuation monitoring, compact DB history, SN tracking and alerting."""
from __future__ import annotations

import asyncio
import datetime
import logging
import math
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable

log = logging.getLogger(__name__)

SIGNAL_MONITOR_DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "interval_min": 120,
    "retention_days": 30,
    "deadband_db": 0.5,
    "heartbeat_hours": 24,
    "atten_onu_threshold": 28.0,
    "atten_olt_threshold": 28.0,
    "port_bad_pct": 30,
    "port_min_online": 5,
    "port_recover_hysteresis": 5,
    "notify_onu_problem": False,
    "notify_onu_recovered": False,
    "notify_olt_problem": False,
    "notify_olt_recovered": False,
}

SIGNAL_THRESHOLD_KEYS = frozenset({
    "atten_onu_threshold",
    "atten_olt_threshold",
    "port_bad_pct",
    "port_min_online",
    "port_recover_hysteresis",
})

_BOOL_KEYS = frozenset({
    "enabled",
    "notify_onu_problem",
    "notify_onu_recovered",
    "notify_olt_problem",
    "notify_olt_recovered",
})
_INT_RANGES: dict[str, tuple[int, int]] = {
    "interval_min": (60, 1440),
    "retention_days": (1, 365),
    "heartbeat_hours": (1, 168),
    "port_bad_pct": (1, 100),
    "port_min_online": (1, 128),
    "port_recover_hysteresis": (0, 50),
}
_FLOAT_RANGES: dict[str, tuple[float, float]] = {
    "deadband_db": (0.0, 5.0),
    "atten_onu_threshold": (10.0, 50.0),
    "atten_olt_threshold": (10.0, 50.0),
}

_PARTITION_NAME_RE = re.compile(r"^p(\d{8})$")
_MAX_WORKERS = 2
_PRUNE_INTERVAL_SEC = 86400
_POLL_RETRY_BACKOFF_SEC = 900
_GET_MANY_BATCH_ONUS = 16
_TICK_INTERVAL_SEC = 30.0
_ZTE_VENDORS = frozenset({"zte", "zte_c620"})


def normalize_signal_monitor_settings(raw: Any) -> dict[str, Any]:
    """Merge *raw* over SIGNAL_MONITOR_DEFAULTS, coercing out-of-range values safely."""
    out = dict(SIGNAL_MONITOR_DEFAULTS)
    if not isinstance(raw, dict):
        return out
    for key in _BOOL_KEYS:
        if key in raw:
            out[key] = bool(raw[key])
    for key, (lo, hi) in _INT_RANGES.items():
        if key in raw and not isinstance(raw[key], bool):
            try:
                val = int(raw[key])
            except (TypeError, ValueError):
                continue
            out[key] = max(lo, min(hi, val))
    for key, (lo, hi) in _FLOAT_RANGES.items():
        if key in raw and not isinstance(raw[key], bool):
            try:
                val = float(raw[key])
            except (TypeError, ValueError):
                continue
            if math.isfinite(val):
                out[key] = max(lo, min(hi, round(val, 2)))
    return out


def validate_signal_monitor_settings(raw: Any) -> tuple[bool, str]:
    """Strictly validate incoming signal_monitor settings payload."""
    if not isinstance(raw, dict):
        return False, "Некорректные настройки мониторинга сигналов"
    allowed = set(SIGNAL_MONITOR_DEFAULTS)
    for key, value in raw.items():
        if key not in allowed:
            return False, f"Неизвестный параметр signal_monitor.{key}"
        if key in _BOOL_KEYS:
            if not isinstance(value, bool):
                return False, f"signal_monitor.{key} — ожидается логическое значение"
        elif key in _INT_RANGES:
            lo, hi = _INT_RANGES[key]
            if type(value) is not int or not (lo <= value <= hi):
                return False, f"signal_monitor.{key} — укажите целое число от {lo} до {hi}"
        elif key in _FLOAT_RANGES:
            lo, hi = _FLOAT_RANGES[key]
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return False, f"signal_monitor.{key} — укажите число от {lo:g} до {hi:g}"
            fval = float(value)
            if not math.isfinite(fval) or not (lo <= fval <= hi):
                return False, f"signal_monitor.{key} — укажите число от {lo:g} до {hi:g}"
    return True, ""


def _to_x100(val: Any) -> int | None:
    """Encode dB/dBm reading to SMALLINT-safe centi-units, rejecting junk outliers."""
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f < -200.0 or f > 200.0:
        return None
    return int(round(f * 100))


def from_x100(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return round(int(val) / 100.0, 2)
    except (TypeError, ValueError):
        return None


def _utc_day_start(ts: int) -> int:
    return (int(ts) // 86400) * 86400


def _partition_name(day_start_ts: int) -> str:
    dt = datetime.datetime.fromtimestamp(day_start_ts, tz=datetime.timezone.utc)
    return "p" + dt.strftime("%Y%m%d")


def build_daily_partition_defs(now_ts: int | None = None, *,
                               past_days: int = 1, ahead_days: int = 7) -> list[tuple[str, int]]:
    """Return [(partition_name, upper_bound_exclusive_ts), ...] in ascending order."""
    base = _utc_day_start(int(time.time() if now_ts is None else now_ts))
    defs: list[tuple[str, int]] = []
    for offset in range(-past_days, ahead_days + 1):
        day_start = base + offset * 86400
        defs.append((_partition_name(day_start), day_start + 86400))
    return defs


# ─── DATABASE SCHEMA & PARTITIONS ─────────────────────────────────────────────

_SIGNAL_SCHEMA_SQLITE = """
    CREATE TABLE IF NOT EXISTS signal_sn (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        sn TEXT NOT NULL UNIQUE
    );
    CREATE TABLE IF NOT EXISTS signal_onu_current (
        id                INTEGER PRIMARY KEY AUTOINCREMENT,
        olt               TEXT    NOT NULL,
        port              TEXT    NOT NULL,
        onu_iface         TEXT    NOT NULL,
        sn_id             INTEGER NOT NULL DEFAULT 0,
        sn                TEXT    NOT NULL DEFAULT '',
        is_online         INTEGER NOT NULL DEFAULT 0,
        dn_atten_x100     INTEGER DEFAULT NULL,
        up_atten_x100     INTEGER DEFAULT NULL,
        onu_rx_x100       INTEGER DEFAULT NULL,
        olt_rx_x100       INTEGER DEFAULT NULL,
        olt_tx_x100       INTEGER DEFAULT NULL,
        onu_tx_x100       INTEGER DEFAULT NULL,
        updated_at        INTEGER NOT NULL DEFAULT 0,
        last_hist_ts      INTEGER NOT NULL DEFAULT 0,
        last_hist_dn_x100 INTEGER DEFAULT NULL,
        last_hist_up_x100 INTEGER DEFAULT NULL,
        last_hist_sn_id   INTEGER NOT NULL DEFAULT 0,
        UNIQUE (olt, onu_iface)
    );
    CREATE INDEX IF NOT EXISTS idx_sigcur_olt_port ON signal_onu_current(olt, port);
    CREATE INDEX IF NOT EXISTS idx_sigcur_sn       ON signal_onu_current(sn);
    CREATE INDEX IF NOT EXISTS idx_sigcur_dn       ON signal_onu_current(is_online, dn_atten_x100);
    CREATE INDEX IF NOT EXISTS idx_sigcur_up       ON signal_onu_current(is_online, up_atten_x100);
    CREATE TABLE IF NOT EXISTS signal_sn_history (
        id            INTEGER PRIMARY KEY AUTOINCREMENT,
        onu_id        INTEGER NOT NULL,
        sn            TEXT    NOT NULL,
        first_seen_at INTEGER NOT NULL,
        last_seen_at  INTEGER NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_sigsnh_onu_ts ON signal_sn_history(onu_id, first_seen_at);
    CREATE INDEX IF NOT EXISTS idx_sigsnh_sn     ON signal_sn_history(sn);
    CREATE TABLE IF NOT EXISTS signal_history (
        onu_id        INTEGER NOT NULL,
        ts            INTEGER NOT NULL,
        sn_id         INTEGER NOT NULL DEFAULT 0,
        dn_atten_x100 INTEGER DEFAULT NULL,
        up_atten_x100 INTEGER DEFAULT NULL,
        onu_rx_x100   INTEGER DEFAULT NULL,
        olt_rx_x100   INTEGER DEFAULT NULL,
        PRIMARY KEY (onu_id, ts)
    ) WITHOUT ROWID;
    CREATE INDEX IF NOT EXISTS idx_sighist_ts ON signal_history(ts);
    CREATE TABLE IF NOT EXISTS signal_port_state (
        olt               TEXT    NOT NULL,
        port              TEXT    NOT NULL,
        online_count      INTEGER NOT NULL DEFAULT 0,
        total_count       INTEGER NOT NULL DEFAULT 0,
        bad_onu_count     INTEGER NOT NULL DEFAULT 0,
        bad_olt_count     INTEGER NOT NULL DEFAULT 0,
        bad_onu_pct       REAL    NOT NULL DEFAULT 0,
        bad_olt_pct       REAL    NOT NULL DEFAULT 0,
        onu_problem       INTEGER NOT NULL DEFAULT 0,
        olt_problem       INTEGER NOT NULL DEFAULT 0,
        onu_problem_since INTEGER NOT NULL DEFAULT 0,
        olt_problem_since INTEGER NOT NULL DEFAULT 0,
        updated_at        INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (olt, port)
    );
    CREATE TABLE IF NOT EXISTS signal_olt_state (
        olt              TEXT    PRIMARY KEY,
        host             TEXT    NOT NULL DEFAULT '',
        last_poll_at     INTEGER NOT NULL DEFAULT 0,
        last_ok_at       INTEGER NOT NULL DEFAULT 0,
        last_duration_ms INTEGER NOT NULL DEFAULT 0,
        total_onus       INTEGER NOT NULL DEFAULT 0,
        online_onus      INTEGER NOT NULL DEFAULT 0,
        last_error       TEXT    NOT NULL DEFAULT ''
    );
"""


def _signal_mariadb_statements(now_ts: int | None = None) -> list[str]:
    defs = build_daily_partition_defs(now_ts=now_ts, past_days=1, ahead_days=7)
    part_lines = [f"PARTITION {name} VALUES LESS THAN ({upper})" for name, upper in defs]
    part_lines.append("PARTITION p_future VALUES LESS THAN MAXVALUE")
    partitions_sql = ",\n        ".join(part_lines)
    return [
        """CREATE TABLE IF NOT EXISTS signal_sn (
            id INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
            sn VARCHAR(64) NOT NULL,
            UNIQUE KEY uq_signal_sn (sn)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS signal_onu_current (
            id                INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
            olt               VARCHAR(128) NOT NULL,
            port              VARCHAR(64)  NOT NULL,
            onu_iface         VARCHAR(64)  NOT NULL,
            sn_id             INT UNSIGNED NOT NULL DEFAULT 0,
            sn                VARCHAR(64)  NOT NULL DEFAULT '',
            is_online         TINYINT      NOT NULL DEFAULT 0,
            dn_atten_x100     SMALLINT     DEFAULT NULL,
            up_atten_x100     SMALLINT     DEFAULT NULL,
            onu_rx_x100       SMALLINT     DEFAULT NULL,
            olt_rx_x100       SMALLINT     DEFAULT NULL,
            olt_tx_x100       SMALLINT     DEFAULT NULL,
            onu_tx_x100       SMALLINT     DEFAULT NULL,
            updated_at        INT UNSIGNED NOT NULL DEFAULT 0,
            last_hist_ts      INT UNSIGNED NOT NULL DEFAULT 0,
            last_hist_dn_x100 SMALLINT     DEFAULT NULL,
            last_hist_up_x100 SMALLINT     DEFAULT NULL,
            last_hist_sn_id   INT UNSIGNED NOT NULL DEFAULT 0,
            UNIQUE KEY uq_sigcur_olt_iface (olt, onu_iface),
            INDEX idx_sigcur_olt_port (olt, port),
            INDEX idx_sigcur_sn (sn),
            INDEX idx_sigcur_dn (is_online, dn_atten_x100),
            INDEX idx_sigcur_up (is_online, up_atten_x100)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS signal_sn_history (
            id            INT UNSIGNED NOT NULL AUTO_INCREMENT PRIMARY KEY,
            onu_id        INT UNSIGNED NOT NULL,
            sn            VARCHAR(64)  NOT NULL,
            first_seen_at INT UNSIGNED NOT NULL,
            last_seen_at  INT UNSIGNED NOT NULL,
            INDEX idx_sigsnh_onu_ts (onu_id, first_seen_at),
            INDEX idx_sigsnh_sn (sn)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        f"""CREATE TABLE IF NOT EXISTS signal_history (
            onu_id        INT UNSIGNED NOT NULL,
            ts            INT UNSIGNED NOT NULL,
            sn_id         INT UNSIGNED NOT NULL DEFAULT 0,
            dn_atten_x100 SMALLINT     DEFAULT NULL,
            up_atten_x100 SMALLINT     DEFAULT NULL,
            onu_rx_x100   SMALLINT     DEFAULT NULL,
            olt_rx_x100   SMALLINT     DEFAULT NULL,
            PRIMARY KEY (onu_id, ts)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        PARTITION BY RANGE (ts) (
        {partitions_sql}
        )""",
        """CREATE TABLE IF NOT EXISTS signal_port_state (
            olt               VARCHAR(128) NOT NULL,
            port              VARCHAR(64)  NOT NULL,
            online_count      INT UNSIGNED NOT NULL DEFAULT 0,
            total_count       INT UNSIGNED NOT NULL DEFAULT 0,
            bad_onu_count     INT UNSIGNED NOT NULL DEFAULT 0,
            bad_olt_count     INT UNSIGNED NOT NULL DEFAULT 0,
            bad_onu_pct       FLOAT        NOT NULL DEFAULT 0,
            bad_olt_pct       FLOAT        NOT NULL DEFAULT 0,
            onu_problem       TINYINT      NOT NULL DEFAULT 0,
            olt_problem       TINYINT      NOT NULL DEFAULT 0,
            onu_problem_since INT UNSIGNED NOT NULL DEFAULT 0,
            olt_problem_since INT UNSIGNED NOT NULL DEFAULT 0,
            updated_at        INT UNSIGNED NOT NULL DEFAULT 0,
            PRIMARY KEY (olt, port)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
        """CREATE TABLE IF NOT EXISTS signal_olt_state (
            olt              VARCHAR(128) NOT NULL PRIMARY KEY,
            host             VARCHAR(128) NOT NULL DEFAULT '',
            last_poll_at     INT UNSIGNED NOT NULL DEFAULT 0,
            last_ok_at       INT UNSIGNED NOT NULL DEFAULT 0,
            last_duration_ms INT UNSIGNED NOT NULL DEFAULT 0,
            total_onus       INT UNSIGNED NOT NULL DEFAULT 0,
            online_onus      INT UNSIGNED NOT NULL DEFAULT 0,
            last_error       TEXT         NOT NULL
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""",
    ]


def ensure_mariadb_partitions(conn, now_ts: int | None = None, ahead_days: int = 7) -> int:
    """Ensure daily UTC partitions exist on MariaDB signal_history through today + ahead_days."""
    base = _utc_day_start(int(time.time() if now_ts is None else now_ts))
    with conn.cursor() as cur:
        cur.execute(
            "SELECT PARTITION_NAME, PARTITION_DESCRIPTION "
            "FROM INFORMATION_SCHEMA.PARTITIONS "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'signal_history'"
        )
        rows = list(cur.fetchall())
    if not rows:
        return 0
    existing_names: set[str] = set()
    has_future = False
    max_bound = 0
    for row in rows:
        pname = row.get("PARTITION_NAME") if isinstance(row, dict) else row[0]
        pdesc = row.get("PARTITION_DESCRIPTION") if isinstance(row, dict) else row[1]
        if not pname:
            return 0  # table is not partitioned
        existing_names.add(str(pname))
        if str(pdesc).upper() == "MAXVALUE" and str(pname) == "p_future":
            has_future = True
            continue
        try:
            bound = int(pdesc)
            if bound > max_bound:
                max_bound = bound
        except (TypeError, ValueError):
            continue
    if not has_future:
        return 0
    new_defs: list[tuple[str, int]] = []
    for offset in range(0, ahead_days + 1):
        day_start = base + offset * 86400
        upper = day_start + 86400
        pname = _partition_name(day_start)
        if upper > max_bound and pname not in existing_names:
            new_defs.append((pname, upper))
    if not new_defs:
        return 0
    clauses = [f"PARTITION {name} VALUES LESS THAN ({upper})" for name, upper in new_defs]
    clauses.append("PARTITION p_future VALUES LESS THAN MAXVALUE")
    sql = f"ALTER TABLE signal_history REORGANIZE PARTITION p_future INTO ({', '.join(clauses)})"
    with conn.cursor() as cur:
        cur.execute(sql)
    return len(new_defs)


def ensure_signal_tables_on_conn(conn, backend: str, now_ts: int | None = None) -> None:
    if str(backend).lower() == "mariadb":
        with conn.cursor() as cur:
            for stmt in _signal_mariadb_statements(now_ts=now_ts):
                cur.execute(stmt)
        ensure_mariadb_partitions(conn, now_ts=now_ts)
    else:
        conn.executescript(_SIGNAL_SCHEMA_SQLITE)


def ensure_signal_tables() -> None:
    from db import db_conn, db_type
    with db_conn() as conn:
        ensure_signal_tables_on_conn(conn, db_type())


def _mariadb_prunable_partitions(rows: list, cutoff_ts: int) -> list[str]:
    """Return strictly validated pYYYYMMDD partition names whose upper bound <= cutoff_ts."""
    drop: list[str] = []
    for row in rows:
        pname = row.get("PARTITION_NAME") if isinstance(row, dict) else row[0]
        pdesc = row.get("PARTITION_DESCRIPTION") if isinstance(row, dict) else row[1]
        if not pname or not _PARTITION_NAME_RE.fullmatch(str(pname)):
            continue
        try:
            upper = int(pdesc)
        except (TypeError, ValueError):
            continue
        if upper <= cutoff_ts:
            drop.append(str(pname))
    return sorted(drop)


def prune_signal_history(retention_days: int | None = None,
                         now_ts: int | None = None) -> dict[str, Any]:
    """Drop old signal_history partitions (MariaDB) or delete in day-slices (SQLite)."""
    from db import db_conn, db_type, execute, fetchone, load_settings

    if retention_days is None:
        cfg = normalize_signal_monitor_settings(load_settings().get("signal_monitor"))
        retention_days = int(cfg["retention_days"])
    else:
        retention_days = max(1, min(365, int(retention_days)))
    ts_now = int(time.time() if now_ts is None else now_ts)
    cutoff_ts = ts_now - retention_days * 86400
    backend = db_type()

    if backend == "mariadb":
        with db_conn() as conn:
            ensure_mariadb_partitions(conn, now_ts=ts_now)
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT PARTITION_NAME, PARTITION_DESCRIPTION "
                    "FROM INFORMATION_SCHEMA.PARTITIONS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'signal_history'"
                )
                rows = list(cur.fetchall())
            to_drop = _mariadb_prunable_partitions(rows, cutoff_ts)
            if to_drop:
                sql = f"ALTER TABLE signal_history DROP PARTITION {', '.join(to_drop)}"
                with conn.cursor() as cur:
                    cur.execute(sql)
                return {
                    "backend": "mariadb",
                    "retention_days": retention_days,
                    "cutoff_ts": cutoff_ts,
                    "dropped_partitions": to_drop,
                    "deleted_rows": 0,
                }
            # Fallback if table is not partitioned
            has_partitions = any(
                (r.get("PARTITION_NAME") if isinstance(r, dict) else r[0]) for r in rows
            )
            if has_partitions:
                return {
                    "backend": "mariadb",
                    "retention_days": retention_days,
                    "cutoff_ts": cutoff_ts,
                    "dropped_partitions": [],
                    "deleted_rows": 0,
                }
            deleted = 0
            while True:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM signal_history WHERE ts < %s LIMIT 5000", (cutoff_ts,))
                    n = cur.rowcount
                conn.commit()
                deleted += max(0, int(n or 0))
                if not n or n < 5000:
                    break
            return {
                "backend": "mariadb",
                "retention_days": retention_days,
                "cutoff_ts": cutoff_ts,
                "dropped_partitions": [],
                "deleted_rows": deleted,
            }

    # SQLite WITHOUT ROWID: no rowid column, delete in 1-day ts slices.
    deleted = 0
    while True:
        with db_conn() as conn:
            row = fetchone(conn, "SELECT MIN(ts) AS min_ts FROM signal_history WHERE ts < ?", (cutoff_ts,))
            if not row or row.get("min_ts") is None:
                break
            min_ts = int(row["min_ts"])
            slice_end = min(cutoff_ts, min_ts + 86400)
            if slice_end <= min_ts:
                slice_end = cutoff_ts
            cur = conn.execute("DELETE FROM signal_history WHERE ts < ?", (slice_end,))
            n = int(cur.rowcount or 0)
            deleted += n
            if n == 0:
                break
    return {
        "backend": "sqlite",
        "retention_days": retention_days,
        "cutoff_ts": cutoff_ts,
        "dropped_partitions": [],
        "deleted_rows": deleted,
    }


# ─── SNMP COLLECTOR (STRICTLY READ-ONLY, NO TELNET FALLBACK) ──────────────────

def _decode_key2(suffix: str, fam: str) -> str | None:
    from snmp import _decode_port_ifindex
    parts = suffix.split(".")
    if len(parts) < 2:
        return None
    try:
        port_str = _decode_port_ifindex(int(parts[0]), fam)
        onu_id = int(parts[1])
    except (ValueError, TypeError):
        return None
    return f"{port_str}:{onu_id}"


def _parse_olt_tx_map(raw_map: dict, fam: str) -> dict[str, float]:
    out: dict[str, float] = {}
    for k, v in raw_map.items():
        try:
            n = int(str(k).split(".")[0])
            if fam == "c600":
                if (n >> 24) != 0x11:
                    continue
            elif (n >> 28) != 1:
                continue
            sh, sl, po = (n >> 16) & 0xFF, (n >> 8) & 0xFF, n & 0xFF
            iv = int(v)
            if abs(iv) < 1_000_000 and iv != -80000:
                out[f"{sh}/{sl}/{po}"] = round(iv / 1000.0, 3)
        except (ValueError, TypeError):
            continue
    return out


async def _snmp_walk(host: str, community: str, base: str, timeout: float = 30.0) -> dict[str, Any]:
    from snmp import _session
    out: dict[str, Any] = {}
    pref = base + "."
    async with _session(host, community, timeout=timeout) as sess:
        async for oid, val in sess.getbulk(base):
            oid_s = str(oid).lstrip(".")
            if not oid_s.startswith(pref):
                break
            out[oid_s[len(pref):]] = val
    return out


async def _c300_get_many_onu_power(
    host: str,
    community: str,
    profile: dict,
    online_items: list[tuple[str, int, int, int, int]],
    timeout: float = 20.0,
) -> tuple[dict[str, float | None], dict[str, float | None]]:
    """Fetch (onu_rx, onu_tx) via paired get_many ONLY for online ONUs on C300/C320."""
    from snmp import _session, _zte_onu_rx_dbm

    onu_rx: dict[str, float | None] = {}
    onu_tx: dict[str, float | None] = {}
    if not online_items:
        return onu_rx, onu_tx

    rx_base = profile["onu_rx"]
    tx_base = profile["onu_tx"]
    enc = profile["encode"]

    async def _fetch_chunk(sess, chunk: list[tuple[str, int, int, int, int]]) -> None:
        oids: list[str] = []
        mapping: dict[str, tuple[str, str]] = {}
        for idx, sh, sl, po, onu_id in chunk:
            pidx = enc(sh, sl, po)
            oid_rx = f"{rx_base}.{pidx}.{onu_id}.1"
            oid_tx = f"{tx_base}.{pidx}.{onu_id}.1"
            oids.append(oid_rx)
            oids.append(oid_tx)
            mapping[oid_rx] = (idx, "rx")
            mapping[oid_tx] = (idx, "tx")
        res = await sess.get_many(oids)
        for oid, raw in (res or {}).items():
            target = mapping.get(str(oid).lstrip("."))
            if not target or raw is None:
                continue
            try:
                val = _zte_onu_rx_dbm(int(raw))
            except (TypeError, ValueError):
                val = None
            idx, kind = target
            if kind == "rx":
                onu_rx[idx] = val
            else:
                onu_tx[idx] = val

    async with _session(host, community, timeout=timeout) as sess:
        for i in range(0, len(online_items), _GET_MANY_BATCH_ONUS):
            batch = online_items[i:i + _GET_MANY_BATCH_ONUS]
            try:
                await _fetch_chunk(sess, batch)
            except Exception as exc:
                log.debug("signal_monitor get_many batch(%d) failed on %s: %r", len(batch), host, exc)
                for j in range(0, len(batch), 4):
                    sub = batch[j:j + 4]
                    try:
                        await _fetch_chunk(sess, sub)
                    except Exception:
                        for single in sub:
                            try:
                                await _fetch_chunk(sess, [single])
                            except Exception:
                                continue
    return onu_rx, onu_tx


async def collect_olt_signals_async(
    host: str,
    community: str,
    vendor: str = "zte",
    *,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Collect phase, SN, olt_tx, olt_rx, onu_rx, onu_tx via SNMP only (no Telnet)."""
    if (vendor or "zte").lower() not in _ZTE_VENDORS:
        raise ValueError(f"unsupported vendor for SNMP signal monitor: {vendor}")
    if not host or not community:
        raise ValueError("host and SNMP community are required")

    from snmp import _profile, _session, _zte_onu_rx_dbm, _zte_sn_decode, forget_platform

    t0 = time.monotonic()
    P = await _profile(host, community, timeout=min(timeout, 5.0))
    fam = P["family"]
    phase_raw: dict[str, Any] = {}
    phase_err: Exception | None = None
    try:
        phase_raw = await _snmp_walk(host, community, P["phase"], timeout=timeout)
    except TimeoutError as exc:
        phase_err = exc

    if phase_err is not None or not phase_raw:
        # Handle C320 <-> C620 hardware swaps without waiting for platform cache TTL.
        forget_platform(host)
        P = await _profile(host, community, timeout=min(timeout, 5.0))
        fam = P["family"]
        phase_raw = await _snmp_walk(host, community, P["phase"], timeout=timeout)

    sn_raw = await _snmp_walk(host, community, P["sn_port"], timeout=timeout)
    olt_tx_raw = await _snmp_walk(host, community, P["olt_tx"], timeout=timeout)
    olt_rx_raw = await _snmp_walk(host, community, P["olt_rx"], timeout=timeout)

    working_val = 4 if fam == "c600" else 3
    all_idx: set[str] = set()
    online_set: set[str] = set()
    online_coords: list[tuple[str, int, int, int, int]] = []
    for k, v in phase_raw.items():
        idx = _decode_key2(k, fam)
        if not idx:
            continue
        all_idx.add(idx)
        try:
            is_on = int(v) == working_val
        except (TypeError, ValueError):
            is_on = False
        if is_on:
            online_set.add(idx)
            port_s, onu_s = idx.split(":")
            sh, sl, po = (int(x) for x in port_s.split("/"))
            online_coords.append((idx, sh, sl, po, int(onu_s)))
    online_coords.sort(key=lambda t: (t[1], t[2], t[3], t[4]))

    sns: dict[str, str] = {}
    for k, v in sn_raw.items():
        idx = _decode_key2(k, fam)
        if not idx:
            continue
        all_idx.add(idx)
        sn = _zte_sn_decode(v).strip().upper()
        if sn:
            sns[idx] = sn

    olt_tx_map = _parse_olt_tx_map(olt_tx_raw, fam)
    olt_rx_map: dict[str, float | None] = {}
    for k, v in olt_rx_raw.items():
        idx = _decode_key2(k, fam)
        if not idx:
            continue
        try:
            iv = int(v)
        except (TypeError, ValueError):
            continue
        olt_rx_map[idx] = None if iv == -80000 else round(iv / 1000.0, 3)

    onu_rx_map: dict[str, float | None] = {}
    onu_tx_map: dict[str, float | None] = {}
    if fam == "c600":
        onu_rx_raw = await _snmp_walk(host, community, P["onu_rx"], timeout=timeout)
        onu_tx_raw = await _snmp_walk(host, community, P["onu_tx"], timeout=timeout)
        for k, v in onu_rx_raw.items():
            idx = _decode_key2(k, fam)
            if idx:
                try:
                    onu_rx_map[idx] = _zte_onu_rx_dbm(int(v))
                except (TypeError, ValueError):
                    pass
        for k, v in onu_tx_raw.items():
            idx = _decode_key2(k, fam)
            if idx:
                try:
                    onu_tx_map[idx] = _zte_onu_rx_dbm(int(v))
                except (TypeError, ValueError):
                    pass
    else:
        onu_rx_map, onu_tx_map = await _c300_get_many_onu_power(
            host, community, P, online_coords, timeout=max(15.0, min(timeout, 25.0))
        )

    missing_power = [
        c for c in online_coords
        if onu_rx_map.get(c[0]) is None and onu_tx_map.get(c[0]) is None
    ]
    if 0 < len(missing_power) <= 32:
        try:
            enc = P["encode"]
            phase_base = P["phase"]
            oids: list[str] = []
            oid_to_idx: dict[str, str] = {}
            for idx, sh, sl, po, onu_id in missing_power:
                oid = f"{phase_base}.{enc(sh, sl, po)}.{onu_id}"
                oids.append(oid)
                oid_to_idx[oid] = idx
            async with _session(host, community, timeout=min(timeout, 10.0)) as sess:
                recheck = await sess.get_many(oids)
            for oid, raw in (recheck or {}).items():
                idx = oid_to_idx.get(str(oid).lstrip("."))
                if not idx or raw is None:
                    continue
                try:
                    if int(raw) != working_val:
                        online_set.discard(idx)
                except (TypeError, ValueError):
                    continue
        except Exception as exc:
            log.debug("signal_monitor phase recheck failed on %s: %r", host, exc)

    onus: list[dict[str, Any]] = []
    for idx in sorted(all_idx):
        port_short = idx.split(":")[0]
        is_online = idx in online_set
        olt_tx = olt_tx_map.get(port_short)
        olt_rx = olt_rx_map.get(idx) if is_online else None
        onu_rx = onu_rx_map.get(idx) if is_online else None
        onu_tx = onu_tx_map.get(idx) if is_online else None
        dn_atten = round(olt_tx - onu_rx, 2) if (is_online and olt_tx is not None and onu_rx is not None) else None
        up_atten = round(onu_tx - olt_rx, 2) if (is_online and onu_tx is not None and olt_rx is not None) else None
        onus.append({
            "port": f"gpon-olt_{port_short}",
            "onu_iface": f"gpon-onu_{idx}",
            "sn": sns.get(idx, ""),
            "is_online": is_online,
            "dn_atten": dn_atten,
            "up_atten": up_atten,
            "onu_rx": onu_rx,
            "olt_rx": olt_rx,
            "olt_tx": olt_tx,
            "onu_tx": onu_tx,
        })

    return {
        "family": fam,
        "onus": onus,
        "total_onus": len(onus),
        "online_onus": len(online_set),
        "duration_ms": int((time.monotonic() - t0) * 1000),
    }


# ─── INGESTION, DEADBAND, SN TRACKING & PORT EVALUATION ──────────────────────

def _delta_ge(cur: int | None, prev: int | None, deadband_x100: int) -> bool:
    if cur is None and prev is None:
        return False
    if cur is None or prev is None:
        return True
    return abs(cur - prev) >= deadband_x100


def _crossed_threshold(cur: int | None, prev: int | None, thr_x100: int) -> bool:
    if cur is None or prev is None:
        return False
    return (cur > thr_x100) != (prev > thr_x100)


def _should_record_history(
    *,
    is_online: bool,
    dn_x100: int | None,
    up_x100: int | None,
    onu_rx_x100: int | None,
    olt_rx_x100: int | None,
    sn_id: int,
    prev_hist_ts: int,
    prev_hist_dn_x100: int | None,
    prev_hist_up_x100: int | None,
    prev_hist_sn_id: int,
    now_ts: int,
    cfg: dict[str, Any],
) -> bool:
    if not is_online:
        return False
    if dn_x100 is None and up_x100 is None:
        return False
    if not prev_hist_ts:
        return True
    if sn_id and sn_id != prev_hist_sn_id:
        return True
    deadband_x100 = int(round(float(cfg["deadband_db"]) * 100))
    if deadband_x100 <= 0:
        return True
    if _delta_ge(dn_x100, prev_hist_dn_x100, deadband_x100):
        return True
    if _delta_ge(up_x100, prev_hist_up_x100, deadband_x100):
        return True
    onu_thr_x100 = int(round(float(cfg["atten_onu_threshold"]) * 100))
    olt_thr_x100 = int(round(float(cfg["atten_olt_threshold"]) * 100))
    if _crossed_threshold(dn_x100, prev_hist_dn_x100, onu_thr_x100):
        return True
    if _crossed_threshold(up_x100, prev_hist_up_x100, olt_thr_x100):
        return True
    if now_ts - prev_hist_ts >= int(cfg["heartbeat_hours"]) * 3600:
        return True
    return False


def _resolve_sn_ids(conn, sns: set[str], backend: str) -> dict[str, int]:
    from db import executemany, fetchall_in
    clean = sorted({s for s in sns if s})
    if not clean:
        return {}
    rows = fetchall_in(conn, "SELECT id, sn FROM signal_sn WHERE sn IN ({ph})", clean)
    sn_map = {str(r["sn"]): int(r["id"]) for r in rows}
    missing = [s for s in clean if s not in sn_map]
    if missing:
        sql = "INSERT IGNORE INTO signal_sn (sn) VALUES (?)" if backend == "mariadb" else "INSERT OR IGNORE INTO signal_sn (sn) VALUES (?)"
        executemany(conn, sql, [(s,) for s in missing])
        rows2 = fetchall_in(conn, "SELECT id, sn FROM signal_sn WHERE sn IN ({ph})", missing)
        for r in rows2:
            sn_map[str(r["sn"])] = int(r["id"])
    return sn_map


def _port_summary_counts(conn) -> dict[str, int]:
    from db import fetchone
    row = fetchone(
        conn,
        "SELECT "
        "COALESCE(SUM(CASE WHEN onu_problem=1 OR olt_problem=1 THEN 1 ELSE 0 END), 0) AS problem_ports, "
        "COALESCE(SUM(CASE WHEN onu_problem=1 THEN 1 ELSE 0 END), 0) AS onu_problem_ports, "
        "COALESCE(SUM(CASE WHEN olt_problem=1 THEN 1 ELSE 0 END), 0) AS olt_problem_ports "
        "FROM signal_port_state",
    ) or {}
    return {
        "problem_ports": int(row.get("problem_ports") or 0),
        "onu_problem_ports": int(row.get("onu_problem_ports") or 0),
        "olt_problem_ports": int(row.get("olt_problem_ports") or 0),
    }


def _evaluate_direction(
    *,
    prev_problem: int,
    prev_since: int,
    online_count: int,
    bad_count: int,
    bad_pct: float,
    min_online: int,
    bad_pct_thr: int,
    hysteresis: int,
    now_ts: int,
) -> tuple[int, int, str | None]:
    """Return (new_problem, new_since, transition: 'problem'|'recovered'|None)."""
    if prev_problem:
        recover_thr = max(0.0, float(bad_pct_thr) - float(hysteresis))
        if online_count < min_online or bad_count == 0 or bad_pct < recover_thr:
            return 0, 0, "recovered"
        return 1, prev_since or now_ts, None
    if online_count >= min_online and bad_pct >= float(bad_pct_thr):
        return 1, now_ts, "problem"
    return 0, 0, None


def _evaluate_olt_ports(
    conn,
    olt_name: str,
    cfg: dict[str, Any],
    now_ts: int,
    backend: str,
) -> list[dict[str, Any]]:
    """Recompute signal_port_state for *olt_name* from signal_onu_current."""
    from db import execute, fetchall

    onu_thr_x100 = int(round(float(cfg["atten_onu_threshold"]) * 100))
    olt_thr_x100 = int(round(float(cfg["atten_olt_threshold"]) * 100))
    min_online = int(cfg["port_min_online"])
    bad_pct_thr = int(cfg["port_bad_pct"])
    hysteresis = int(cfg["port_recover_hysteresis"])

    existing_rows = fetchall(conn, "SELECT * FROM signal_port_state WHERE olt=?", (olt_name,))
    existing = {str(r["port"]): r for r in existing_rows}

    onus = fetchall(
        conn,
        "SELECT port, is_online, dn_atten_x100, up_atten_x100 FROM signal_onu_current WHERE olt=?",
        (olt_name,),
    )
    by_port: dict[str, dict[str, int]] = {}
    for row in onus:
        p = str(row["port"])
        st = by_port.setdefault(p, {"total": 0, "online": 0, "bad_onu": 0, "bad_olt": 0})
        st["total"] += 1
        if int(row["is_online"] or 0):
            st["online"] += 1
            dn = row.get("dn_atten_x100")
            up = row.get("up_atten_x100")
            if dn is not None and int(dn) > onu_thr_x100:
                st["bad_onu"] += 1
            if up is not None and int(up) > olt_thr_x100:
                st["bad_olt"] += 1

    transitions: list[dict[str, Any]] = []
    if backend == "mariadb":
        upsert_port = (
            "INSERT INTO signal_port_state "
            "(olt, port, online_count, total_count, bad_onu_count, bad_olt_count, "
            "bad_onu_pct, bad_olt_pct, onu_problem, olt_problem, "
            "onu_problem_since, olt_problem_since, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON DUPLICATE KEY UPDATE "
            "online_count=VALUES(online_count), total_count=VALUES(total_count), "
            "bad_onu_count=VALUES(bad_onu_count), bad_olt_count=VALUES(bad_olt_count), "
            "bad_onu_pct=VALUES(bad_onu_pct), bad_olt_pct=VALUES(bad_olt_pct), "
            "onu_problem=VALUES(onu_problem), olt_problem=VALUES(olt_problem), "
            "onu_problem_since=VALUES(onu_problem_since), "
            "olt_problem_since=VALUES(olt_problem_since), updated_at=VALUES(updated_at)"
        )
    else:
        upsert_port = (
            "INSERT INTO signal_port_state "
            "(olt, port, online_count, total_count, bad_onu_count, bad_olt_count, "
            "bad_onu_pct, bad_olt_pct, onu_problem, olt_problem, "
            "onu_problem_since, olt_problem_since, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?) "
            "ON CONFLICT(olt, port) DO UPDATE SET "
            "online_count=excluded.online_count, total_count=excluded.total_count, "
            "bad_onu_count=excluded.bad_onu_count, bad_olt_count=excluded.bad_olt_count, "
            "bad_onu_pct=excluded.bad_onu_pct, bad_olt_pct=excluded.bad_olt_pct, "
            "onu_problem=excluded.onu_problem, olt_problem=excluded.olt_problem, "
            "onu_problem_since=excluded.onu_problem_since, "
            "olt_problem_since=excluded.olt_problem_since, updated_at=excluded.updated_at"
        )

    all_ports = sorted(set(by_port) | set(existing))
    for port in all_ports:
        st = by_port.get(port, {"total": 0, "online": 0, "bad_onu": 0, "bad_olt": 0})
        prev = existing.get(port, {})
        online_c = st["online"]
        bad_onu_pct = round(st["bad_onu"] * 100.0 / online_c, 1) if online_c else 0.0
        bad_olt_pct = round(st["bad_olt"] * 100.0 / online_c, 1) if online_c else 0.0

        onu_prob, onu_since, onu_tr = _evaluate_direction(
            prev_problem=int(prev.get("onu_problem") or 0),
            prev_since=int(prev.get("onu_problem_since") or 0),
            online_count=online_c,
            bad_count=st["bad_onu"],
            bad_pct=bad_onu_pct,
            min_online=min_online,
            bad_pct_thr=bad_pct_thr,
            hysteresis=hysteresis,
            now_ts=now_ts,
        )
        olt_prob, olt_since, olt_tr = _evaluate_direction(
            prev_problem=int(prev.get("olt_problem") or 0),
            prev_since=int(prev.get("olt_problem_since") or 0),
            online_count=online_c,
            bad_count=st["bad_olt"],
            bad_pct=bad_olt_pct,
            min_online=min_online,
            bad_pct_thr=bad_pct_thr,
            hysteresis=hysteresis,
            now_ts=now_ts,
        )

        execute(
            conn,
            upsert_port,
            (
                olt_name, port, online_c, st["total"], st["bad_onu"], st["bad_olt"],
                bad_onu_pct, bad_olt_pct, onu_prob, olt_prob, onu_since, olt_since, now_ts,
            ),
        )

        if onu_tr:
            transitions.append({
                "olt": olt_name,
                "port": port,
                "direction": "onu",
                "event": "problem" if onu_tr == "problem" else "recovered",
                "online_count": online_c,
                "bad_count": st["bad_onu"],
                "bad_pct": bad_onu_pct,
                "threshold": float(cfg["atten_onu_threshold"]),
                "ts": now_ts,
            })
        if olt_tr:
            transitions.append({
                "olt": olt_name,
                "port": port,
                "direction": "olt",
                "event": "problem" if olt_tr == "problem" else "recovered",
                "online_count": online_c,
                "bad_count": st["bad_olt"],
                "bad_pct": bad_olt_pct,
                "threshold": float(cfg["atten_olt_threshold"]),
                "ts": now_ts,
            })
    return transitions


def _format_transition_text(tr: dict[str, Any]) -> str:
    is_onu = tr["direction"] == "onu"
    dir_label = "Затухание ONU Rx" if is_onu else "Затухание OLT Rx"
    if tr["event"] == "problem":
        return (
            f"⚠️ Проблемный порт [{dir_label}]: {tr['olt']} {tr['port']}\n"
            f"Online ONU с затуханием > {tr['threshold']:g} dB: "
            f"{tr['bad_count']}/{tr['online_count']} ({tr['bad_pct']:.1f}%)"
        )
    return (
        f"✅ Порт восстановлен [{dir_label}]: {tr['olt']} {tr['port']}\n"
        f"Online ONU с затуханием > {tr['threshold']:g} dB: "
        f"{tr['bad_count']}/{tr['online_count']} ({tr['bad_pct']:.1f}%)"
    )


def _should_notify(tr: dict[str, Any], cfg: dict[str, Any]) -> bool:
    key = f"notify_{tr['direction']}_{tr['event']}"
    return bool(cfg.get(key))


def _dispatch_events(
    *,
    transitions: list[dict[str, Any]],
    summary_counts: dict[str, int],
    olt_name: str,
    now_ts: int,
    cfg: dict[str, Any],
    notify: bool,
    emitter: Any = None,
) -> None:
    if emitter is None:
        try:
            from connection_manager import cm
            emitter = getattr(cm, "_sio", None)
        except Exception:
            emitter = None

    for tr in transitions:
        text = _format_transition_text(tr)
        if notify and _should_notify(tr, cfg):
            try:
                from incidents import _send
                _send(text)
            except Exception as exc:
                log.warning("signal_monitor notify failed: %s", exc)
        if emitter is not None:
            try:
                emitter.emit(
                    "signal_port_event",
                    {**tr, "text": text, **summary_counts},
                    to="operators",
                )
            except Exception as exc:
                log.debug("signal_port_event emit failed: %s", exc)

    if emitter is not None:
        try:
            emitter.emit(
                "signal_monitor_update",
                {
                    **summary_counts,
                    "olt": olt_name,
                    "last_poll_at": now_ts,
                },
                to="operators",
            )
        except Exception as exc:
            log.debug("signal_monitor_update emit failed: %s", exc)


def ingest_olt_snapshot(
    olt_name: str,
    host: str,
    snapshot: dict[str, Any],
    cfg: dict[str, Any] | None = None,
    *,
    now_ts: int | None = None,
    duration_ms: int | None = None,
    notify: bool = True,
    emitter: Any = None,
) -> dict[str, Any]:
    """Persist one OLT optical snapshot, history (with deadband & SN changes), and port states."""
    from db import db_conn, db_type, execute, executemany, fetchall, fetchall_in, load_settings, upsert_sql

    if cfg is None:
        cfg = normalize_signal_monitor_settings(load_settings().get("signal_monitor"))
    else:
        cfg = normalize_signal_monitor_settings(cfg)
    ts_now = int(time.time() if now_ts is None else now_ts)
    dur_ms = int(snapshot.get("duration_ms", 0) if duration_ms is None else duration_ms)
    onus = snapshot.get("onus") or []
    backend = db_type()

    hist_sql = (
        "INSERT INTO signal_history "
        "(onu_id, ts, sn_id, dn_atten_x100, up_atten_x100, onu_rx_x100, olt_rx_x100) "
        "VALUES (?,?,?,?,?,?,?) "
        "ON DUPLICATE KEY UPDATE "
        "sn_id=VALUES(sn_id), dn_atten_x100=VALUES(dn_atten_x100), "
        "up_atten_x100=VALUES(up_atten_x100), onu_rx_x100=VALUES(onu_rx_x100), "
        "olt_rx_x100=VALUES(olt_rx_x100)"
        if backend == "mariadb"
        else
        "INSERT INTO signal_history "
        "(onu_id, ts, sn_id, dn_atten_x100, up_atten_x100, onu_rx_x100, olt_rx_x100) "
        "VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(onu_id, ts) DO UPDATE SET "
        "sn_id=excluded.sn_id, dn_atten_x100=excluded.dn_atten_x100, "
        "up_atten_x100=excluded.up_atten_x100, onu_rx_x100=excluded.onu_rx_x100, "
        "olt_rx_x100=excluded.olt_rx_x100"
    )

    hist_written = 0
    sn_changes = 0
    online_count = 0

    with db_conn() as conn:
        if backend == "mariadb":
            ensure_mariadb_partitions(conn, now_ts=ts_now)

        existing_rows = fetchall(conn, "SELECT * FROM signal_onu_current WHERE olt=?", (olt_name,))
        existing = {str(r["onu_iface"]): r for r in existing_rows}

        sn_set = {str(item.get("sn") or "").strip().upper() for item in onus}
        sn_map = _resolve_sn_ids(conn, sn_set, backend)

        seen_ifaces: set[str] = set()
        hist_batch: list[tuple] = []
        new_onu_records: list[tuple[int, str, bool, int | None, int | None, int | None, int | None, int]] = []

        for item in onus:
            iface = str(item.get("onu_iface") or "").strip()
            port = str(item.get("port") or "").strip()
            if not iface or not port:
                continue
            seen_ifaces.add(iface)
            sn = str(item.get("sn") or "").strip().upper()
            sn_id = sn_map.get(sn, 0)
            is_online = bool(item.get("is_online"))
            if is_online:
                online_count += 1
            dn_x100 = _to_x100(item.get("dn_atten")) if is_online else None
            up_x100 = _to_x100(item.get("up_atten")) if is_online else None
            onu_rx_x100 = _to_x100(item.get("onu_rx")) if is_online else None
            olt_rx_x100 = _to_x100(item.get("olt_rx")) if is_online else None
            olt_tx_x100 = _to_x100(item.get("olt_tx"))
            onu_tx_x100 = _to_x100(item.get("onu_tx")) if is_online else None

            prev = existing.get(iface)
            if prev is None:
                write_hist = _should_record_history(
                    is_online=is_online,
                    dn_x100=dn_x100,
                    up_x100=up_x100,
                    onu_rx_x100=onu_rx_x100,
                    olt_rx_x100=olt_rx_x100,
                    sn_id=sn_id,
                    prev_hist_ts=0,
                    prev_hist_dn_x100=None,
                    prev_hist_up_x100=None,
                    prev_hist_sn_id=0,
                    now_ts=ts_now,
                    cfg=cfg,
                )
                last_h_ts = ts_now if write_hist else 0
                last_h_dn = dn_x100 if write_hist else None
                last_h_up = up_x100 if write_hist else None
                last_h_sn = sn_id if write_hist else 0
                onu_id = int(execute(
                    conn,
                    "INSERT INTO signal_onu_current "
                    "(olt, port, onu_iface, sn_id, sn, is_online, dn_atten_x100, up_atten_x100, "
                    "onu_rx_x100, olt_rx_x100, olt_tx_x100, onu_tx_x100, updated_at, "
                    "last_hist_ts, last_hist_dn_x100, last_hist_up_x100, last_hist_sn_id) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        olt_name, port, iface, sn_id, sn, 1 if is_online else 0,
                        dn_x100, up_x100, onu_rx_x100, olt_rx_x100, olt_tx_x100, onu_tx_x100,
                        ts_now, last_h_ts, last_h_dn, last_h_up, last_h_sn,
                    ),
                ))
                if write_hist:
                    hist_batch.append((onu_id, ts_now, sn_id, dn_x100, up_x100, onu_rx_x100, olt_rx_x100))
                if sn:
                    new_onu_records.append((onu_id, sn, True, dn_x100, up_x100, onu_rx_x100, olt_rx_x100, ts_now))
            else:
                onu_id = int(prev["id"])
                prev_sn_id = int(prev.get("sn_id") or 0)
                eff_sn = sn or str(prev.get("sn") or "")
                eff_sn_id = sn_id if sn else prev_sn_id
                sn_changed = bool(eff_sn_id and prev_sn_id and eff_sn_id != prev_sn_id)
                keep_prev = not sn_changed
                write_hist = _should_record_history(
                    is_online=is_online,
                    dn_x100=dn_x100,
                    up_x100=up_x100,
                    onu_rx_x100=onu_rx_x100,
                    olt_rx_x100=olt_rx_x100,
                    sn_id=eff_sn_id,
                    prev_hist_ts=int(prev.get("last_hist_ts") or 0),
                    prev_hist_dn_x100=prev.get("last_hist_dn_x100"),
                    prev_hist_up_x100=prev.get("last_hist_up_x100"),
                    prev_hist_sn_id=int(prev.get("last_hist_sn_id") or 0),
                    now_ts=ts_now,
                    cfg=cfg,
                )
                last_h_ts = ts_now if write_hist else int(prev.get("last_hist_ts") or 0)
                last_h_dn = dn_x100 if write_hist else prev.get("last_hist_dn_x100")
                last_h_up = up_x100 if write_hist else prev.get("last_hist_up_x100")
                last_h_sn = eff_sn_id if write_hist else int(prev.get("last_hist_sn_id") or 0)
                # Keep last known optical reading for the same SN on offline or transient DDM miss.
                execute(
                    conn,
                    "UPDATE signal_onu_current SET "
                    "port=?, sn_id=?, sn=?, is_online=?, "
                    "dn_atten_x100=?, up_atten_x100=?, onu_rx_x100=?, olt_rx_x100=?, "
                    "olt_tx_x100=?, onu_tx_x100=?, updated_at=?, "
                    "last_hist_ts=?, last_hist_dn_x100=?, last_hist_up_x100=?, last_hist_sn_id=? "
                    "WHERE id=?",
                    (
                        port, eff_sn_id, eff_sn, 1 if is_online else 0,
                        dn_x100 if (is_online and dn_x100 is not None) else (prev.get("dn_atten_x100") if keep_prev else None),
                        up_x100 if (is_online and up_x100 is not None) else (prev.get("up_atten_x100") if keep_prev else None),
                        onu_rx_x100 if (is_online and onu_rx_x100 is not None) else (prev.get("onu_rx_x100") if keep_prev else None),
                        olt_rx_x100 if (is_online and olt_rx_x100 is not None) else (prev.get("olt_rx_x100") if keep_prev else None),
                        olt_tx_x100 if olt_tx_x100 is not None else prev.get("olt_tx_x100"),
                        onu_tx_x100 if (is_online and onu_tx_x100 is not None) else (prev.get("onu_tx_x100") if keep_prev else None),
                        ts_now, last_h_ts, last_h_dn, last_h_up, last_h_sn, onu_id,
                    ),
                )
                if write_hist:
                    hist_batch.append((onu_id, ts_now, eff_sn_id, dn_x100, up_x100, onu_rx_x100, olt_rx_x100))
                if sn:
                    new_onu_records.append((onu_id, sn, False, dn_x100, up_x100, onu_rx_x100, olt_rx_x100, ts_now))

        # Mark ONUs missing from snapshot as offline (preserve onu_id and history).
        missing_ids = [int(r["id"]) for iface, r in existing.items()
                       if iface not in seen_ifaces and int(r.get("is_online") or 0) != 0]
        if missing_ids:
            for i in range(0, len(missing_ids), 500):
                chunk = missing_ids[i:i + 500]
                ph = ",".join("?" * len(chunk))
                execute(conn, f"UPDATE signal_onu_current SET is_online=0, updated_at=? WHERE id IN ({ph})",
                        [ts_now] + chunk)

        if hist_batch:
            executemany(conn, hist_sql, hist_batch)
            hist_written = len(hist_batch)

        # Update SN history table (tracks modem replacements cleanly).
        if new_onu_records:
            existing_ids = [r[0] for r in new_onu_records if not r[2]]
            latest_sn: dict[int, dict[str, Any]] = {}
            if existing_ids:
                sn_rows = fetchall_in(
                    conn,
                    "SELECT h.id, h.onu_id, h.sn, h.last_seen_at "
                    "FROM signal_sn_history h "
                    "INNER JOIN ("
                    "  SELECT onu_id, MAX(id) AS max_id FROM signal_sn_history "
                    "  WHERE onu_id IN ({ph}) GROUP BY onu_id"
                    ") m ON h.id = m.max_id",
                    existing_ids,
                )
                latest_sn = {int(r["onu_id"]): r for r in sn_rows}

            insert_sn_rows: list[tuple[int, str, int, int]] = []
            touch_sn_ids: list[tuple[int, int]] = []
            for onu_id, sn, is_new, _dn, _up, _urx, _orx, t in new_onu_records:
                prev_s = latest_sn.get(onu_id)
                if is_new or prev_s is None:
                    insert_sn_rows.append((onu_id, sn, t, t))
                elif str(prev_s["sn"]).upper() != sn:
                    insert_sn_rows.append((onu_id, sn, t, t))
                    sn_changes += 1
                else:
                    touch_sn_ids.append((t, int(prev_s["id"])))
            if insert_sn_rows:
                executemany(
                    conn,
                    "INSERT INTO signal_sn_history (onu_id, sn, first_seen_at, last_seen_at) VALUES (?,?,?,?)",
                    insert_sn_rows,
                )
            if touch_sn_ids:
                executemany(
                    conn,
                    "UPDATE signal_sn_history SET last_seen_at=? WHERE id=?",
                    touch_sn_ids,
                )

        transitions = _evaluate_olt_ports(conn, olt_name, cfg, ts_now, backend)

        execute(
            conn,
            upsert_sql(
                "signal_olt_state",
                ["olt", "host", "last_poll_at", "last_ok_at", "last_duration_ms",
                 "total_onus", "online_onus", "last_error"],
                "olt",
            ),
            (olt_name, host, ts_now, ts_now, dur_ms, len(onus), online_count, ""),
        )
        summary_counts = _port_summary_counts(conn)

    _dispatch_events(
        transitions=transitions,
        summary_counts=summary_counts,
        olt_name=olt_name,
        now_ts=ts_now,
        cfg=cfg,
        notify=notify,
        emitter=emitter,
    )

    return {
        "olt": olt_name,
        "total_onus": len(onus),
        "online_onus": online_count,
        "history_written": hist_written,
        "sn_changes": sn_changes,
        "transitions": transitions,
        "summary_counts": summary_counts,
    }


def _record_olt_poll_error(olt_name: str, host: str, error: str, cfg: dict[str, Any],
                           now_ts: int | None = None) -> None:
    from db import db_conn, execute, fetchone, upsert_sql
    ts_now = int(time.time() if now_ts is None else now_ts)
    interval_sec = int(cfg["interval_min"]) * 60
    backoff_sec = min(interval_sec, _POLL_RETRY_BACKOFF_SEC)
    # Schedule next retry after backoff_sec while keeping last_ok_at untouched.
    next_due_anchor = max(1, ts_now - interval_sec + backoff_sec)
    with db_conn() as conn:
        prev = fetchone(conn, "SELECT last_ok_at, total_onus, online_onus FROM signal_olt_state WHERE olt=?",
                        (olt_name,)) or {}
        execute(
            conn,
            upsert_sql(
                "signal_olt_state",
                ["olt", "host", "last_poll_at", "last_ok_at", "last_duration_ms",
                 "total_onus", "online_onus", "last_error"],
                "olt",
            ),
            (
                olt_name, host, next_due_anchor,
                int(prev.get("last_ok_at") or 0),
                0,
                int(prev.get("total_onus") or 0),
                int(prev.get("online_onus") or 0),
                str(error or "")[:500],
            ),
        )


def recompute_port_states(
    cfg: dict[str, Any] | None = None,
    *,
    notify: bool = False,
    emitter: Any = None,
) -> dict[str, Any]:
    """Re-evaluate signal_port_state across all OLTs after threshold changes."""
    from db import db_conn, db_type, fetchall, load_settings

    if cfg is None:
        cfg = normalize_signal_monitor_settings(load_settings().get("signal_monitor"))
    else:
        cfg = normalize_signal_monitor_settings(cfg)
    ts_now = int(time.time())
    backend = db_type()
    all_transitions: list[dict[str, Any]] = []
    with db_conn() as conn:
        olts = [str(r["olt"]) for r in fetchall(conn, "SELECT DISTINCT olt FROM signal_onu_current")]
        port_olts = [str(r["olt"]) for r in fetchall(conn, "SELECT DISTINCT olt FROM signal_port_state")]
        for olt_name in sorted(set(olts) | set(port_olts)):
            all_transitions.extend(_evaluate_olt_ports(conn, olt_name, cfg, ts_now, backend))
        summary_counts = _port_summary_counts(conn)

    _dispatch_events(
        transitions=all_transitions,
        summary_counts=summary_counts,
        olt_name="",
        now_ts=ts_now,
        cfg=cfg,
        notify=notify,
        emitter=emitter,
    )
    return {"transitions": all_transitions, **summary_counts}


# ─── BACKGROUND WORKER ────────────────────────────────────────────────────────

def _eligible_olts(settings: dict[str, Any]) -> list[dict[str, str]]:
    global_creds = settings.get("olt_credentials") or {}
    if not isinstance(global_creds, dict):
        global_creds = {}
    out: list[dict[str, str]] = []
    seen_hosts: set[str] = set()
    for item in settings.get("olts") or []:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        host = str(item.get("host") or "").strip()
        vendor = str(item.get("vendor") or "zte").lower()
        comm = str(item.get("community") or global_creds.get("community") or "").strip()
        if not name or not host or host in seen_hosts:
            continue
        if vendor not in _ZTE_VENDORS or not comm:
            continue
        seen_hosts.add(host)
        out.append({"name": name, "host": host, "vendor": vendor, "community": comm})
    return out


class SignalMonitorWorker:
    def __init__(self, collector: Callable[..., dict[str, Any]] | None = None):
        self._collector = collector
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._poll_in_progress = False
        self._current_olts: list[str] = []
        self._done = 0
        self._total = 0
        self._last_prune_ts = 0
        self._pending_manual: set[str] = set()
        self._pending_full = False
        self._enabled = False

    def _run_collector(self, target: dict[str, str]) -> dict[str, Any]:
        if self._collector is not None:
            return self._collector(target)
        return asyncio.run(
            collect_olt_signals_async(
                target["host"], target["community"], target["vendor"], timeout=30.0
            )
        )

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake_event.clear()
            self._thread = threading.Thread(
                target=self._loop, name="signal-monitor", daemon=True
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        self._wake_event.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        with self._lock:
            if self._thread is t and (t is None or not t.is_alive()):
                self._thread = None

    def configure_from_settings(self, settings: dict[str, Any] | None = None) -> dict[str, Any]:
        if settings is None:
            from db import load_settings
            settings = load_settings()
        cfg = normalize_signal_monitor_settings(settings.get("signal_monitor"))
        with self._lock:
            self._enabled = bool(cfg["enabled"])
        if cfg["enabled"]:
            self.start()
            self._wake_event.set()
        else:
            self._wake_event.set()
        return {"enabled": cfg["enabled"], "interval_min": cfg["interval_min"]}

    def trigger_poll(self, olt_name: str | None = None) -> dict[str, Any]:
        with self._lock:
            if olt_name is None and self._poll_in_progress:
                return {"started": False, "reason": "already_running"}
            if olt_name:
                self._pending_manual.add(olt_name)
            else:
                self._pending_full = True
        self.start()
        self._wake_event.set()
        return {"started": True, "olt": olt_name}

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": bool(self._thread is not None and self._thread.is_alive()),
                "enabled": self._enabled,
                "poll_in_progress": self._poll_in_progress,
                "current_olts": list(self._current_olts),
                "done": self._done,
                "total": self._total,
            }

    def run_once(self, *, force: bool = False, only_olts: set[str] | None = None,
                 now_ts: int | None = None) -> dict[str, Any]:
        from connection_manager import host_is_down
        from db import db_conn, fetchall, load_settings

        settings = load_settings()
        cfg = normalize_signal_monitor_settings(settings.get("signal_monitor"))
        with self._lock:
            self._enabled = bool(cfg["enabled"])
        if not force and not only_olts and not cfg["enabled"]:
            return {"polled": 0, "skipped": 0, "errors": 0}

        ts_now = int(time.time() if now_ts is None else now_ts)
        interval_sec = int(cfg["interval_min"]) * 60

        targets = _eligible_olts(settings)
        if only_olts:
            want = set(only_olts)
            targets = [t for t in targets if t["name"] in want]
        with db_conn() as conn:
            state_rows = fetchall(conn, "SELECT olt, last_poll_at FROM signal_olt_state")
        last_poll_map = {str(r["olt"]): int(r["last_poll_at"] or 0) for r in state_rows}

        due: list[dict[str, str]] = []
        skipped = 0
        for t in targets:
            if not force and not only_olts:
                last_at = last_poll_map.get(t["name"], 0)
                if last_at and (ts_now - last_at) < interval_sec:
                    skipped += 1
                    continue
            if host_is_down(t["host"]):
                skipped += 1
                continue
            due.append(t)

        if not due:
            return {"polled": 0, "skipped": skipped, "errors": 0}

        with self._lock:
            self._poll_in_progress = True
            self._current_olts = []
            self._done = 0
            self._total = len(due)

        polled = 0
        errors = 0

        def _work(target: dict[str, str]) -> tuple[str, bool, str]:
            with self._lock:
                self._current_olts.append(target["name"])
            try:
                snap = self._run_collector(target)
                ingest_olt_snapshot(
                    target["name"], target["host"], snap, cfg,
                    now_ts=int(time.time() if now_ts is None else now_ts),
                )
                return target["name"], True, ""
            except Exception as exc:
                log.warning("signal_monitor poll %s (%s) failed: %s",
                            target["name"], target["host"], exc)
                _record_olt_poll_error(target["name"], target["host"], str(exc), cfg,
                                       now_ts=int(time.time() if now_ts is None else now_ts))
                return target["name"], False, str(exc)
            finally:
                with self._lock:
                    if target["name"] in self._current_olts:
                        self._current_olts.remove(target["name"])
                    self._done += 1

        try:
            with ThreadPoolExecutor(max_workers=min(_MAX_WORKERS, len(due))) as ex:
                futures = [ex.submit(_work, t) for t in due]
                for fut in as_completed(futures):
                    if self._stop_event.is_set():
                        break
                    _name, ok, _err = fut.result()
                    if ok:
                        polled += 1
                    else:
                        errors += 1
        finally:
            with self._lock:
                self._poll_in_progress = False
                self._current_olts = []

        if ts_now - self._last_prune_ts >= _PRUNE_INTERVAL_SEC:
            self._last_prune_ts = ts_now
            try:
                prune_signal_history(int(cfg["retention_days"]), now_ts=ts_now)
            except Exception as exc:
                log.warning("signal_monitor prune failed: %s", exc)

        return {"polled": polled, "skipped": skipped, "errors": errors}

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            force = False
            only_olts: set[str] | None = None
            with self._lock:
                if self._pending_full:
                    self._pending_full = False
                    self._pending_manual.clear()
                    force = True
                elif self._pending_manual:
                    only_olts = set(self._pending_manual)
                    self._pending_manual.clear()
            try:
                self.run_once(force=force, only_olts=only_olts)
            except Exception as exc:
                log.warning("signal_monitor loop error: %s", exc)
            self._wake_event.wait(timeout=_TICK_INTERVAL_SEC)
            self._wake_event.clear()


signal_monitor = SignalMonitorWorker()
