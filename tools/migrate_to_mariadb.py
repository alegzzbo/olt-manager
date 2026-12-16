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
# (table, [columns], unique_key_for_skip_check)
TABLES = [
    ('app_settings',   ['key', 'value'],                                           'key'),
    ('app_users',      ['username', 'password', 'role'],                           'username'),
    ('migrations',     ['timestamp', 'sn', 'source_olt', 'source_port',
                        'target_olt', 'target_port', 'operator', 'notes'],         None),
    ('audit_log',      ['timestamp', 'username', 'action', 'olt', 'detail',
                        'result'],                                                  None),
    ('registrations',  ['timestamp', 'sn', 'olt', 'onu_iface', 'onu_type',
                        'vlan', 'operator', 'description', 'signal_rx',
                        'signal_tx'],                                               None),
    ('oxidized_cache', ['olt_name', 'olt_ip', 'onu_iface', 'sn', 'onu_type',
                        'updated_at'],                                              None),
    ('oxidized_sync',  ['olt_name', 'marker', 'synced_at'],                        'olt_name'),
    ('address_book',   ['sn', 'login', 'address', 'updated_at'],                   'sn'),
    ('esb_cache',      ['login', 'sn', 'result_json', 'cached_at'],                'login'),
    ('esb_cache_list', ['q', 'list_json', 'cached_at'],                            'q'),
    ('uncfg_cache',    ['olt_name', 'sn', 'port', 'model', 'version', 'seen_at'],  None),
    ('olt_profiles',   ['olt_name', 'name', 'vlan', 'updated_at'],                 None),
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
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import db as _db
        _db.init_db()
        _db.migrate_db()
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
    try:
        import pymysql
        import pymysql.cursors
    except ImportError:
        log.error('pymysql not installed: pip install pymysql')
        sys.exit(1)

    # Import config — works when run from project root
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from config import DB_HOST, DB_PORT, DB_NAME, DB_USER, DB_PASSWORD, DB_TYPE
    if DB_TYPE.lower() != 'mariadb':
        log.warning(f'OLT_DB_TYPE={DB_TYPE!r} — expected "mariadb". Continue anyway? [y/N] ', end='')
        if input().strip().lower() != 'y':
            sys.exit(0)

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
                  unique_key: str | None, truncate: bool, dry_run: bool) -> tuple[int, int]:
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

    if effective_cols:
        cur_sq = sqlite_conn.execute(f'SELECT {", ".join(effective_cols)} FROM {table}')
    else:
        log.info(f'  {table}: no matching columns — skip')
        return 0, 0

    rows = cur_sq.fetchall()
    if not rows:
        log.info(f'  {table}: empty — skip')
        return 0, 0

    log.info(f'  {table}: {len(rows)} rows from SQLite')

    if dry_run:
        log.info(f'  {table}: [dry-run] would insert {len(rows)} rows')
        return len(rows), 0

    with maria_conn.cursor() as cur:
        if truncate:
            cur.execute('SET FOREIGN_KEY_CHECKS=0')
            cur.execute(f'TRUNCATE TABLE `{table}`')
            cur.execute('SET FOREIGN_KEY_CHECKS=1')
            log.info(f'  {table}: truncated')

        placeholders = ', '.join(['%s'] * len(cols))
        col_list     = ', '.join(f'`{c}`' for c in cols)

        if unique_key:
            sql = (f'INSERT IGNORE INTO `{table}` ({col_list}) VALUES ({placeholders})')
        else:
            sql = (f'INSERT INTO `{table}` ({col_list}) VALUES ({placeholders})')

        inserted = skipped = 0
        batch = []
        BATCH_SIZE = 500

        for row in rows:
            # Build full row with NULLs for columns missing from SQLite
            values = tuple(
                row[effective_cols.index(c)] if c in effective_cols else None
                for c in cols
            )
            batch.append(values)
            if len(batch) >= BATCH_SIZE:
                affected = sum(cur.execute(sql, v) or 1 for v in batch)
                inserted += affected
                skipped  += len(batch) - affected
                batch = []

        if batch:
            affected = sum(cur.execute(sql, v) or 1 for v in batch)
            inserted += affected
            skipped  += len(batch) - affected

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

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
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
    for table, cols, unique_key in TABLES:
        try:
            ins, skp = migrate_table(
                sqlite_conn, maria_conn, table, cols,
                unique_key, args.truncate, args.dry_run,
            )
            total_inserted += ins
            total_skipped  += skp
        except Exception as e:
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


if __name__ == '__main__':
    main()
