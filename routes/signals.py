"""DB-backed GPON optical attenuation monitoring routes (/api/signals/*)."""
from __future__ import annotations

import math
import re
import time
from flask import Blueprint, jsonify, request

from auth import admin_required, csrf_protected, login_required
from db import db_type, db_conn, fetchall, fetchall_in, fetchone, load_settings
from olt_service.ownership import olt_rpc_route_enabled
from olt_service.signal_monitor import (
    from_x100,
    next_poll_at,
    _eligible_olts,
    normalize_signal_monitor_settings,
    prune_signal_history,
    prune_events,
    signal_monitor,
)

signals_bp = Blueprint("signals", __name__)

_ONU_SORTS = {
    "sn_asc": "CASE WHEN c.sn = '' THEN 1 ELSE 0 END ASC, c.sn ASC, c.olt ASC, c.onu_iface ASC",
    "sn_desc": "CASE WHEN c.sn = '' THEN 1 ELSE 0 END ASC, c.sn DESC, c.olt ASC, c.onu_iface ASC",
    "dn_desc": (
        "CASE WHEN c.dn_atten_x100 IS NULL THEN 1 ELSE 0 END ASC, "
        "c.dn_atten_x100 DESC, c.olt ASC, c.onu_iface ASC"
    ),
    "dn_asc": (
        "CASE WHEN c.dn_atten_x100 IS NULL THEN 1 ELSE 0 END ASC, "
        "c.dn_atten_x100 ASC, c.olt ASC, c.onu_iface ASC"
    ),
    "up_desc": (
        "CASE WHEN c.up_atten_x100 IS NULL THEN 1 ELSE 0 END ASC, "
        "c.up_atten_x100 DESC, c.olt ASC, c.onu_iface ASC"
    ),
    "up_asc": (
        "CASE WHEN c.up_atten_x100 IS NULL THEN 1 ELSE 0 END ASC, "
        "c.up_atten_x100 ASC, c.olt ASC, c.onu_iface ASC"
    ),
    "rx_asc": (
        "CASE WHEN c.onu_rx_x100 IS NULL THEN 1 ELSE 0 END ASC, "
        "c.onu_rx_x100 ASC, c.olt ASC, c.onu_iface ASC"
    ),
    "rx_desc": (
        "CASE WHEN c.onu_rx_x100 IS NULL THEN 1 ELSE 0 END ASC, "
        "c.onu_rx_x100 DESC, c.olt ASC, c.onu_iface ASC"
    ),
    "updated_desc": "c.updated_at DESC, c.olt ASC, c.onu_iface ASC",
    "updated_asc": "c.updated_at ASC, c.olt ASC, c.onu_iface ASC",
}


def _onu_order_sql(key: str, backend: str) -> str:
    """Order canonical gpon-onu_shelf/slot/port:id numerically before LIMIT."""
    if key not in {"onu_asc", "onu_desc", "olt_asc", "olt_desc"}:
        return _ONU_SORTS.get(key, _ONU_SORTS["dn_desc"])

    address = f"SUBSTR(c.onu_iface, {len('gpon-onu_') + 1})"
    if backend == "mariadb":
        parts = [
            f"SUBSTRING_INDEX({address}, '/', 1)",
            f"SUBSTRING_INDEX(SUBSTRING_INDEX({address}, '/', 2), '/', -1)",
            f"SUBSTRING_INDEX(SUBSTRING_INDEX({address}, '/', -1), ':', 1)",
            "SUBSTRING_INDEX(c.onu_iface, ':', -1)",
        ]
        numbers = [f"CAST({part} AS UNSIGNED)" for part in parts]
    else:
        # SQLite's INTEGER cast reads the leading number up to the next separator.
        slot = "SUBSTR(c.onu_iface, INSTR(c.onu_iface, '/') + 1)"
        port = f"SUBSTR({slot}, INSTR({slot}, '/') + 1)"
        onu = "SUBSTR(c.onu_iface, INSTR(c.onu_iface, ':') + 1)"
        numbers = [f"CAST({part} AS INTEGER)" for part in (address, slot, port, onu)]
    direction = "DESC" if key.endswith("_desc") else "ASC"
    numeric = ", ".join(f"{n} {direction}" for n in numbers)
    if key.startswith("olt_"):
        return f"c.olt {direction}, {numeric}, c.id ASC"
    return f"{numeric}, c.olt ASC, c.id ASC"


