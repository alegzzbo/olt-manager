"""
Database layer.
Supports SQLite (default) and MariaDB/MySQL via PyMySQL.
Backend chosen from config.py (env-vars OLT_DB_TYPE etc.).

Settings and users are stored in the DB (tables: app_settings, app_users).
DB connection params live in config.py only — no chicken-and-egg.
"""
import copy
import json
import logging
import os
import sqlite3
from contextlib import contextmanager

from envutil import load_dotenv
load_dotenv()

from config import (
    DB_HOST, DB_NAME, DB_PASSWORD, DB_PATH,
    DB_PORT, DB_TYPE, DB_USER, DEFAULT_SETTINGS,
)
from werkzeug.security import generate_password_hash

log = logging.getLogger(__name__)


# ─── CONNECTION ───────────────────────────────────────────────────────────────

def _connect_sqlite():
    parent = os.path.dirname(DB_PATH)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA synchronous=NORMAL')
    conn.execute('PRAGMA foreign_keys=ON')
    conn.execute('PRAGMA busy_timeout=5000')
    conn.execute('PRAGMA cache_size=-8000')    # 8 MB page cache per connection
    conn.execute('PRAGMA mmap_size=67108864')  # 64 MB memory-mapped I/O
    conn.execute('PRAGMA temp_store=MEMORY')   # temp tables in RAM
    return conn


def _connect_mariadb():
    import pymysql
    import pymysql.cursors
    return pymysql.connect(
        host=DB_HOST, port=DB_PORT,
        database=DB_NAME, user=DB_USER, password=DB_PASSWORD,
        charset='utf8mb4',
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
        connect_timeout=5,
        read_timeout=30,
        write_timeout=30,
    )


def db_type() -> str:
    return DB_TYPE.lower()


# ─── CONNECTION POOL ──────────────────────────────────────────────────────────
# get_db() used to open a brand-new connection (TCP+auth on MariaDB, 6 PRAGMAs on
# SQLite) for EVERY query. Callers still call conn.close() — that now returns the
# connection to the pool (after rollback) instead of destroying it.
import queue as _queue
import time as _time

