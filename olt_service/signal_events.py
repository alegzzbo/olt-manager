"""Persist one episode per OLT, port and optical direction in the snapshot transaction."""
from __future__ import annotations

import time


def ensure_event_schema(conn, backend):
    from db import execute, fetchall
    maria = backend == "mariadb"
    identity = "BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY" if maria else "INTEGER PRIMARY KEY AUTOINCREMENT"
    engine = " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4" if maria else ""
    # Closed rows have a NULL open_slot, so the unique key allows any number of them.
    execute(conn, f"""CREATE TABLE IF NOT EXISTS signal_port_events (
        id {identity},
        olt VARCHAR(128) NOT NULL, port VARCHAR(64) NOT NULL, direction VARCHAR(3) NOT NULL,
        started_at BIGINT NOT NULL, recovered_at BIGINT, updated_at BIGINT NOT NULL,
        status VARCHAR(16) NOT NULL, open_slot INTEGER DEFAULT 1,
        start_online INTEGER NOT NULL, start_bad INTEGER NOT NULL, start_pct DOUBLE NOT NULL,
        peak_pct DOUBLE NOT NULL, last_online INTEGER NOT NULL, last_bad INTEGER NOT NULL,
        last_pct DOUBLE NOT NULL, last_measured INTEGER,
        threshold_db DOUBLE, threshold_pct INTEGER, imported INTEGER NOT NULL DEFAULT 0,
        UNIQUE (olt, open_slot, port, direction)
    ){engine}""")
    for field in ("started_at", "recovered_at"):
        execute(conn, f"CREATE INDEX IF NOT EXISTS idx_sigevent_{field} ON signal_port_events({field})")

    if maria:
        existing = {r["Field"] for r in fetchall(conn, "SHOW COLUMNS FROM signal_port_state")}
    else:
        existing = {r["name"] for r in fetchall(conn, "PRAGMA table_info(signal_port_state)")}
    for d in ("onu", "olt"):
        for field in (f"{d}_measured", f"{d}_insufficient"):
            if field not in existing:
                execute(conn, f"ALTER TABLE signal_port_state ADD COLUMN {field} INTEGER")
    # Old snapshots only retained the start timestamp and latest counts.
    for d in ("onu", "olt"):
        execute(conn, f"""INSERT INTO signal_port_events
            (olt,port,direction,started_at,updated_at,status,start_online,start_bad,start_pct,
             peak_pct,last_online,last_bad,last_pct,imported)
            SELECT p.olt,p.port,'{d}',COALESCE(NULLIF(p.{d}_problem_since,0),p.updated_at),
                   p.updated_at,'active',p.online_count,p.bad_{d}_count,p.bad_{d}_pct,
                   p.bad_{d}_pct,p.online_count,p.bad_{d}_count,p.bad_{d}_pct,1
            FROM signal_port_state p
            WHERE p.{d}_problem=1 AND NOT EXISTS (
                SELECT 1 FROM signal_port_events e WHERE e.olt=p.olt AND e.port=p.port
                AND e.direction='{d}' AND e.open_slot=1)""")


def prune_events(days, now_ts=None):
    from db import db_conn, execute
    cutoff = int(time.time() if now_ts is None else now_ts) - int(days) * 86400
    with db_conn() as conn:
        execute(conn, "DELETE FROM signal_port_events WHERE recovered_at < ? AND open_slot IS NULL", (cutoff,))


def direction_status(cfg, event, online, measured, bad):
    """Classify by bounds on the share of all Online ONUs, independently per direction."""
    if online < cfg["port_min_online"]:
        return "insufficient"
    threshold = cfg["port_bad_pct"]
    lower = round(100 * bad / online, 1)
    upper = round(100 * (bad + online - measured) / online, 1)
    if event is None:
        if lower >= threshold:
            return "active"
        return "insufficient" if upper >= threshold else "ok"

    if cfg["recover_online_guard"] and online * 100 < event["start_online"] * cfg["recover_online_pct"]:
        return "insufficient"
    recovery = max(0, threshold - cfg["port_recover_hysteresis"])
    if upper == 0 or upper < recovery:
        return "ok"
    if lower == 0 or lower < recovery:
        return "insufficient"
    return "active"


def record_direction(conn, cfg, event, olt, port, direction, online, measured, bad, now, transitions):
    """Only opening or closing the episode produces a notification."""
    from db import execute
    status = direction_status(cfg, event, online, measured, bad)
    pct = round(100 * bad / online, 1) if online else 0.0
    threshold = cfg[f"atten_{direction}_threshold"]
    since = event["started_at"] if event else now
    change = None
    if event:
        event_id = event["id"]
        closed = status == "ok"
        execute(conn, """UPDATE signal_port_events SET status=?, updated_at=?, last_online=?,
            last_measured=?, last_bad=?, last_pct=?, peak_pct=?, recovered_at=?, open_slot=?
            WHERE id=? AND open_slot=1""",
            ("recovered" if closed else status, now, online, measured, bad, pct,
             max(pct, event["peak_pct"]), now if closed else None, None if closed else 1, event_id))
        if closed:
            change = "recovered"
    elif status == "active":
        event_id = execute(conn, """INSERT INTO signal_port_events
            (olt,port,direction,started_at,updated_at,status,start_online,start_bad,start_pct,
             peak_pct,last_online,last_measured,last_bad,last_pct,threshold_db,threshold_pct)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (olt, port, direction, now, now, status, online, bad, pct, pct, online, measured,
             bad, pct, threshold, cfg["port_bad_pct"]))
        change = "problem"
    if change:
        transitions.append(dict(olt=olt, port=port, direction=direction, event=change,
                                event_id=event_id, online_count=online, measured_count=measured,
                                bad_count=bad, bad_pct=pct, threshold=threshold, ts=now))
    unresolved = status == "active" or (event is not None and status == "insufficient")
    return int(unresolved), since if unresolved else 0, pct, int(status == "insufficient")