def _parse_opt_float(raw: str | None) -> float | None:
    if raw is None:
        return None
    s = str(raw).strip().replace(",", ".")
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    if not math.isfinite(v):
        return None
    return v


def _parse_int(raw: str | None, default: int, lo: int, hi: int) -> int:
    try:
        val = int(str(raw).strip())
    except (TypeError, ValueError, AttributeError):
        return default
    return max(lo, min(hi, val))


def _norm_port_filter(raw: str) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    s = s.replace("gpon_olt-", "gpon-olt_").replace("gpon_onu-", "gpon-onu_")
    return s


@signals_bp.get("/api/signals/status")
@login_required
def signals_status():
    if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
        from olt_rpc.adapter import OltReadOnlyRpcAdapter, OltRpcUnavailable
        try:
            return jsonify(OltReadOnlyRpcAdapter(timeout=10.0).signals_status())
        except OltRpcUnavailable:
            return jsonify({"error": "Нет связи со службой мониторинга сигналов"}), 503
    return jsonify(signal_monitor.status())


@signals_bp.get("/api/signals/events")
@login_required
def signals_events():
    args = request.args
    page = _parse_int(args.get("page"), 1, 1, 10000000)
    per_page = _parse_int(args.get("per_page"), 50, 1, 200)
    now = int(time.time())
    where, params = [], []
    for key, choices in (("direction", ("onu", "olt")), ("status", ("active", "insufficient", "recovered"))):
        value = args.get(key)
        if value:
            if value not in choices:
                return jsonify({"error": f"Недопустимый фильтр {key}"}), 400
            where.append(f"{key}=?")
            params.append(value)
    if args.get("olt"):
        where.append("olt=?")
        params.append(args["olt"].strip())
    if args.get("port"):
        port = _norm_port_filter(args["port"])
        if re.fullmatch(r"\d+/\d+/\d+", port):
            port = "gpon-olt_" + port
        where.append("port=?")
        params.append(port)
    # Include any episode overlapping the requested time range, even if it opened earlier.
    for key, clause in (("event_id", "id=?"), ("from_ts", "(recovered_at IS NULL OR recovered_at>=?)"),
                        ("to_ts", "started_at<=?")):
        if args.get(key):
            try:
                value = int(args[key])
                if not 0 <= value < 2**63:
                    raise ValueError
            except ValueError:
                return jsonify({"error": f"Недопустимое значение {key}"}), 400
            where.append(clause)
            params.append(value)
    if args.get("from_ts") and args.get("to_ts") and int(args["from_ts"]) > int(args["to_ts"]):
        return jsonify({"error": "Дата начала позже даты окончания"}), 400
    order = {"start": "started_at", "end": "recovered_at", "duration": "duration_sec",
             "peak": "peak_pct"}.get(args.get("sort", "start"))
    if not order:
        return jsonify({"error": "Недопустимая сортировка"}), 400
    direction = "ASC" if args.get("order") == "asc" else "DESC"
    ws = " WHERE " + " AND ".join(where) if where else ""
    with db_conn() as db:
        count = fetchone(db, "SELECT COUNT(*) AS n FROM signal_port_events" + ws, params)["n"]
        items = fetchall(db, f"""SELECT id, olt, port, direction, status, started_at, recovered_at,
            updated_at, COALESCE(recovered_at, ?) - started_at AS duration_sec,
            start_online, start_bad, start_pct, peak_pct, last_online, last_bad, last_pct,
            last_measured, threshold_db, threshold_pct, imported
            FROM signal_port_events {ws} ORDER BY {order} {direction}, id {direction} LIMIT ? OFFSET ?""",
            [now, *params, per_page, (page - 1) * per_page])
    return jsonify(items=items, total=count, page=page, per_page=per_page)