def _configured_pool_max() -> int:
    raw = os.environ.get('OLT_DB_POOL_SIZE', '').strip()
    if raw:
        try:
            return max(1, min(64, int(raw)))
        except ValueError:
            pass
    try:
        from olt_service.ownership import configured_gunicorn_workers
        workers = configured_gunicorn_workers()
    except Exception:
        workers = 1
    if workers <= 1:
        return 16
    return max(4, min(16, 48 // workers))


_POOL_MAX  = _configured_pool_max()
_POOL_IDLE = 30      # seconds idle before MariaDB ping on checkout
_pool: "_queue.LifoQueue" = _queue.LifoQueue(maxsize=_POOL_MAX)


class _PooledConn:
    def __init__(self, conn):
        object.__setattr__(self, '_c', conn)
        object.__setattr__(self, '_closed', False)

    def __getattr__(self, name):
        return getattr(self._c, name)

    def __setattr__(self, name, value):
        setattr(self._c, name, value)

    def __enter__(self):
        return self

    def __exit__(self, et, ev, tb):
        if et is None:
            self._c.commit()
        else:
            self._c.rollback()
        return False

    def __del__(self):
        # Close a connection that was abandoned before close() returned it to the pool.
        try:
            if not self._closed:
                object.__setattr__(self, '_closed', True)
                self._c.close()
        except Exception:
            pass

    def close(self):
        if self._closed:
            return
        object.__setattr__(self, '_closed', True)
        c = self._c
        try:
            c.rollback()
            _pool.put_nowait((c, _time.monotonic()))
        except Exception:
            try:
                c.close()
            except Exception:
                pass


def get_db():
    mariadb = db_type() == 'mariadb'
    while True:
        try:
            c, ts = _pool.get_nowait()
        except _queue.Empty:
            break
        if mariadb and _time.monotonic() - ts > _POOL_IDLE:
            try:
                c.ping(reconnect=True)
            except Exception:
                try: c.close()
                except Exception: pass
                continue
        return _PooledConn(c)
    return _PooledConn(_connect_mariadb() if mariadb else _connect_sqlite())


@contextmanager
def db_conn():
    conn = get_db()
    try:
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


# ─── QUERY HELPERS ───────────────────────────────────────────────────────────

def _sql(sql: str) -> str:
    """Translate ? → %s for MariaDB."""
    return sql.replace('?', '%s') if db_type() == 'mariadb' else sql


def upsert_sql(table: str, cols: list[str], conflict_col: str,
                update_cols: list[str] | None = None) -> str:
    """
    Build a backend-appropriate UPSERT statement.

    SQLite uses `INSERT ... ON CONFLICT(col) DO UPDATE SET ...`.
    MariaDB does NOT understand ON CONFLICT (that's SQLite/Postgres syntax) —
    it needs `INSERT ... ON DUPLICATE KEY UPDATE ...`. Previously these two
    upsert dialects were hard-coded as SQLite-only strings in several places
    (db.py, crypto.py, telegram_parser.py), which raised a SQL syntax error
    the moment db_type=mariadb. Always build the upsert through this helper
    instead of writing "ON CONFLICT" by hand.
    """
    update_cols = update_cols or [c for c in cols if c != conflict_col]
    placeholders = ', '.join(['?'] * len(cols))
    # Quote identifiers: `key` is a reserved word in MariaDB (backticks also valid in SQLite)
    col_list = ', '.join(f'`{c}`' for c in cols)
    if db_type() == 'mariadb':
        updates = ', '.join(f'`{c}`=VALUES(`{c}`)' for c in update_cols)
        return (f'INSERT INTO `{table}` ({col_list}) VALUES ({placeholders}) '
                f'ON DUPLICATE KEY UPDATE {updates}')
    updates = ', '.join(f'`{c}`=excluded.`{c}`' for c in update_cols)
    return (f'INSERT INTO {table} ({col_list}) VALUES ({placeholders}) '
            f'ON CONFLICT(`{conflict_col}`) DO UPDATE SET {updates}')


def fetchall_in(conn, sql: str, values, chunk: int = 500) -> list:
    """fetchall для `... IN ({ph}) ...` по любому числу значений.

    sql содержит маркер `{ph}`; значения режутся на пачки, чтобы не упереться в лимит
    переменных SQLite (999 в старых сборках) и max_allowed_packet MariaDB."""
    vals = list(values)
    out: list = []
    for i in range(0, len(vals), chunk):
        part = vals[i:i + chunk]
        out.extend(fetchall(conn, sql.replace('{ph}', ','.join('?' * len(part))), part))
    return out


def fetchall(conn, sql: str, params=()) -> list[dict]:
    if db_type() == 'mariadb':
        with conn.cursor() as cur:
            cur.execute(sql.replace('?', '%s'), params)
            return list(cur.fetchall())
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def fetchone(conn, sql: str, params=()) -> dict | None:
    rows = fetchall(conn, sql, params)
    return rows[0] if rows else None


def execute(conn, sql: str, params=()):
    if db_type() == 'mariadb':
        with conn.cursor() as cur:
            cur.execute(sql.replace('?', '%s'), params)
            return cur.lastrowid
    return conn.execute(sql, params).lastrowid


def executemany(conn, sql: str, params_seq):
    """Execute sql for each params tuple in params_seq."""
    if db_type() == 'mariadb':
        with conn.cursor() as cur:
            cur.executemany(sql.replace('?', '%s'), params_seq)
    else:
        conn.executemany(sql, params_seq)


# ─── SCHEMA ───────────────────────────────────────────────────────────────────

_SCHEMA_SQLITE = '''
    CREATE TABLE IF NOT EXISTS app_settings (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL DEFAULT '{}'
    );
    CREATE TABLE IF NOT EXISTS app_users (
        username TEXT PRIMARY KEY,
        password TEXT NOT NULL,
        role     TEXT NOT NULL DEFAULT 'user',
        prefs    TEXT NOT NULL DEFAULT '{}'
    );
    CREATE TABLE IF NOT EXISTS migrations (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp   TEXT    NOT NULL,
        sn          TEXT    NOT NULL,
        source_olt  TEXT    NOT NULL DEFAULT '',
        source_port TEXT    NOT NULL DEFAULT '',
        target_olt  TEXT    NOT NULL,
        target_port TEXT    NOT NULL,
        operator    TEXT    DEFAULT '',
        notes       TEXT    DEFAULT ''
    );
    CREATE INDEX IF NOT EXISTS idx_mig_sn      ON migrations(sn);
    CREATE INDEX IF NOT EXISTS idx_mig_ts      ON migrations(timestamp);
    CREATE INDEX IF NOT EXISTS idx_mig_src_olt ON migrations(source_olt);
    CREATE INDEX IF NOT EXISTS idx_mig_tgt_olt ON migrations(target_olt);
    CREATE TABLE IF NOT EXISTS audit_log (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT NOT NULL,
        username  TEXT NOT NULL,
        action    TEXT NOT NULL,
        olt       TEXT NOT NULL DEFAULT '',
        detail    TEXT DEFAULT '',
        result    TEXT DEFAULT 'ok'
    );
    CREATE INDEX IF NOT EXISTS idx_audit_ts     ON audit_log(timestamp);
    CREATE INDEX IF NOT EXISTS idx_audit_olt    ON audit_log(olt);
    CREATE INDEX IF NOT EXISTS idx_audit_user   ON audit_log(username);
    CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log(action);
    CREATE TABLE IF NOT EXISTS registrations (
        id        INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp TEXT NOT NULL,
        sn        TEXT NOT NULL,
        olt       TEXT NOT NULL,
        onu_iface TEXT NOT NULL,
        onu_type  TEXT DEFAULT '',
        vlan      TEXT DEFAULT '',
        operator  TEXT DEFAULT '',
        description TEXT DEFAULT '',
        signal_rx REAL DEFAULT NULL,
        signal_tx REAL DEFAULT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_reg_sn       ON registrations(sn);
    CREATE INDEX IF NOT EXISTS idx_reg_olt      ON registrations(olt);
    CREATE INDEX IF NOT EXISTS idx_reg_ts       ON registrations(timestamp);
    CREATE INDEX IF NOT EXISTS idx_reg_operator ON registrations(operator);
    CREATE INDEX IF NOT EXISTS idx_reg_olt_iface_ts ON registrations(olt, onu_iface, timestamp);
    CREATE TABLE IF NOT EXISTS oxidized_cache (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        olt_name   TEXT NOT NULL,
        olt_ip     TEXT NOT NULL DEFAULT '',
        onu_iface  TEXT NOT NULL,
        sn         TEXT NOT NULL,
        onu_type   TEXT DEFAULT '',
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_oxcache_sn    ON oxidized_cache(sn);
    CREATE INDEX IF NOT EXISTS idx_oxcache_olt   ON oxidized_cache(olt_name);
    CREATE INDEX IF NOT EXISTS idx_oxcache_iface ON oxidized_cache(onu_iface);
    CREATE TABLE IF NOT EXISTS olt_profiles (
        olt_name   TEXT NOT NULL,
        name       TEXT NOT NULL,
        vlan       TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL,
        PRIMARY KEY (olt_name, name)
    );
    CREATE TABLE IF NOT EXISTS address_book (
        sn         TEXT PRIMARY KEY,
        login      TEXT NOT NULL DEFAULT '',
        address    TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_addr_login ON address_book(login);
    CREATE TABLE IF NOT EXISTS esb_cache (
        login      TEXT PRIMARY KEY,
        sn         TEXT,
        result_json TEXT NOT NULL,
        cached_at  TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_esb_cache_sn ON esb_cache(sn);
    CREATE TABLE IF NOT EXISTS esb_cache_list (
        q          TEXT PRIMARY KEY,
        list_json  TEXT NOT NULL,
        cached_at  TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS oxidized_node_names (
        oxd_name   TEXT PRIMARY KEY,
        hostname   TEXT NOT NULL DEFAULT '',
        ip         TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS oxidized_sync (
        olt_name  TEXT PRIMARY KEY,
        marker    TEXT,
        synced_at TEXT
    );
    CREATE TABLE IF NOT EXISTS uncfg_cache (
        olt_name  TEXT NOT NULL,
        sn        TEXT NOT NULL,
        port      TEXT NOT NULL DEFAULT '',
        seen_at   TEXT NOT NULL,
        model     TEXT DEFAULT '',
        version   TEXT DEFAULT '',
        PRIMARY KEY (olt_name, sn)
    );
    CREATE TABLE IF NOT EXISTS olt_operation_journal (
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
    );
    CREATE INDEX IF NOT EXISTS idx_olt_op_state ON olt_operation_journal(state);
    CREATE INDEX IF NOT EXISTS idx_olt_op_olt ON olt_operation_journal(olt);
'''

_SCHEMA_MARIADB = '''
    CREATE TABLE IF NOT EXISTS app_settings (
        `key`   VARCHAR(64) PRIMARY KEY,
        `value` LONGTEXT    NOT NULL DEFAULT '{}'
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

    CREATE TABLE IF NOT EXISTS app_users (
        username VARCHAR(128) PRIMARY KEY,
        password VARCHAR(256) NOT NULL,
        role     VARCHAR(32)  NOT NULL DEFAULT 'user',
        prefs    TEXT         NOT NULL DEFAULT '{}'
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

    CREATE TABLE IF NOT EXISTS migrations (
        id          INT          NOT NULL AUTO_INCREMENT PRIMARY KEY,
        timestamp   DATETIME     NOT NULL,
        sn          VARCHAR(64)  NOT NULL,
        source_olt  VARCHAR(128) NOT NULL DEFAULT '',
        source_port VARCHAR(128) NOT NULL DEFAULT '',
        target_olt  VARCHAR(128) NOT NULL,
        target_port VARCHAR(128) NOT NULL,
        operator    VARCHAR(128) DEFAULT '',
        notes       TEXT         DEFAULT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

    CREATE TABLE IF NOT EXISTS audit_log (
        id        INT          NOT NULL AUTO_INCREMENT PRIMARY KEY,
        timestamp DATETIME     NOT NULL,
        username  VARCHAR(128) NOT NULL,
        action    VARCHAR(64)  NOT NULL,
        olt       VARCHAR(128) NOT NULL DEFAULT '',
        detail    TEXT         DEFAULT NULL,
        result    VARCHAR(16)  DEFAULT 'ok'
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

    CREATE TABLE IF NOT EXISTS registrations (
        id          INT          NOT NULL AUTO_INCREMENT PRIMARY KEY,
        timestamp   DATETIME     NOT NULL,
        sn          VARCHAR(64)  NOT NULL,
        olt         VARCHAR(128) NOT NULL,
        onu_iface   VARCHAR(64)  NOT NULL,
        onu_type    VARCHAR(64)  DEFAULT '',
        vlan        VARCHAR(16)  DEFAULT '',
        operator    VARCHAR(128) DEFAULT '',
        description VARCHAR(256) DEFAULT '',
        signal_rx   FLOAT        DEFAULT NULL,
        signal_tx   FLOAT        DEFAULT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

    CREATE INDEX IF NOT EXISTS idx_reg_sn  ON registrations(sn);
    CREATE INDEX IF NOT EXISTS idx_reg_olt ON registrations(olt);

    CREATE TABLE IF NOT EXISTS oxidized_cache (
        id         INT          NOT NULL AUTO_INCREMENT PRIMARY KEY,
        olt_name   VARCHAR(128) NOT NULL,
        olt_ip     VARCHAR(64)  NOT NULL DEFAULT '',
        onu_iface  VARCHAR(64)  NOT NULL,
        sn         VARCHAR(64)  NOT NULL,
        onu_type   VARCHAR(64)  DEFAULT '',
        updated_at DATETIME     NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

    CREATE INDEX IF NOT EXISTS idx_oxcache_sn  ON oxidized_cache(sn);
    CREATE INDEX IF NOT EXISTS idx_oxcache_olt ON oxidized_cache(olt_name);

    CREATE TABLE IF NOT EXISTS oxidized_sync (
        olt_name  VARCHAR(128) NOT NULL PRIMARY KEY,
        marker    VARCHAR(256),
        synced_at DATETIME
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

    CREATE TABLE IF NOT EXISTS olt_profiles (
        olt_name   VARCHAR(128) NOT NULL,
        name       VARCHAR(128) NOT NULL,
        vlan       VARCHAR(16)  NOT NULL DEFAULT '',
        updated_at DATETIME     NOT NULL,
        PRIMARY KEY (olt_name, name)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

    CREATE TABLE IF NOT EXISTS address_book (
        sn         VARCHAR(64)  PRIMARY KEY,
        login      VARCHAR(128) NOT NULL DEFAULT '',
        address    TEXT         NOT NULL,
        updated_at DATETIME     NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

    CREATE INDEX IF NOT EXISTS idx_addr_login ON address_book(login);

    CREATE TABLE IF NOT EXISTS esb_cache (
        login       VARCHAR(128) PRIMARY KEY,
        sn          VARCHAR(64),
        result_json MEDIUMTEXT NOT NULL,
        cached_at   DATETIME NOT NULL,
        INDEX idx_esb_cache_sn (sn)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

    CREATE TABLE IF NOT EXISTS esb_cache_list (
        q          VARCHAR(256) PRIMARY KEY,
        list_json  MEDIUMTEXT   NOT NULL,
        cached_at  DATETIME     NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

    CREATE TABLE IF NOT EXISTS oxidized_node_names (
        oxd_name   VARCHAR(128) PRIMARY KEY,
        hostname   VARCHAR(128) NOT NULL DEFAULT '',
        ip         VARCHAR(64)  NOT NULL DEFAULT '',
        updated_at DATETIME     NOT NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

    CREATE TABLE IF NOT EXISTS uncfg_cache (
        olt_name  VARCHAR(128) NOT NULL,
        sn        VARCHAR(64)  NOT NULL,
        port      VARCHAR(64)  NOT NULL DEFAULT '',
        seen_at   DATETIME     NOT NULL,
        model     VARCHAR(64)  DEFAULT '',
        version   VARCHAR(64)  DEFAULT '',
        PRIMARY KEY (olt_name, sn)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

    CREATE INDEX IF NOT EXISTS idx_audit_ts     ON audit_log(timestamp);
    CREATE INDEX IF NOT EXISTS idx_audit_olt    ON audit_log(olt);
    CREATE INDEX IF NOT EXISTS idx_audit_user   ON audit_log(username);
    CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log(action);
    CREATE INDEX IF NOT EXISTS idx_reg_ts       ON registrations(timestamp);
    CREATE INDEX IF NOT EXISTS idx_reg_operator ON registrations(operator);
    CREATE INDEX IF NOT EXISTS idx_reg_olt_iface_ts ON registrations(olt, onu_iface, timestamp);
    CREATE INDEX IF NOT EXISTS idx_mig_sn       ON migrations(sn);
    CREATE INDEX IF NOT EXISTS idx_mig_ts       ON migrations(timestamp);
    CREATE INDEX IF NOT EXISTS idx_mig_src_olt  ON migrations(source_olt);
    CREATE INDEX IF NOT EXISTS idx_mig_tgt_olt  ON migrations(target_olt);
    CREATE INDEX IF NOT EXISTS idx_oxcache_iface ON oxidized_cache(onu_iface);

    CREATE TABLE IF NOT EXISTS olt_operation_journal (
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
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
'''


@contextmanager
def schema_init_lock(timeout: int = 30):
    """Serialize startup schema/migration work across processes without pool side effects."""
    from cluster_state import dist_lock
    with dist_lock('schema_init', ttl_sec=max(30, int(timeout) + 15), wait_sec=float(timeout)):
        if db_type() != 'mariadb':
            yield
            return
        conn = None
        locked = False
        try:
            conn = _connect_mariadb()
            with conn.cursor() as cur:
                cur.execute('SELECT GET_LOCK(%s, %s) AS ok', ('oltman_schema_init', int(timeout)))
                row = cur.fetchone()
                locked = bool(row and row.get('ok') == 1)
        except Exception as exc:
            log.debug('schema_init_lock mariadb fallback: %s', exc)
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
                conn = None
        try:
            yield
        finally:
            if conn is not None:
                try:
                    if locked:
                        with conn.cursor() as cur:
                            cur.execute('SELECT RELEASE_LOCK(%s)', ('oltman_schema_init',))
                except Exception:
                    pass
                try:
                    conn.close()
                except Exception:
                    pass


def init_db() -> None:
    t = db_type()
    try:
        if t == 'mariadb':
            conn = _connect_mariadb()
            try:
                with conn.cursor() as cur:
                    for stmt in _SCHEMA_MARIADB.strip().split(';'):
                        s = stmt.strip()
                        if s:
                            cur.execute(s)
                from olt_service.signal_monitor import ensure_signal_tables_on_conn
                ensure_signal_tables_on_conn(conn, t)
                conn.commit()
            finally:
                conn.close()
        else:
            conn = _connect_sqlite()
            try:
                conn.executescript(_SCHEMA_SQLITE)
                from olt_service.signal_monitor import ensure_signal_tables_on_conn
                ensure_signal_tables_on_conn(conn, t)
                conn.commit()
            finally:
                conn.close()
        log.info(f'DB init OK ({t})')
    except Exception as e:
        log.error(f'DB init failed ({t}): {e}')
        raise


def migrate_db() -> None:
    """
    Idempotent migrations for both SQLite and MariaDB. Called at every startup.
    1. Add missing columns to existing tables
    2. Import settings.json → app_settings if table is empty  (SQLite only)
    3. Import users.json   → app_users   if table is empty    (SQLite only)
    """
    if db_type() == 'mariadb':
        conn = None
        try:
            conn = _connect_mariadb()
            with conn.cursor() as cur:
                # Add missing columns to registrations
                cur.execute("SHOW COLUMNS FROM registrations")
                cols = {r['Field'] for r in cur.fetchall()}
                for col, defn in [
                    ('signal_rx',   'FLOAT DEFAULT NULL'),
                    ('signal_tx',   'FLOAT DEFAULT NULL'),
                    ('description', "VARCHAR(256) DEFAULT ''"),
                ]:
                    if col not in cols:
                        cur.execute(f'ALTER TABLE registrations ADD COLUMN {col} {defn}')
                        log.info(f'migrate_db (mariadb): added registrations.{col}')
                # esb_cache
                cur.execute("SHOW TABLES LIKE 'esb_cache'")
                if not cur.fetchone():
                    cur.execute('''CREATE TABLE IF NOT EXISTS esb_cache (
                        login       VARCHAR(128) PRIMARY KEY,
                        sn          VARCHAR(64),
                        result_json MEDIUMTEXT NOT NULL,
                        cached_at   DATETIME NOT NULL,
                        INDEX idx_esb_cache_sn (sn)
                    ) CHARACTER SET utf8mb4''')
                    log.info('migrate_db (mariadb): created esb_cache')
                else:
                    cur.execute("SHOW COLUMNS FROM esb_cache LIKE 'login'")
                    if not cur.fetchone():
                        cur.execute('DROP TABLE esb_cache')
                        cur.execute('''CREATE TABLE esb_cache (
                            login       VARCHAR(128) PRIMARY KEY,
                            sn          VARCHAR(64),
                            result_json MEDIUMTEXT NOT NULL,
                            cached_at   DATETIME NOT NULL,
                            INDEX idx_esb_cache_sn (sn)
                        ) CHARACTER SET utf8mb4''')
                        log.info('migrate_db (mariadb): recreated esb_cache (schema upgrade)')
                # Ensure tables added after initial schema exist
                for create_stmt in [
                    '''CREATE TABLE IF NOT EXISTS olt_profiles (
                        olt_name   VARCHAR(128) NOT NULL,
                        name       VARCHAR(128) NOT NULL,
                        vlan       VARCHAR(16)  NOT NULL DEFAULT '',
                        updated_at DATETIME     NOT NULL,
                        PRIMARY KEY (olt_name, name)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4''',
                    '''CREATE TABLE IF NOT EXISTS address_book (
                        sn         VARCHAR(64)  PRIMARY KEY,
                        login      VARCHAR(128) NOT NULL DEFAULT '',
                        address    TEXT         NOT NULL,
                        updated_at DATETIME     NOT NULL
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4''',
                    '''CREATE TABLE IF NOT EXISTS esb_cache_list (
                        q          VARCHAR(256) PRIMARY KEY,
                        list_json  MEDIUMTEXT   NOT NULL,
                        cached_at  DATETIME     NOT NULL
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4''',
                    '''CREATE TABLE IF NOT EXISTS oxidized_node_names (
                        oxd_name   VARCHAR(128) PRIMARY KEY,
                        hostname   VARCHAR(128) NOT NULL DEFAULT '',
                        ip         VARCHAR(64)  NOT NULL DEFAULT '',
                        updated_at DATETIME     NOT NULL
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4''',
                    '''CREATE TABLE IF NOT EXISTS uncfg_cache (
                        olt_name  VARCHAR(128) NOT NULL,
                        sn        VARCHAR(64)  NOT NULL,
                        port      VARCHAR(64)  NOT NULL DEFAULT '',
                        seen_at   DATETIME     NOT NULL,
                        model     VARCHAR(64)  DEFAULT '',
                        version   VARCHAR(64)  DEFAULT '',
                        PRIMARY KEY (olt_name, sn)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4''',
                ]:
                    try:
                        cur.execute(create_stmt)
                    except Exception:
                        pass  # table already exists
                # Durable RPC write journal (safe to create on existing installations).
                cur.execute("""CREATE TABLE IF NOT EXISTS olt_operation_journal (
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
                    INDEX idx_olt_op_state (state), INDEX idx_olt_op_olt (olt)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
                # Add prefs column to app_users if missing
                cur.execute("SHOW COLUMNS FROM app_users LIKE 'prefs'")
                if not cur.fetchone():
                    cur.execute("ALTER TABLE app_users ADD COLUMN prefs TEXT NOT NULL DEFAULT '{}'")
                    log.info('migrate_db (mariadb): added app_users.prefs')
                # Ensure indexes
                for idx_stmt in [
                    'CREATE INDEX IF NOT EXISTS idx_addr_login ON address_book(login)',
                    'CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_log(username)',
                    'CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log(action)',
                    'CREATE INDEX IF NOT EXISTS idx_reg_ts ON registrations(timestamp)',
                    'CREATE INDEX IF NOT EXISTS idx_reg_operator ON registrations(operator)',
                    'CREATE INDEX IF NOT EXISTS idx_reg_olt_iface_ts ON registrations(olt, onu_iface, timestamp)',
                    'CREATE INDEX IF NOT EXISTS idx_mig_sn ON migrations(sn)',
                    'CREATE INDEX IF NOT EXISTS idx_mig_ts ON migrations(timestamp)',
                    'CREATE INDEX IF NOT EXISTS idx_mig_src_olt ON migrations(source_olt)',
                    'CREATE INDEX IF NOT EXISTS idx_mig_tgt_olt ON migrations(target_olt)',
                    'CREATE INDEX IF NOT EXISTS idx_oxcache_iface ON oxidized_cache(onu_iface)',
                ]:
                    try:
                        cur.execute(idx_stmt)
                    except Exception:
                        pass  # index already exists
            conn.commit()
        except Exception as e:
            log.warning(f'MariaDB migration warning: {e}')
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        return

    conn = None
    try:
        conn = _connect_sqlite()

        # ── 1. Ensure new tables exist (for DBs created before this version) ──
        conn.executescript('''
            CREATE TABLE IF NOT EXISTS app_settings (
                key   TEXT PRIMARY KEY,
                value TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS app_users (
                username TEXT PRIMARY KEY,
                password TEXT NOT NULL,
                role     TEXT NOT NULL DEFAULT 'user'
            );
            CREATE TABLE IF NOT EXISTS audit_log (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                username  TEXT NOT NULL DEFAULT '',
                action    TEXT NOT NULL DEFAULT '',
                olt       TEXT NOT NULL DEFAULT '',
                detail    TEXT DEFAULT '',
                result    TEXT DEFAULT 'ok'
            );
            CREATE INDEX IF NOT EXISTS idx_audit_ts  ON audit_log(timestamp);
            CREATE INDEX IF NOT EXISTS idx_audit_olt ON audit_log(olt);
            CREATE TABLE IF NOT EXISTS registrations (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp   TEXT NOT NULL,
                sn          TEXT NOT NULL,
                olt         TEXT NOT NULL,
                onu_iface   TEXT NOT NULL,
                onu_type    TEXT DEFAULT '',
                vlan        TEXT DEFAULT '',
                operator    TEXT DEFAULT '',
                description TEXT DEFAULT '',
                signal_rx   REAL DEFAULT NULL,
                signal_tx   REAL DEFAULT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_reg_sn  ON registrations(sn);
            CREATE INDEX IF NOT EXISTS idx_reg_olt ON registrations(olt);
            CREATE TABLE IF NOT EXISTS oxidized_cache (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                olt_name   TEXT NOT NULL,
                olt_ip     TEXT NOT NULL DEFAULT '',
                onu_iface  TEXT NOT NULL,
                sn         TEXT NOT NULL,
                onu_type   TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_oxcache_sn
                ON oxidized_cache(sn);
            CREATE INDEX IF NOT EXISTS idx_oxcache_olt
                ON oxidized_cache(olt_name);
            CREATE TABLE IF NOT EXISTS oxidized_sync (
                olt_name  TEXT PRIMARY KEY,
                marker    TEXT NOT NULL DEFAULT '',
                synced_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS uncfg_cache (
                olt_name  TEXT NOT NULL,
                sn        TEXT NOT NULL,
                port      TEXT NOT NULL DEFAULT '',
                seen_at   TEXT NOT NULL,
                PRIMARY KEY (olt_name, sn)
            );
            CREATE TABLE IF NOT EXISTS olt_operation_journal (
                operation_id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL,
                operation_type TEXT NOT NULL, state TEXT NOT NULL,
                olt TEXT NOT NULL DEFAULT '', target TEXT NOT NULL DEFAULT '',
                actor TEXT NOT NULL DEFAULT '', result_json TEXT,
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_olt_op_state ON olt_operation_journal(state);
            CREATE INDEX IF NOT EXISTS idx_olt_op_olt ON olt_operation_journal(olt);
        ''')

        # ── 2. Add missing columns ────────────────────────────────────────────
        reg_cols = {r[1] for r in conn.execute('PRAGMA table_info(registrations)')}
        for col, defn in [
            ('signal_rx',   'REAL DEFAULT NULL'),
            ('signal_tx',   'REAL DEFAULT NULL'),
            ('description', 'TEXT DEFAULT ""'),
        ]:
            if col not in reg_cols:
                conn.execute(f'ALTER TABLE registrations ADD COLUMN {col} {defn}')
                log.info(f'migrate_db: added registrations.{col}')

        conn.commit()

        # ── 2b. Add prefs column to app_users if missing ─────────────────────
        user_cols = {r[1] for r in conn.execute('PRAGMA table_info(app_users)')}
        if 'prefs' not in user_cols:
            conn.execute("ALTER TABLE app_users ADD COLUMN prefs TEXT NOT NULL DEFAULT '{}'")
            log.info('migrate_db: added app_users.prefs')

        # ── 2c. Add model/version to uncfg_cache if missing ──────────────────
        uncfg_cols = {r[1] for r in conn.execute('PRAGMA table_info(uncfg_cache)')}
        for col, defn in [('model', "TEXT DEFAULT ''"), ('version', "TEXT DEFAULT ''")]:
            if col not in uncfg_cols:
                conn.execute(f'ALTER TABLE uncfg_cache ADD COLUMN {col} {defn}')
                log.info(f'migrate_db: added uncfg_cache.{col}')
        conn.commit()

        # ── 2d. Create olt_profiles if missing, remove raw if exists ─────────
        conn.execute('''
            CREATE TABLE IF NOT EXISTS olt_profiles (
                olt_name   TEXT NOT NULL,
                name       TEXT NOT NULL,
                vlan       TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (olt_name, name)
            )''')
        prof_cols = {r[1] for r in conn.execute('PRAGMA table_info(olt_profiles)')}
        if 'raw' in prof_cols:
            try:
                conn.execute('ALTER TABLE olt_profiles DROP COLUMN raw')
                log.info('migrate_db: dropped olt_profiles.raw')
            except Exception:
                # SQLite < 3.35 — recreate without raw
                conn.execute('ALTER TABLE olt_profiles RENAME TO olt_profiles_old')
                conn.execute('''CREATE TABLE olt_profiles (
                    olt_name TEXT NOT NULL, name TEXT NOT NULL,
                    vlan TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
                    PRIMARY KEY (olt_name, name))''')
                conn.execute('INSERT INTO olt_profiles SELECT olt_name,name,vlan,updated_at FROM olt_profiles_old')
                conn.execute('DROP TABLE olt_profiles_old')
                log.info('migrate_db: recreated olt_profiles without raw')
        conn.commit()

        # ── 2g. oxidized_node_names ──────────────────────────────────────────
        conn.execute('''CREATE TABLE IF NOT EXISTS oxidized_node_names (
            oxd_name   TEXT PRIMARY KEY,
            hostname   TEXT NOT NULL DEFAULT '',
            ip         TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL
        )''')
        conn.commit()
        # ── 2e. Create address_book if missing ───────────────────────────────
        conn.execute('''
            CREATE TABLE IF NOT EXISTS address_book (
                sn         TEXT PRIMARY KEY,
                login      TEXT NOT NULL DEFAULT '',
                address    TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )''')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_addr_login ON address_book(login)')
        conn.commit()

        # ── 2h. esb_cache — recreate if schema is outdated (old schema had q as PK)
        esb_cols = {r[1] for r in conn.execute('PRAGMA table_info(esb_cache)')}
        if esb_cols and 'login' not in esb_cols:
            conn.execute('DROP TABLE esb_cache')
            log.info('migrate_db: dropped old esb_cache (schema upgrade)')
        conn.execute('''CREATE TABLE IF NOT EXISTS esb_cache (
            login      TEXT PRIMARY KEY,
            sn         TEXT,
            result_json TEXT NOT NULL,
            cached_at  TEXT NOT NULL
        )''')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_esb_cache_sn ON esb_cache(sn)')
        conn.execute('''CREATE TABLE IF NOT EXISTS esb_cache_list (
            q          TEXT PRIMARY KEY,
            list_json  TEXT NOT NULL,
            cached_at  TEXT NOT NULL
        )''')
        conn.commit()

        # ── 2i. Add missing performance indexes ──────────────────────────────
        conn.execute('CREATE INDEX IF NOT EXISTS idx_audit_user   ON audit_log(username)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_audit_action ON audit_log(action)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_reg_ts       ON registrations(timestamp)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_reg_operator ON registrations(operator)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_reg_olt_iface_ts ON registrations(olt, onu_iface, timestamp)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_mig_sn       ON migrations(sn)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_mig_ts       ON migrations(timestamp)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_mig_src_olt  ON migrations(source_olt)')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_mig_tgt_olt  ON migrations(target_olt)')
        conn.commit()

        # ── 3. Import settings.json → app_settings ────────────────────────────
        n_settings = conn.execute(
            "SELECT COUNT(*) FROM app_settings WHERE key NOT IN ('_enc_key', '_enc_key_sha256', '_secret_key')"
        ).fetchone()[0]

        if n_settings == 0:
            from config import SETTINGS_FILE
            if os.path.exists(SETTINGS_FILE):
                with open(SETTINGS_FILE, encoding='utf-8') as f:
                    raw = json.load(f)
                for internal in ('db', '_enc_key', '_enc_key_sha256'):
                    raw.pop(internal, None)
                from crypto import CryptoUnavailable, encrypt_settings
                try:
                    stored = encrypt_settings(raw, strict=True)
                except CryptoUnavailable as exc:
                    log.warning('migrate_db: settings import deferred: %s', exc)
                else:
                    conn.execute(
                        "INSERT INTO app_settings (key, value) VALUES ('main', ?)",
                        (json.dumps(stored, ensure_ascii=False),)
                    )
                    conn.commit()
                    log.info(f'migrate_db: imported settings from {SETTINGS_FILE}')
            else:
                log.info('migrate_db: no settings.json found, starting fresh')

        # ── 4. Import users.json → app_users ─────────────────────────────────
        n_users = conn.execute('SELECT COUNT(*) FROM app_users').fetchone()[0]

        if n_users == 0:
            from config import USERS_FILE
            if os.path.exists(USERS_FILE):
                with open(USERS_FILE, encoding='utf-8') as f:
                    users = json.load(f)
                for username, u in users.items():
                    conn.execute(
                        'INSERT OR IGNORE INTO app_users (username, password, role) '
                        'VALUES (?, ?, ?)',
                        (username, u['password'], u.get('role', 'user'))
                    )
                conn.commit()
                log.info(f'migrate_db: imported {len(users)} users from {USERS_FILE}')

        log.info('DB migrations OK')
    except Exception as e:
        log.warning(f'DB migration warning: {e}')
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


def test_db_connection() -> tuple[bool, str]:
    t = db_type()
    conn = None
    try:
        conn = get_db()
        if t == 'mariadb':
            with conn.cursor() as cur:
                cur.execute('SELECT 1')
        else:
            conn.execute('SELECT 1')
        return True, f'{t} connection OK'
    except Exception:
        return False, 'Connection failed'
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass


# ─── SETTINGS (key/value in app_settings table) ───────────────────────────────
# Each setting is a separate row: key=name, value=JSON-encoded value.
# Complex objects (olts, bras, olt_credentials) stored as JSON arrays/dicts.
# Simple scalars stored as JSON too (ensures consistent round-trip).

def _deep_merge(base: dict, override: dict) -> dict:
    result = dict(base)
    for k, v in override.items():
        if k in result and isinstance(result[k], dict) and isinstance(v, dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result


# In-process settings cache — avoids DB hit on every request
import threading as _threading
_settings_cache: dict | None = None
_settings_lock = _threading.RLock()
_settings_version = 0
_settings_epoch_seen: int | None = None


def _sync_settings_epoch() -> None:
    """Invalidate local settings cache if another process bumped the shared epoch."""
    global _settings_cache, _settings_version, _settings_epoch_seen
    from cluster_state import get_epoch
    remote = get_epoch('settings')
    if remote is not None and remote != _settings_epoch_seen:
        _settings_cache = None
        _settings_epoch_seen = remote
        _settings_version += 1


@contextmanager
def settings_write_lock():
    """Serialize read-modify-write settings updates across threads and workers."""
    from cluster_state import dist_lock
    with dist_lock('settings_write', ttl_sec=30, wait_sec=10.0), _settings_lock:
        yield


def _load_settings_from_db(status: dict | None = None) -> dict:
    """Load settings from key/value rows. Migrates from legacy 'main' blob if needed."""
    raw = {}
    db_ok = False
    try:
        with db_conn() as conn:
            rows = fetchall(conn, "SELECT `key`, `value` FROM app_settings")
        db_ok = True
        if rows:
            # Check if still in legacy format (single 'main' key, ignoring internal keys)
            keys = {r['key'] for r in rows} - {'_enc_key', '_enc_key_sha256', '_secret_key'}
            if keys == {'main'}:
                # Migrate from blob to key/value
                blob_row = next(r for r in rows if r['key'] == 'main')
                blob = json.loads(blob_row['value'])
                raw = blob
                log.info('settings: migrating from legacy blob to key/value format')
                _save_settings_kv(raw)  # write out as key/value
            else:
                # Normal key/value format
                for r in rows:
                    if r['key'] == 'main':
                        continue  # skip legacy blob if mixed
                    if r['key'] in ('_enc_key', '_enc_key_sha256'):
                        continue  # skip encryption key / rotation marker
                    try:
                        raw[r['key']] = json.loads(r['value'] or '{}')
                    except Exception:
                        raw[r['key']] = r['value'] or ''
    except Exception as e:
        log.warning(f'load_settings DB error: {e}')
    if status is not None:
        status['db_ok'] = db_ok

    if not raw:
        try:
            from config import SETTINGS_FILE
            if os.path.exists(SETTINGS_FILE):
                with open(SETTINGS_FILE, encoding='utf-8') as f:
                    raw = json.load(f)
        except Exception:
            pass

    merged = _deep_merge(DEFAULT_SETTINGS, raw)
    merged.pop('db', None)

    # Decrypt sensitive fields before returning
    try:
        from crypto import decrypt_settings
        merged = decrypt_settings(merged)
    except Exception as e:
        log.debug(f'settings decrypt skipped: {e}')

    return merged


def _save_settings_kv(s: dict) -> None:
    """Write settings as individual key/value rows (encrypts sensitive fields)."""
    # Encrypt sensitive fields before storing. Fail-closed: при недоступном шифровании
    # CryptoUnavailable прерывает сохранение, пароли не пишутся открытым текстом.
    from crypto import encrypt_settings
    s = encrypt_settings(s, strict=True)

    with db_conn() as conn:
        # Remove legacy blob if exists
        execute(conn, "DELETE FROM app_settings WHERE `key`='main'")
        sql = upsert_sql('app_settings', ['key', 'value'], 'key')
        for key, val in s.items():
            if key in ('db', 'main', '_enc_key', '_enc_key_sha256'):
                continue
            encoded = json.dumps(val, ensure_ascii=False)
            execute(conn, sql, (key, encoded))


def load_settings_with_version() -> tuple[dict, int]:
    """Return a settings snapshot and the version captured under the same lock."""
    global _settings_cache, _settings_version, _settings_epoch_seen
    with _settings_lock:
        _sync_settings_epoch()
        if _settings_cache is None:
            st: dict = {}
            snapshot = _load_settings_from_db(status=st)
            if not st.get('db_ok'):
                # Не закрепляем DEFAULT_SETTINGS в кэше при сбое БД: следующий вызов перечитает БД.
                version = -1  # A fallback snapshot must never populate dependent caches.
            else:
                _settings_cache = snapshot
                _settings_version += 1
                version = _settings_version
        else:
            snapshot = _settings_cache
            version = _settings_version
    return copy.deepcopy(snapshot), version


def settings_version() -> int:
    """Return the current settings-cache generation."""
    with _settings_lock:
        _sync_settings_epoch()
        return _settings_version


def load_settings() -> dict:
    return load_settings_with_version()[0]


def invalidate_settings_cache() -> None:
    global _settings_cache, _settings_version
    with _settings_lock:
        _settings_cache = None
        _settings_version += 1


def save_settings(s: dict) -> None:
    global _settings_cache, _settings_version, _settings_epoch_seen
    s.pop('db', None)
    with _settings_lock:
        _save_settings_kv(s)
        _settings_cache = json.loads(json.dumps(s))  # deep copy
        _settings_version += 1
        from cluster_state import bump_epoch
        epoch = bump_epoch('settings')
        if epoch is not None:
            _settings_epoch_seen = epoch


def save_setting_key(key: str, value) -> None:
    """Атомарно обновить один ключ настроек, не затрагивая остальные ключи."""
    global _settings_version, _settings_epoch_seen
    if key in ('db', 'main', '_enc_key', '_enc_key_sha256'):
        raise ValueError(f'Forbidden setting key: {key!r}')
    from crypto import encrypt_settings
    stored_val = encrypt_settings({key: value}, strict=True)[key]
    encoded = json.dumps(stored_val, ensure_ascii=False)
    with _settings_lock:
        with db_conn() as conn:
            execute(conn, upsert_sql('app_settings', ['key', 'value'], 'key'),
                    (key, encoded))
        if _settings_cache is not None:
            _settings_cache[key] = copy.deepcopy(value)
        _settings_version += 1
        from cluster_state import bump_epoch
        epoch = bump_epoch('settings')
        if epoch is not None:
            _settings_epoch_seen = epoch


# ─── USERS (stored in app_users table) ───────────────────────────────────────

_USERS_TTL = 3.0           # сек; load_users() вызывается на каждый запрос (проверка сессии)
_users_cache: tuple[float, dict] | None = None
_users_epoch_seen: int | None = None
_users_cache_lock = _threading.Lock()
_user_cache: dict[str, tuple[float, dict]] = {}
_users_generation = 0


def _invalidate_users_cache() -> None:
    global _users_cache, _users_generation
    with _users_cache_lock:
        _users_generation += 1
        _users_cache = None
        _user_cache.clear()


def _bump_users_epoch() -> None:
    global _users_epoch_seen
    from cluster_state import bump_epoch
    epoch = bump_epoch('users')
    if epoch is not None:
        with _users_cache_lock:
            _users_epoch_seen = epoch


def load_users(*, username: str | None = None) -> dict:
    """Optionally fetch just one user. Missing user maps to None, DB failure returns {}."""
    global _users_cache, _users_epoch_seen
    now = _time.monotonic()
    from cluster_state import get_epoch
    remote = get_epoch('users')
    with _users_cache_lock:
        if remote is not None and remote != _users_epoch_seen:
            _users_cache = None
            _user_cache.clear()
            _users_epoch_seen = remote
        generation = _users_generation
        cached = _users_cache
        if username is not None:
            single = _user_cache.get(username)
            if single and now - single[0] < _USERS_TTL:
                return {username: copy.deepcopy(single[1])}
    if cached and now - cached[0] < _USERS_TTL:
        return copy.deepcopy(cached[1] if username is None else {username: cached[1].get(username)})
    try:
        sql = 'SELECT username, password, role, prefs FROM app_users'
        with db_conn() as conn:
            rows = (fetchall(conn, sql) if username is None else
                    fetchall(conn, sql + ' WHERE username=?', (username,)))
        users = {r['username']: {
            'password': r['password'], 'role': r['role'],
            'prefs': json.loads(r.get('prefs') or '{}')
        } for r in rows}
        # Preserve case-sensitive account lookup even with MariaDB's default collation.
        if username is not None and username not in users:
            return {username: None}
        with _users_cache_lock:
            if generation == _users_generation and remote == _users_epoch_seen:
                if username is None:
                    _users_cache = (now, copy.deepcopy(users))
                    _user_cache.clear()
                else:
                    _user_cache[username] = (now, copy.deepcopy(users[username]))
        return users
    except Exception as e:
        log.error(f'load_users DB error: {e}')
        return {}


def update_user(action: str, target: str, *, role: str, password: str) -> None:
    """Check admin count and change just the requested row in one transaction."""
    with db_conn() as conn:
        mariadb = db_type() == 'mariadb'
        if not mariadb:
            execute(conn, 'BEGIN IMMEDIATE')
        if action == 'add':
            # Let the unique key serialize concurrent inserts, including MariaDB collations.
            if mariadb:
                from pymysql.err import IntegrityError
            else:
                IntegrityError = sqlite3.IntegrityError
            try:
                execute(conn, 'INSERT INTO app_users (username,password,role,prefs) VALUES (?,?,?,?)',
                        (target, password, role, '{}'))
            except IntegrityError as exc:
                if mariadb and exc.args[0] != 1062:
                    raise
                raise ValueError('Пользователь уже существует') from exc
        else:
            sql = 'SELECT username, role FROM app_users WHERE username=?'
            if action in ('delete', 'change_role'):
                sql += " OR role='admin' ORDER BY username"
            rows = fetchall(conn, sql + (' FOR UPDATE' if mariadb else ''), (target,))
            roles = {row['username']: row['role'] for row in rows}
            if target not in roles:
                raise KeyError(target)
            if action == 'change_password':
                execute(conn, 'UPDATE app_users SET password=? WHERE username=?', (password, target))
            elif action in ('change_role', 'delete'):
                if (action == 'delete' or role != 'admin') and roles[target] == 'admin':
                    if sum(r == 'admin' for r in roles.values()) <= 1:
                        raise ValueError('Нельзя удалить последнего администратора или снять его роль')
                if action == 'delete':
                    execute(conn, 'DELETE FROM app_users WHERE username=?', (target,))
                else:
                    execute(conn, 'UPDATE app_users SET role=? WHERE username=?', (role, target))
            else:
                raise ValueError('Неизвестное действие')
    _invalidate_users_cache()
    _bump_users_epoch()


def get_user_pref(username: str, key: str, default=None):
    """Get a single user preference from DB."""
    try:
        with db_conn() as conn:
            row = fetchone(conn, 'SELECT prefs FROM app_users WHERE username=?', (username,))
        if row:
            return json.loads(row.get('prefs') or '{}').get(key, default)
    except Exception as e:
        log.warning(f'get_user_pref error: {e}')
    return default


def set_user_pref(username: str, key: str, value) -> None:
    """Update a single user preference in DB (atomic read-modify-write)."""
    try:
        with db_conn() as conn:
            row = fetchone(conn, 'SELECT prefs FROM app_users WHERE username=?', (username,))
            prefs = json.loads((row or {}).get('prefs') or '{}')
            prefs[key] = value
            execute(conn,
                'UPDATE app_users SET prefs=? WHERE username=?',
                (json.dumps(prefs, ensure_ascii=False), username))
        _invalidate_users_cache()
        _bump_users_epoch()
    except Exception as e:
        log.warning(f'set_user_pref error: {e}')


def ensure_default_users() -> None:
    """Bootstrap only an empty database, with an explicitly configured password."""
    try:
        with db_conn() as conn:
            n = fetchone(conn, 'SELECT COUNT(*) AS n FROM app_users')['n']
            if n:
                return
            password = os.environ.get('OLT_INITIAL_ADMIN_PASSWORD', '')
            if len(password) < 12 or password.lower() == 'admin' or len(password) > 1024:
                log.error('Empty user database: set OLT_INITIAL_ADMIN_PASSWORD (12–1024 characters) and restart')
                return
            sql = ('INSERT IGNORE' if db_type() == 'mariadb' else 'INSERT OR IGNORE')
            execute(conn, sql + ' INTO app_users (username, password, role, prefs) VALUES (?,?,?,?)',
                    ('admin', generate_password_hash(password), 'admin', '{}'))
        _invalidate_users_cache()
        _bump_users_epoch()
    except Exception as e:
        log.warning(f'ensure_default_users: {e}')
