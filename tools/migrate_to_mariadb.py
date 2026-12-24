#!/usr/bin/env python3
"""
Migrate OLT Manager data from SQLite to MariaDB.

Usage:
    python3 tools/migrate_to_mariadb.py [--dry-run] [--sqlite PATH] [--truncate]

Options:
    --dry-run       Show what would be done, write nothing to MariaDB
    --sqlite PATH   Path to SQLite file (default: from config.py DB_PATH)
    --truncate      Truncate MariaDB tables before insert (default: skip existing rows)

MariaDB connection is taken from config.py (env-vars OLT_DB_*).
Make sure OLT_DB_TYPE=mariadb and credentials are set before running.

Tables migrated (in safe order):
    migrations, audit_log, registrations, oxidized_cache, oxidized_sync
"""
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import sqlite3
import argparse
import logging
import pymysql

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    datefmt='%H:%M:%S',
)
log = logging.getLogger('migrate')

# ── Tables and their INSERT strategy ─────────────────────────────────────────
# (table, [columns], ignore_duplicates)
TABLES = [
    ('app_settings',        ['key', 'value'],                                           True),
    ('app_users',           ['username', 'password', 'role', 'prefs'],                  True),
    ('migrations',          ['timestamp', 'sn', 'source_olt', 'source_port',
                             'target_olt', 'target_port', 'operator', 'notes'],         False),
    ('audit_log',           ['timestamp', 'username', 'action', 'olt', 'detail',
                             'result'],                                                  False),
    ('registrations',       ['timestamp', 'sn', 'olt', 'onu_iface', 'onu_type',
                             'vlan', 'operator', 'description', 'signal_rx',
                             'signal_tx'],                                               False),
    ('oxidized_cache',      ['olt_name', 'olt_ip', 'onu_iface', 'sn', 'onu_type',
                             'updated_at'],                                              False),
    ('oxidized_sync',       ['olt_name', 'marker', 'synced_at'],                        True),
    ('oxidized_node_names', ['oxd_name', 'hostname', 'ip', 'updated_at'],               True),
    ('address_book',        ['sn', 'login', 'address', 'updated_at'],                   True),
    ('esb_cache',           ['login', 'sn', 'result_json', 'cached_at'],                True),
    ('esb_cache_list',      ['q', 'list_json', 'cached_at'],                            True),
    ('uncfg_cache',         ['olt_name', 'sn', 'port', 'model', 'version', 'seen_at'],  True),
    ('olt_profiles',        ['olt_name', 'name', 'vlan', 'updated_at'],                 True),
    ('olt_operation_journal', ['operation_id', 'fingerprint', 'operation_type', 'state',
                               'olt', 'target', 'actor', 'result_json', 'created_at',
                               'updated_at'],                                            True),
    ('incidents',           ['id', 'dedup_key', 'scope', 'olt', 'port', 'status',
                             'severity', 'cause_tag', 'cause_note', 'cause_json',
                             'affected_ports', 'peak_stops', 'last_stops',
                             'alerts_count', 'started_at', 'last_signal_at',
                             'timeout_sec', 'analyzed_at', 'closed_at', 'closed_by',
                             'close_reason', 'parent_id', 'olt_reach', 'term_json',
                             'rca_json', 'enrich_error', 'sessions_total',
                             'sessions_recovered', 'recovery_pct'],                      True),
    ('incident_alerts',     ['id', 'incident_id', 'fingerprint', 'am_status',
                             'alertname', 'starts_at', 'stops', 'labels',
                             'annotations', 'received_at'],                              True),
    ('incident_sessions',   ['id', 'incident_id', 'skey', 'login', 'mac', 'onu',
                             'port', 'cause', 'stopped_at', 'started_at', 'recovered'],  True),
    ('incident_logs',       ['id', 'incident_id', 'ts', 'host', 'msg'],                 True),
]

def connect_sqlite(path: str):
    if not os.path.exists(path):
        log.error(f'SQLite file not found: {path}')
        sys.exit(1)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def check_or_create_schema(maria_conn) -> bool:
    """Check MariaDB schema, auto-create if missing. Returns True if OK."""
    with maria_conn.cursor() as cur:
        cur.execute("SHOW TABLES")
        existing = {list(r.values())[0] for r in cur.fetchall()}

    required = {t for t, *_ in TABLES}
    missing  = required - existing

    if not missing:
        log.info(f'MariaDB schema OK — all {len(required)} tables present')
        return True

    log.warning(f'Missing tables: {sorted(missing)}')
    log.info('Attempting to create schema via init_db()...')
    try:
        import db as _db
        import incidents as _inc
        _db.init_db()
        _db.migrate_db()
        _inc.ensure_tables()
        log.info('Schema created successfully')
        return True
    except Exception as e:
        log.error(f'Failed to auto-create schema: {e}')
        log.error('Set OLT_DB_TYPE=mariadb and run the app once to create schema, then re-run.')
        return False