@signals_bp.get("/api/signals/summary")
@login_required
def signals_summary():
    """Return DB-only monitoring summary, counts, per-OLT status and normalized settings."""
    settings = load_settings()
    cfg = normalize_signal_monitor_settings(settings.get("signal_monitor"))
    now_ts = int(time.time())

    with db_conn() as db:
        p_row = fetchone(
            db,
            "SELECT "
            "COUNT(*) AS total_ports, "
            "SUM(total_count) AS total_onus, SUM(online_count) AS online_onus, "
            "SUM(bad_onu_count) AS bad_onu_onus, SUM(bad_olt_count) AS bad_olt_onus, "
            "COALESCE(SUM(CASE WHEN onu_problem=1 OR olt_problem=1 THEN 1 ELSE 0 END), 0) AS problem_ports, "
            "COALESCE(SUM(CASE WHEN onu_problem=1 THEN 1 ELSE 0 END), 0) AS onu_problem_ports, "
            "COALESCE(SUM(CASE WHEN olt_problem=1 THEN 1 ELSE 0 END), 0) AS olt_problem_ports "
            "FROM signal_port_state",
        ) or {}
        olt_rows = fetchall(
            db,
            "SELECT olt, host, last_poll_at, last_ok_at, last_duration_ms, "
            "total_onus, online_onus, last_error "
            "FROM signal_olt_state ORDER BY olt ASC",
        )

    last_poll_at = max((int(r["last_poll_at"]) for r in olt_rows), default=0)
    interval_sec = int(cfg["interval_min"]) * 60
    targets = {t["name"] for t in _eligible_olts(settings)} if cfg["enabled"] else set()
    due = dict.fromkeys(targets, now_ts)
    for row in olt_rows:
        row["next_poll_at"] = 0
        if row["olt"] in targets:
            due[row["olt"]] = row["next_poll_at"] = max(now_ts, next_poll_at(row, interval_sec))

    return jsonify({
        "config": cfg,
        "counts": {
            "total_ports": int(p_row.get("total_ports") or 0),
            "problem_ports": int(p_row.get("problem_ports") or 0),
            "onu_problem_ports": int(p_row.get("onu_problem_ports") or 0),
            "olt_problem_ports": int(p_row.get("olt_problem_ports") or 0),
            "total_onus": int(p_row.get("total_onus") or 0),
            "online_onus": int(p_row.get("online_onus") or 0),
            "bad_onu_onus": int(p_row.get("bad_onu_onus") or 0),
            "bad_olt_onus": int(p_row.get("bad_olt_onus") or 0),
        },
        "last_poll_at": last_poll_at,
        "next_poll_at": min(due.values(), default=0),
        "olts": olt_rows,
    })


@signals_bp.get("/api/signals/ports")
@login_required
def signals_ports():
    olt = (request.args.get("olt") or "").strip()
    only_problem = (request.args.get("only_problem") or "1").strip() not in ("0", "false", "no")
    direction = (request.args.get("dir") or "all").strip().lower()
    q = (request.args.get("q") or "").strip()

    where: list[str] = []
    params: list = []
    if olt:
        where.append("olt = ?")
        params.append(olt)
    if only_problem:
        if direction == "onu":
            where.append("onu_problem = 1")
        elif direction == "olt":
            where.append("olt_problem = 1")
        else:
            where.append("(onu_problem = 1 OR olt_problem = 1)")
    elif direction == "onu":
        where.append("(bad_onu_count > 0 OR onu_problem=1 OR onu_insufficient=1)")
    elif direction == "olt":
        where.append("(bad_olt_count > 0 OR olt_problem=1 OR olt_insufficient=1)")
    if q:
        like = f"%{q}%"
        where.append("(olt LIKE ? OR port LIKE ?)")
        params.extend([like, like])

    ws = ("WHERE " + " AND ".join(where)) if where else ""
    sql = (
        f"SELECT olt, port, online_count, total_count, bad_onu_count, bad_olt_count, "
        f"bad_onu_pct, bad_olt_pct, onu_problem, olt_problem, "
        f"onu_measured, olt_measured, onu_insufficient, olt_insufficient, "
        f"onu_problem_since, olt_problem_since, updated_at "
        f"FROM signal_port_state {ws} "
        f"ORDER BY (CASE WHEN onu_problem=1 OR olt_problem=1 THEN 0 ELSE 1 END) ASC, "
        f"(CASE WHEN bad_onu_pct >= bad_olt_pct THEN bad_onu_pct ELSE bad_olt_pct END) DESC, "
        f"olt ASC, port ASC"
    )
    with db_conn() as db:
        rows = fetchall(db, sql, params)
    return jsonify({"ports": rows, "total": len(rows)})


