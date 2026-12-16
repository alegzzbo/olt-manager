"""Durable idempotency journal for equipment write operations.

The journal stores fingerprints and a redacted result summary only. It never
stores credentials or raw CLI transcripts. A process restart converts any
in-flight write to ``uncertain``; it is never replayed automatically.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any


def _now() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat(sep=" ", timespec="microseconds")


def _redact(value: Any, *, key: str = "") -> Any:
    forbidden = ("password", "passwd", "secret", "community", "token", "command", "raw", "output", "credential")
    if any(part in key.lower() for part in forbidden):
        return "[redacted]"
    if isinstance(value, dict):
        return {str(k): _redact(v, key=str(k)) for k, v in value.items() if not any(
            part in str(k).lower() for part in forbidden)}
    if isinstance(value, (list, tuple)):
        return [_redact(v) for v in value[:100]]
    if isinstance(value, str):
        return value[:2000]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:500]


class OperationJournal:
    """SQLite/MariaDB durable operation journal using the application's DB layer."""

    def __init__(self):
        self.ensure_schema()

    @staticmethod
    def ensure_schema() -> None:
        from db import db_conn, db_type
        if db_type() == "mariadb":
            ddl = """CREATE TABLE IF NOT EXISTS olt_operation_journal (
                operation_id VARCHAR(96) NOT NULL PRIMARY KEY,
                fingerprint CHAR(64) NOT NULL,
                operation_type VARCHAR(32) NOT NULL,
                state VARCHAR(16) NOT NULL,
                olt VARCHAR(128) NOT NULL DEFAULT '',
                target VARCHAR(255) NOT NULL DEFAULT '',
                actor VARCHAR(128) NOT NULL DEFAULT '',
                result_json LONGTEXT NULL,
                created_at VARCHAR(32) NOT NULL,
                updated_at VARCHAR(32) NOT NULL,
                INDEX idx_olt_op_state (state),
                INDEX idx_olt_op_olt (olt)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4"""
        else:
            ddl = """CREATE TABLE IF NOT EXISTS olt_operation_journal (
                operation_id TEXT PRIMARY KEY,
                fingerprint TEXT NOT NULL,
                operation_type TEXT NOT NULL,
                state TEXT NOT NULL,
                olt TEXT NOT NULL DEFAULT '',
                target TEXT NOT NULL DEFAULT '',
                actor TEXT NOT NULL DEFAULT '',
                result_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        with db_conn() as conn:
            if db_type() == "mariadb":
                with conn.cursor() as cur:
                    cur.execute(ddl)
                    for stmt in (
                        "CREATE INDEX idx_olt_op_state ON olt_operation_journal(state)",
                        "CREATE INDEX idx_olt_op_olt ON olt_operation_journal(olt)",
                    ):
                        try:
                            cur.execute(stmt)
                        except Exception as exc:
                            # Duplicate index is expected on subsequent starts.
                            if "duplicate" not in str(exc).lower() and "exists" not in str(exc).lower():
                                raise
            else:
                conn.execute(ddl)
                conn.execute("CREATE INDEX IF NOT EXISTS idx_olt_op_state ON olt_operation_journal(state)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_olt_op_olt ON olt_operation_journal(olt)")

    def claim(self, operation_id: str, fingerprint: str, operation_type: str,
              metadata: dict[str, Any] | None = None) -> dict:
        from db import db_conn, db_type, fetchone, execute
        meta = metadata or {}
        now = _now()
        values = (operation_id, fingerprint, operation_type, "running",
                  str(meta.get("olt") or "")[:128], str(meta.get("target") or "")[:255],
                  str(meta.get("actor") or "")[:128], None, now, now)
        with db_conn() as conn:
            if db_type() == "mariadb":
                # INSERT IGNORE preserves the first claimant under concurrent RPC clients.
                with conn.cursor() as cur:
                    cur.execute("""INSERT IGNORE INTO olt_operation_journal
                        (operation_id,fingerprint,operation_type,state,olt,target,actor,result_json,created_at,updated_at)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""", values)
                    created = cur.rowcount == 1
            else:
                cur = conn.execute("""INSERT OR IGNORE INTO olt_operation_journal
                    (operation_id,fingerprint,operation_type,state,olt,target,actor,result_json,created_at,updated_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?)""", values)
                created = cur.rowcount == 1
            row = fetchone(conn, "SELECT * FROM olt_operation_journal WHERE operation_id=?", (operation_id,))
        if not row:
            raise RuntimeError("operation journal claim failed")
        decoded = self._decode(row)
        decoded["_created"] = created
        return decoded

    def finish(self, operation_id: str, fingerprint: str, result: dict) -> None:
        from db import db_conn, execute
        safe = _redact(result)
        encoded = json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
        with db_conn() as conn:
            execute(conn, """UPDATE olt_operation_journal
                SET state=?, result_json=?, updated_at=?
                WHERE operation_id=? AND fingerprint=?""",
                (str(safe.get("state") or "completed"), encoded, _now(), operation_id, fingerprint))

    def update_progress(self, operation_id: str, progress: dict) -> None:
        """Persist the latest redacted progress without changing running state."""
        from db import db_conn, execute, fetchone
        safe = _redact({"progress": progress})
        encoded = json.dumps(safe, ensure_ascii=False, separators=(",", ":"))
        with db_conn() as conn:
            row = fetchone(conn, "SELECT result_json FROM olt_operation_journal WHERE operation_id=?",
                           (operation_id,))
            if not row:
                return
            try:
                existing = json.loads(row.get("result_json") or "{}")
            except (TypeError, ValueError):
                existing = {}
            if not isinstance(existing, dict):
                existing = {}
            existing.update(safe)
            execute(conn, """UPDATE olt_operation_journal SET result_json=?, updated_at=?
                WHERE operation_id=? AND state='running'""",
                (json.dumps(existing, ensure_ascii=False, separators=(",", ":")),
                 _now(), operation_id))

    def get(self, operation_id: str) -> dict | None:
        from db import db_conn, fetchone
        with db_conn() as conn:
            row = fetchone(conn, "SELECT * FROM olt_operation_journal WHERE operation_id=?", (operation_id,))
        return self._decode(row) if row else None

    def mark_interrupted(self) -> int:
        """Mark writes left running by a previous process as uncertain, never replay."""
        from db import db_conn, db_type, execute
        now = _now()
        message = ("service restarted while operation was running; "
                   "verify actual ONU state before any new write")
        with db_conn() as conn:
            sql = "SELECT operation_id,result_json FROM olt_operation_journal WHERE state='running'"
            if db_type() == "mariadb":
                with conn.cursor() as cur:
                    cur.execute(sql)
                    rows = list(cur.fetchall())
            else:
                rows = [dict(row) for row in conn.execute(sql).fetchall()]
            for row in rows:
                try:
                    previous = json.loads(row.get("result_json") or "{}")
                except (TypeError, ValueError):
                    previous = {}
                if not isinstance(previous, dict):
                    previous = {}
                result = {"state": "uncertain", "message": message}
                if isinstance(previous.get("progress"), dict):
                    result["progress"] = previous["progress"]
                execute(conn, """UPDATE olt_operation_journal SET state='uncertain', result_json=?, updated_at=?
                    WHERE operation_id=? AND state='running'""",
                    (json.dumps(result, ensure_ascii=False), now, row["operation_id"]))
            return len(rows)

    @staticmethod
    def _decode(row: dict) -> dict:
        result = dict(row)
        raw = result.get("result_json")
        try:
            result["result"] = json.loads(raw) if raw else None
        except (TypeError, ValueError):
            result["result"] = None
        return result