def table_exists_in_sqlite(sqlite_conn, table: str) -> bool:
    row = sqlite_conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def connect_mariadb(DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME):
    conn = pymysql.connect(
        host=DB_HOST, port=DB_PORT,
        user=DB_USER, password=DB_PASSWORD,
        database=DB_NAME,
        charset='utf8mb4',
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
    )
    log.info(f'Connected to MariaDB: {DB_USER}@{DB_HOST}:{DB_PORT}/{DB_NAME}')
    return conn


def migrate_table(sqlite_conn, maria_conn, table: str, cols: list[str],
                  ignore_dups: bool, truncate: bool, dry_run: bool) -> tuple[int, int]:
    """Returns (inserted, skipped)."""
    # Skip if table doesn't exist in SQLite (new tables added after migration)
    if not table_exists_in_sqlite(sqlite_conn, table):
        log.info(f'  {table}: not in SQLite — skip')
        return 0, 0

    # Only select columns that exist in SQLite
    sqlite_cols_info = sqlite_conn.execute(f'PRAGMA table_info({table})').fetchall()
    sqlite_cols = {r[1] for r in sqlite_cols_info}
    effective_cols = [c for c in cols if c in sqlite_cols]
    missing_cols   = [c for c in cols if c not in sqlite_cols]
    if missing_cols:
        log.warning(f'  {table}: SQLite missing columns {missing_cols} — using NULL for them')

    if not effective_cols:
        log.info(f'  {table}: no matching columns — skip')
        return 0, 0

    total_rows = sqlite_conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
    if not total_rows:
        log.info(f'  {table}: empty — skip')
        return 0, 0

    log.info(f'  {table}: {total_rows} rows from SQLite')

    if dry_run:
        log.info(f'  {table}: [dry-run] would insert {total_rows} rows')
        return total_rows, 0

    col_index = {c: i for i, c in enumerate(effective_cols)}
    col_map = [col_index.get(c) for c in cols]

    with maria_conn.cursor() as cur:
        if truncate:
            cur.execute('SET FOREIGN_KEY_CHECKS=0')
            cur.execute(f'TRUNCATE TABLE `{table}`')
            cur.execute('SET FOREIGN_KEY_CHECKS=1')
            log.info(f'  {table}: truncated')

        placeholders = ', '.join(['%s'] * len(cols))
        col_list     = ', '.join(f'`{c}`' for c in cols)
        verb = 'INSERT IGNORE INTO' if ignore_dups else 'INSERT INTO'
        sql = f'{verb} `{table}` ({col_list}) VALUES ({placeholders})'

        inserted = skipped = 0
        BATCH_SIZE = 500
        cur_sq = sqlite_conn.execute(f'SELECT {", ".join(effective_cols)} FROM {table}')
        while True:
            chunk = cur_sq.fetchmany(BATCH_SIZE)
            if not chunk:
                break
            batch = [
                tuple(row[idx] if idx is not None else None for idx in col_map)
                for row in chunk
            ]
            affected = cur.executemany(sql, batch)
            if affected is None or affected < 0:
                affected = len(batch)
            inserted += affected
            skipped  += max(0, len(batch) - affected)

    maria_conn.commit()
    log.info(f'  {table}: inserted={inserted} skipped={skipped}')
    return inserted, skipped


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--dry-run',  action='store_true', help='No writes to MariaDB')
    parser.add_argument('--truncate', action='store_true', help='Truncate tables before insert')
    parser.add_argument('--sqlite',   default=None,        help='Path to SQLite file')
    args = parser.parse_args()

    from config import DB_PATH, DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME
    sqlite_path = args.sqlite or DB_PATH

    log.info('=' * 60)
    log.info('OLT Manager — SQLite → MariaDB migration')
    log.info(f'SQLite:  {sqlite_path}')
    log.info(f'Dry run: {args.dry_run}')
    log.info(f'Truncate: {args.truncate}')
    log.info('=' * 60)

    sqlite_conn = connect_sqlite(sqlite_path)
    maria_conn  = None if args.dry_run else connect_mariadb(DB_HOST, DB_PORT, DB_USER, DB_PASSWORD, DB_NAME)

    # Verify / auto-create MariaDB schema
    if not args.dry_run:
        if not check_or_create_schema(maria_conn):
            sys.exit(1)

    total_inserted = total_skipped = 0
    failed_tables = []
    for table, cols, ignore_dups in TABLES:
        try:
            ins, skp = migrate_table(
                sqlite_conn, maria_conn, table, cols,
                ignore_dups, args.truncate, args.dry_run,
            )
            total_inserted += ins
            total_skipped  += skp
        except Exception as e:
            failed_tables.append(table)
            log.error(f'  {table}: FAILED — {e}')
            if not args.dry_run and maria_conn:
                try:
                    maria_conn.rollback()
                except Exception:
                    pass

    sqlite_conn.close()
    if maria_conn:
        maria_conn.close()

    log.info('=' * 60)
    log.info(f'Done. Inserted: {total_inserted}, Skipped: {total_skipped}')
    if args.dry_run:
        log.info('[dry-run] Nothing was written to MariaDB')
    if failed_tables:
        log.error(f'Migration failed for tables: {failed_tables}')
        sys.exit(1)


if __name__ == '__main__':
    main()