def _measurement_times(row):
    return {k: int(row.get(k) or 0) for k in ("dn_at", "up_at", "onu_rx_at", "olt_rx_at")}


@signals_bp.get("/api/signals/onus")
@login_required
def signals_onus():
    cfg = normalize_signal_monitor_settings(load_settings().get("signal_monitor"))
    onu_thr_x100 = int(round(float(cfg["atten_onu_threshold"]) * 100))
    olt_thr_x100 = int(round(float(cfg["atten_olt_threshold"]) * 100))

    olt = (request.args.get("olt") or "").strip()
    port = _norm_port_filter(request.args.get("port") or "")
    q = (request.args.get("q") or "").strip()
    online_only = (request.args.get("online_only") or "1").strip() not in ("0", "false", "no")
    problem_ports_only = (request.args.get("problem_ports_only") or "0").strip() in ("1", "true", "yes")
    bad_dir = (request.args.get("bad_dir") or "all").strip().lower()
    dn_min = _parse_opt_float(request.args.get("dn_min"))
    dn_max = _parse_opt_float(request.args.get("dn_max"))
    up_min = _parse_opt_float(request.args.get("up_min"))
    up_max = _parse_opt_float(request.args.get("up_max"))
    sort_key = (request.args.get("sort") or "dn_desc").strip()
    order_sql = _onu_order_sql(sort_key, db_type())
    page = _parse_int(request.args.get("page"), 1, 1, 100000)
    per_page = _parse_int(request.args.get("per_page"), 50, 1, 200)

    where: list[str] = []
    params: list = []
    if olt:
        where.append("c.olt = ?")
        params.append(olt)
    if port:
        if re.fullmatch(r"(?:gpon-olt_)?\d+/\d+/\d+", port):
            where.append("c.port = ?")
            params.append("gpon-olt_" + port.removeprefix("gpon-olt_"))
        else:
            where.append("c.port LIKE ?")
            params.append(f"%{port}%")
    if online_only:
        where.append("c.is_online = 1")
    if problem_ports_only:
        where.append("(p.onu_problem = 1 OR p.olt_problem = 1)")
    if bad_dir == "onu":
        where.append("c.dn_atten_x100 > ?")
        params.append(onu_thr_x100)
    elif bad_dir == "olt":
        where.append("c.up_atten_x100 > ?")
        params.append(olt_thr_x100)
    elif bad_dir == "any":
        where.append("(c.dn_atten_x100 > ? OR c.up_atten_x100 > ?)")
        params.extend([onu_thr_x100, olt_thr_x100])
    if dn_min is not None:
        where.append("c.dn_atten_x100 >= ?")
        params.append(int(round(dn_min * 100)))
    if dn_max is not None:
        where.append("c.dn_atten_x100 <= ?")
        params.append(int(round(dn_max * 100)))
    if up_min is not None:
        where.append("c.up_atten_x100 >= ?")
        params.append(int(round(up_min * 100)))
    if up_max is not None:
        where.append("c.up_atten_x100 <= ?")
        params.append(int(round(up_max * 100)))
    joins = (
        "FROM signal_onu_current c "
        "LEFT JOIN signal_port_state p ON p.olt = c.olt AND p.port = c.port "
    )

    with db_conn() as db:
        if q:
            like = f"%{q}%"
            # Compare serials explicitly across databases with different default collations.
            if db_type() == "mariadb":
                serial = "CONVERT(c.sn USING utf8mb4) COLLATE utf8mb4_general_ci"
                book_sn = "CONVERT(sn USING utf8mb4) COLLATE utf8mb4_general_ci"
            else:
                serial, book_sn = "UPPER(c.sn)", "UPPER(sn)"
            where.append(
                f"(c.onu_iface LIKE ? OR c.sn LIKE ? OR {serial} IN "
                f"(SELECT {book_sn} FROM address_book WHERE sn <> '' AND (login LIKE ? OR address LIKE ?)))"
            )
            params.extend([like] * 4)

        ws = ("WHERE " + " AND ".join(where)) if where else ""
        total_row = fetchone(db, f"SELECT COUNT(*) AS n {joins} {ws}", params)
        total = int((total_row or {}).get("n") or 0)
        rows = fetchall(
            db,
            f"SELECT c.id, c.olt, c.port, c.onu_iface, c.sn, c.is_online, "
            f"c.dn_atten_x100, c.up_atten_x100, c.onu_rx_x100, c.olt_rx_x100, "
            f"c.olt_tx_x100, c.onu_tx_x100, c.updated_at, c.dn_at, c.up_at, c.onu_rx_at, c.olt_rx_at, "
            f"p.onu_problem, p.olt_problem "
            f"{joins} {ws} ORDER BY {order_sql} LIMIT ? OFFSET ?",
            params + [per_page, (page - 1) * per_page],
        )
        sn_counts: dict[int, int] = {}
        addr_map: dict[str, dict] = {}
        if rows:
            ids = [int(r["id"]) for r in rows]
            cnt_rows = fetchall_in(
                db,
                "SELECT onu_id, COUNT(*) AS cnt FROM signal_sn_history "
                "WHERE onu_id IN ({ph}) GROUP BY onu_id",
                ids,
            )
            sn_counts = {int(r["onu_id"]): max(0, int(r["cnt"] or 0) - 1) for r in cnt_rows}
            page_sns = sorted({
                s for r in rows
                for s in (str(r.get("sn") or "").strip(), str(r.get("sn") or "").strip().upper())
                if s
            })
            if page_sns:
                ab_info = fetchall_in(
                    db,
                    "SELECT sn, login, address FROM address_book WHERE sn IN ({ph})",
                    page_sns,
                )
                for ar in ab_info:
                    key = str(ar.get("sn") or "").strip().upper()
                    if key:
                        addr_map[key] = ar

    items = []
    for r in rows:
        sn_val = r.get("sn") or ""
        ab = addr_map.get(sn_val.strip().upper()) or {}
        items.append({
            "id": int(r["id"]),
            "olt": r["olt"],
            "port": r["port"],
            "onu_iface": r["onu_iface"],
            "sn": sn_val,
            "is_online": int(r.get("is_online") or 0),
            "dn_atten": from_x100(r.get("dn_atten_x100")),
            "up_atten": from_x100(r.get("up_atten_x100")),
            "onu_rx": from_x100(r.get("onu_rx_x100")),
            "olt_rx": from_x100(r.get("olt_rx_x100")),
            "olt_tx": from_x100(r.get("olt_tx_x100")),
            "onu_tx": from_x100(r.get("onu_tx_x100")),
            "updated_at": int(r.get("updated_at") or 0),
            "onu_problem": int(r.get("onu_problem") or 0),
            "olt_problem": int(r.get("olt_problem") or 0),
            "login": ab.get("login") or "",
            "address": ab.get("address") or "",
            **_measurement_times(r),
            "sn_changes_count": sn_counts.get(int(r["id"]), 0),
        })

    return jsonify({
        "items": items,
        "total": total,
        "page": page,
        "per_page": per_page,
        "thresholds": {
            "atten_onu": float(cfg["atten_onu_threshold"]),
            "atten_olt": float(cfg["atten_olt_threshold"]),
        },
    })


@signals_bp.get("/api/signals/history")
@login_required
def signals_history():
    olt = (request.args.get("olt") or "").strip()
    onu_iface = _norm_port_filter(request.args.get("onu_iface") or "")
    sn_query = (request.args.get("sn") or "").strip().upper()
    days = _parse_int(request.args.get("days"), 30, 0, 365)
    if not ((olt and onu_iface) or sn_query):
        return jsonify({"error": "Укажите olt и onu_iface либо sn"}), 400
    return jsonify(signal_history_data(olt, onu_iface, sn_query, days))


def signal_history_data(olt: str, onu_iface: str, sn_query: str, days: int) -> dict:
    """Read the same saved measurements for the session and v1 APIs."""
    from parsers import resolve_olt_name

    settings = load_settings()
    cfg = normalize_signal_monitor_settings(settings.get("signal_monitor"))
    if olt:
        # Removed OLTs may still have history under their stored name.
        olt = resolve_olt_name(olt, settings.get("olts", [])) or olt
    cutoff_ts = (int(time.time()) - days * 86400) if days > 0 else 0
    duplicate_online = False
    with db_conn() as db:
        current = None
        sn_timeline: list[dict] = []
        pts_raw: list[dict] = []
        mode = "onu" if (olt and onu_iface) else "sn"

        if mode == "onu":
            cur_row = fetchone(
                db,
                "SELECT id, olt, port, onu_iface, sn, is_online, "
                "dn_atten_x100, up_atten_x100, onu_rx_x100, olt_rx_x100, updated_at, dn_at, up_at, onu_rx_at, olt_rx_at "
                "FROM signal_onu_current WHERE olt=? AND onu_iface=?",
                (olt, onu_iface),
            )
            if cur_row:
                onu_id = int(cur_row["id"])
                current = {
                    "id": onu_id,
                    "olt": cur_row["olt"],
                    "port": cur_row["port"],
                    "onu_iface": cur_row["onu_iface"],
                    "sn": cur_row.get("sn") or "",
                    "is_online": int(cur_row.get("is_online") or 0),
                    "dn_atten": from_x100(cur_row.get("dn_atten_x100")),
                    "up_atten": from_x100(cur_row.get("up_atten_x100")),
                    "onu_rx": from_x100(cur_row.get("onu_rx_x100")),
                    "olt_rx": from_x100(cur_row.get("olt_rx_x100")),
                    "updated_at": int(cur_row.get("updated_at") or 0),
                    **_measurement_times(cur_row),
                }
                sn_timeline = fetchall(
                    db,
                    "SELECT sn, first_seen_at, last_seen_at FROM signal_sn_history "
                    "WHERE onu_id=? ORDER BY first_seen_at ASC, id ASC",
                    (onu_id,),
                )
                if cutoff_ts:
                    pts_raw = fetchall(
                        db,
                        "SELECT h.ts, COALESCE(s.sn, '') AS sn, h.dn_atten_x100, h.up_atten_x100, "
                        "h.onu_rx_x100, h.olt_rx_x100 "
                        "FROM signal_history h "
                        "LEFT JOIN signal_sn s ON s.id = h.sn_id "
                        "WHERE h.onu_id=? AND h.ts >= ? ORDER BY h.ts ASC",
                        (onu_id, cutoff_ts),
                    )
                else:
                    pts_raw = fetchall(
                        db,
                        "SELECT h.ts, COALESCE(s.sn, '') AS sn, h.dn_atten_x100, h.up_atten_x100, "
                        "h.onu_rx_x100, h.olt_rx_x100 "
                        "FROM signal_history h "
                        "LEFT JOIN signal_sn s ON s.id = h.sn_id "
                        "WHERE h.onu_id=? ORDER BY h.ts ASC",
                        (onu_id,),
                    )
        else:
            sn_row = fetchone(db, "SELECT id, sn FROM signal_sn WHERE sn=?", (sn_query,))
            candidates = fetchall(
                db,
                "SELECT c.* FROM signal_onu_current c WHERE c.sn=? "
                "ORDER BY c.is_online DESC, "
                "(SELECT MAX(h.last_seen_at) FROM signal_sn_history h WHERE h.onu_id=c.id AND h.sn=c.sn) DESC, "
                "c.updated_at DESC, c.id DESC LIMIT 2",
                (sn_query,),
            )
            duplicate_online = len(candidates) > 1 and bool(candidates[1]["is_online"])
            cur_row = candidates[0] if candidates else None
            if cur_row:
                current = {
                    "id": int(cur_row["id"]),
                    "olt": cur_row["olt"],
                    "port": cur_row["port"],
                    "onu_iface": cur_row["onu_iface"],
                    "sn": cur_row.get("sn") or "",
                    "is_online": int(cur_row.get("is_online") or 0),
                    "dn_atten": from_x100(cur_row.get("dn_atten_x100")),
                    "up_atten": from_x100(cur_row.get("up_atten_x100")),
                    "onu_rx": from_x100(cur_row.get("onu_rx_x100")),
                    "olt_rx": from_x100(cur_row.get("olt_rx_x100")),
                    "updated_at": int(cur_row.get("updated_at") or 0),
                    **_measurement_times(cur_row),
                }
            sn_timeline = fetchall(
                db,
                "SELECT h.sn, h.first_seen_at, h.last_seen_at, c.olt, c.onu_iface "
                "FROM signal_sn_history h "
                "LEFT JOIN signal_onu_current c ON c.id = h.onu_id "
                "WHERE h.sn=? ORDER BY h.first_seen_at ASC, h.id ASC",
                (sn_query,),
            )
            if sn_row:
                sn_id = int(sn_row["id"])
                if cutoff_ts:
                    pts_raw = fetchall(
                        db,
                        "SELECT h.ts, ? AS sn, h.dn_atten_x100, h.up_atten_x100, "
                        "h.onu_rx_x100, h.olt_rx_x100, c.olt, c.onu_iface "
                        "FROM signal_history h "
                        "LEFT JOIN signal_onu_current c ON c.id = h.onu_id "
                        "WHERE h.sn_id=? AND h.ts >= ? ORDER BY h.ts ASC",
                        (sn_query, sn_id, cutoff_ts),
                    )
                else:
                    pts_raw = fetchall(
                        db,
                        "SELECT h.ts, ? AS sn, h.dn_atten_x100, h.up_atten_x100, "
                        "h.onu_rx_x100, h.olt_rx_x100, c.olt, c.onu_iface "
                        "FROM signal_history h "
                        "LEFT JOIN signal_onu_current c ON c.id = h.onu_id "
                        "WHERE h.sn_id=? ORDER BY h.ts ASC",
                        (sn_query, sn_id),
                    )

    points = []
    sn_changes = []
    prev_pt = None
    for r in pts_raw:
        if r.get("dn_atten_x100") is None and r.get("up_atten_x100") is None:
            continue
        pt = {
            "ts": int(r["ts"]),
            "sn": r.get("sn") or "",
            "dn_atten": from_x100(r.get("dn_atten_x100")),
            "up_atten": from_x100(r.get("up_atten_x100")),
            "onu_rx": from_x100(r.get("onu_rx_x100")),
            "olt_rx": from_x100(r.get("olt_rx_x100")),
        }
        if mode == "sn":
            pt["olt"] = r.get("olt") or ""
            pt["onu_iface"] = r.get("onu_iface") or ""
        points.append(pt)
        if mode == "onu" and prev_pt and prev_pt["sn"] and pt["sn"] and prev_pt["sn"] != pt["sn"]:
            sn_changes.append({
                "ts": pt["ts"],
                "old_sn": prev_pt["sn"],
                "new_sn": pt["sn"],
                "dn_before": prev_pt["dn_atten"],
                "dn_after": pt["dn_atten"],
                "up_before": prev_pt["up_atten"],
                "up_after": pt["up_atten"],
            })
        if pt["sn"]:
            prev_pt = pt

    return {
        "mode": mode,
        "current": current,
        "duplicate_online": duplicate_online,
        "points": points,
        "sn_changes": sn_changes,
        "sn_timeline": sn_timeline,
        "thresholds": {
            "atten_onu": float(cfg["atten_onu_threshold"]),
            "atten_olt": float(cfg["atten_olt_threshold"]),
        },
        "days": days,
    }


@signals_bp.post("/api/signals/poll")
@csrf_protected
@login_required
@admin_required
def signals_poll_now():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"error": "Некорректный JSON"}), 400
    olt = body.get("olt")
    if olt is not None:
        if not isinstance(olt, str) or not olt.strip() or len(olt) > 128 or any(ord(c) < 32 or ord(c) == 127 for c in olt):
            return jsonify({"error": "Некорректное имя OLT"}), 400
        olt = olt.strip()

    if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
        from olt_rpc.adapter import OltReadOnlyRpcAdapter
        res = OltReadOnlyRpcAdapter(timeout=15.0).signals_poll_now(olt)
    else:
        res = signal_monitor.trigger_poll(olt)
    return jsonify({"ok": True, **res})


@signals_bp.post("/api/signals/prune")
@csrf_protected
@login_required
@admin_required
def signals_prune():
    body = request.get_json(silent=True) or {}
    days = None
    if isinstance(body, dict) and "retention_days" in body:
        val = body["retention_days"]
        if type(val) is not int or not (1 <= val <= 365):
            return jsonify({"error": "retention_days — укажите целое число от 1 до 365"}), 400
        days = val
    res = prune_signal_history(days)
    cfg = normalize_signal_monitor_settings(load_settings().get("signal_monitor"))
    prune_events(cfg["event_retention_days"])
    return jsonify({"ok": True, **res})
