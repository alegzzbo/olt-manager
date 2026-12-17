#!/usr/bin/env python3
"""Transactional Fernet key rotation for OLT Manager MariaDB settings.

This tool intentionally uses PyMySQL directly instead of the application's
connection pool. It must be run during a maintenance window with all settings
writers stopped.

Commands:
  inspect   Read-only inventory.
  dry-run   Read-only full decrypt/re-encrypt verification.
  apply     Rotate Fernet + Flask signing keys.
  recover   Restore the DB rows and .env captured in a recovery journal.
"""
from __future__ import annotations

import argparse
import base64
import copy
import gzip
import hashlib
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

try:
    from cryptography.fernet import Fernet, InvalidToken
except ImportError:
    Fernet = None  # type: ignore[assignment]
    InvalidToken = Exception  # type: ignore[assignment,misc]

PREFIX = "enc:"
DB_KEY_MARKER_KEY = "_enc_key_sha256"
DEFAULT_ENV = "/opt/olt-man/.env"
DEFAULT_BACKUP = "/var/backups/olt-man/database/pre-key-rotation.sql.gz"
DEFAULT_RECOVERY_DIR = "/etc/olt-man/recovery"


def _require_fernet():
    if Fernet is None:
        raise RotationError(
            "Missing dependency: cryptography. Run this command with the application virtualenv."
        )
    return Fernet


def key_fingerprint(key_text: str) -> str:
    return hashlib.sha256(key_text.encode("utf-8")).hexdigest()


def _db_marker_from_rows(rows: dict[str, str]) -> str:
    return str(rows.get(DB_KEY_MARKER_KEY) or rows.get("_enc_key") or "")


def _file_sha256(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()

# Deliberately fixed test-only paths and MariaDB identity.  These are not
# configurable from the command line: the isolated mode must never be pointed
# at an arbitrary database or production artifact.
DEFAULT_TEST_ENV = "/etc/olt-man/test-rotation.env"
DEFAULT_TEST_BACKUP = "/var/backups/olt-man/database/test-pre-key-rotation.sql.gz"
DEFAULT_TEST_RECOVERY_DIR = "/etc/olt-man/test-recovery"
TEST_DB_HOST = "127.0.0.1"
TEST_DB_PORT = 3306
TEST_DB_NAME = "olt_manager_restore_check"
TEST_DB_USER = "olt_rotation_test"
TEST_MODE_VARIABLE = "OLT_ROTATION_TEST_MODE"
TEST_MODE_GRANTS = 2
CRITICAL_ENV_KEYS = {
    "OLT_ENCRYPT_KEY", "OLT_SECRET", "OLT_DB_HOST", "OLT_DB_PORT",
    "OLT_DB_NAME", "OLT_DB_USER", "OLT_DB_PASSWORD", TEST_MODE_VARIABLE,
}
EXPECTED_SECRET_FIELDS = (
    ("olt_credentials", ("password",)),
    ("olts", ("password",)),
    ("bras", ("password",)),
    ("api_keys", ("key",)),
    ("zabbix", ("token", "api_token")),
    ("oxidized", ("token",)),
    ("esb", ("token", "url")),
    ("incidents", ("telegram_token", "vlogs_password")),
    ("<root>", ("_secret_key",)),
)


class RotationError(RuntimeError):
    pass


def parse_env(text: str) -> dict[str, str]:
    """Parse the simple KEY=VALUE format supported by envutil.load_dotenv."""
    result: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if key:
            result[key] = value
    return result


def update_env_text(text: str, updates: dict[str, str]) -> str:
    """Replace existing assignments while preserving comments and other lines."""
    pending = dict(updates)
    output: list[str] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        candidate = stripped[7:].lstrip() if stripped.startswith("export ") else stripped
        if "=" in candidate and not candidate.startswith("#"):
            key = candidate.split("=", 1)[0].strip()
            if key in pending:
                prefix = "export " if stripped.startswith("export ") else ""
                output.append(f"{prefix}{key}={pending.pop(key)}")
                continue
        output.append(raw)
    if pending:
        if output and output[-1] != "":
            output.append("")
        output.extend(f"{key}={value}" for key, value in pending.items())
    return "\n".join(output).rstrip("\n") + "\n"


def atomic_write(path: Path, data: bytes, mode: int = 0o600,
                 uid: int | None = None, gid: int | None = None) -> None:
    """Durably replace a file; callers must inspect the destination after errors."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temp = Path(temp_name)
    stream = None
    try:
        os.fchmod(fd, mode)
        if uid is not None and gid is not None:
            os.fchown(fd, uid, gid)
        stream = os.fdopen(fd, "wb")
        fd = -1
        with stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
        dir_fd = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except Exception:
        if fd >= 0:
            os.close(fd)
        temp.unlink(missing_ok=True)
        raise


def read_env(path: Path) -> tuple[bytes, dict[str, str]]:
    if path.is_symlink() or not path.is_file():
        raise RotationError(f"Environment file missing, non-regular, or symlink: {path}")
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise RotationError(".env is not valid UTF-8") from exc
    st = path.stat()
    mode = stat.S_IMODE(st.st_mode)
    if (mode & 0o007) or (mode & 0o020):
        raise RotationError(".env permissions are too broad; use 0600 or 0640 without group-write/world access")

    # Duplicate critical assignments are ambiguous: dotenv readers commonly
    # use last-value-wins while this tool's updater historically replaced the
    # first occurrence. Refuse before any key or DB operation.
    seen: set[str] = set()
    duplicates: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key = line.split("=", 1)[0].strip()
        if key in CRITICAL_ENV_KEYS:
            if key in seen:
                duplicates.add(key)
            seen.add(key)
    if duplicates:
        raise RotationError("Duplicate critical .env assignments: " + ", ".join(sorted(duplicates)))
    return raw, parse_env(text)

def validate_test_env_values(env: dict[str, str]) -> None:
    """Fail closed unless the test marker and all DB coordinates are exact."""
    expected = {
        TEST_MODE_VARIABLE: "1",
        "OLT_DB_HOST": TEST_DB_HOST,
        "OLT_DB_PORT": str(TEST_DB_PORT),
        "OLT_DB_NAME": TEST_DB_NAME,
        "OLT_DB_USER": TEST_DB_USER,
    }
    mismatches = [key for key, value in expected.items() if env.get(key) != value]
    if mismatches:
        raise RotationError(
            "Isolated test mode configuration mismatch: " + ", ".join(mismatches)
        )
    if not env.get("OLT_DB_PASSWORD"):
        raise RotationError("Isolated test DB password is missing")


def validate_test_env_file(path: Path, env: dict[str, str]) -> None:
    """The test environment must be the one fixed root-owned 0600 file."""
    if str(path) != DEFAULT_TEST_ENV or path.is_symlink() or not path.is_file():
        raise RotationError(f"Isolated mode requires the exact test env file: {DEFAULT_TEST_ENV}")
    st = path.stat()
    if st.st_uid != 0 or st.st_gid != 0 or stat.S_IMODE(st.st_mode) != 0o600:
        raise RotationError("Test .env must be root:root mode 0600")
    parent = path.parent
    pst = parent.stat()
    if parent.is_symlink() or pst.st_uid != 0 or pst.st_gid != 0 or stat.S_IMODE(pst.st_mode) != 0o700:
        raise RotationError("/etc/olt-man must be a real root:root directory mode 0700")
    validate_test_env_values(env)


def validate_test_recovery_dir(path: Path, create: bool = False) -> None:
    if str(path) != DEFAULT_TEST_RECOVERY_DIR:
        raise RotationError(f"Isolated mode requires recovery directory {DEFAULT_TEST_RECOVERY_DIR}")
    if create and not path.exists():
        path.mkdir(mode=0o700, parents=False)
    if path.is_symlink() or not path.is_dir():
        raise RotationError("Test recovery directory must be a real directory")
    st = path.stat()
    if st.st_uid != 0 or st.st_gid != 0 or stat.S_IMODE(st.st_mode) != 0o700:
        raise RotationError("Test recovery directory must be root:root mode 0700")


def validate_test_backup(path: Path) -> None:
    if str(path) != DEFAULT_TEST_BACKUP:
        raise RotationError(f"Isolated mode requires backup {DEFAULT_TEST_BACKUP}")
    if path.is_symlink() or not path.is_file():
        raise RotationError("Isolated test backup is missing or is a symlink")
    st = path.stat()
    if st.st_uid != 0 or st.st_gid != 0 or stat.S_IMODE(st.st_mode) != 0o600:
        raise RotationError("Isolated test backup must be root:root mode 0600")
    parent = path.parent
    pst = parent.stat()
    if parent.is_symlink() or pst.st_uid != 0 or pst.st_gid != 0 or (pst.st_mode & 0o022):
        raise RotationError("Test backup directory must be root-owned and not group/world writable")


def validate_test_journal(path: Path) -> None:
    if path.parent != Path(DEFAULT_TEST_RECOVERY_DIR):
        raise RotationError("Isolated recovery journal must be inside the test recovery directory")
    if path.is_symlink() or not path.is_file():
        raise RotationError("Isolated recovery journal is missing or is a symlink")


def db_config(env: dict[str, str]) -> dict[str, Any]:
    try:
        from pymysql.cursors import DictCursor
    except ImportError as exc:
        raise RotationError("PyMySQL is missing from this Python environment") from exc
    if env.get(TEST_MODE_VARIABLE) == "1":
        validate_test_env_values(env)
    required = ("OLT_DB_HOST", "OLT_DB_NAME", "OLT_DB_USER", "OLT_DB_PASSWORD")
    missing = [key for key in required if not env.get(key)]
    if missing:
        raise RotationError("Missing DB environment settings: " + ", ".join(missing))
    return {
        "host": env["OLT_DB_HOST"],
        "port": int(env.get("OLT_DB_PORT", "3306")),
        "database": env["OLT_DB_NAME"],
        "user": env["OLT_DB_USER"],
        "password": env["OLT_DB_PASSWORD"],
        "charset": "utf8mb4",
        "cursorclass": DictCursor,
        "autocommit": False,
        "connect_timeout": 10,
        "read_timeout": 30,
        "write_timeout": 30,
    }


def connect_db(env: dict[str, str]):
    conn = None
    try:
        import pymysql
        conn = pymysql.connect(**db_config(env))
        if env.get(TEST_MODE_VARIABLE) == "1":
            with conn.cursor() as cur:
                cur.execute("SELECT DATABASE() AS db_name, CURRENT_USER() AS db_user")
                identity = cur.fetchone()
                if identity["db_name"] != TEST_DB_NAME:
                    raise RotationError("Connected database is not the isolated test database")
                if identity["db_user"] != f"{TEST_DB_USER}@127.0.0.1":
                    raise RotationError("Connected MariaDB account is not the isolated test account")
                cur.execute("SHOW GRANTS FOR CURRENT_USER()")
                grants = [
                    " ".join(str(next(iter(row.values()))).lower().replace("`", "").split())
                    for row in cur.fetchall()
                ]
            if len(grants) != TEST_MODE_GRANTS:
                raise RotationError("Test DB account has unexpected additional grants")
            if not any(g.startswith("grant usage on *.* to ") for g in grants):
                raise RotationError("Test DB account has unexpected global privileges")
            expected_db_grant = (
                f"grant select, insert, update, delete on {TEST_DB_NAME}.* to "
            )
            if not any(g.startswith(expected_db_grant) for g in grants):
                raise RotationError("Test DB account lacks the exact restricted test-database grant")
            if any("*.*" in g and not g.startswith("grant usage on *.* to ") for g in grants):
                raise RotationError("Test DB account has a global privilege")
        return conn
    except RotationError:
        if conn is not None:
            conn.close()
        raise
    except Exception as exc:
        if conn is not None:
            conn.close()
        raise RotationError(f"MariaDB connection failed: {type(exc).__name__}") from exc


def load_settings_rows(conn, lock: bool = False) -> tuple[dict[str, Any], dict[str, str], bool]:
    suffix = " FOR UPDATE" if lock else ""
    with conn.cursor() as cur:
        cur.execute("SELECT `key`, `value` FROM app_settings" + suffix)
        rows = cur.fetchall()
    if not rows:
        raise RotationError("app_settings is empty")
    raw_rows = {str(row["key"]): str(row["value"] or "") for row in rows}
    if "main" in raw_rows and len(raw_rows) == 1:
        try:
            settings = json.loads(raw_rows["main"])
        except Exception as exc:
            raise RotationError("Legacy app_settings.main is invalid JSON") from exc
        if not isinstance(settings, dict):
            raise RotationError("Legacy app_settings.main must contain a JSON object")
        return settings, raw_rows, True

    settings: dict[str, Any] = {}
    for key, value in raw_rows.items():
        if key in ("_enc_key", "main"):
            continue
        try:
            settings[key] = json.loads(value or "{}")
        except Exception:
            settings[key] = value
    return settings, raw_rows, False


def secret_fields(settings: dict[str, Any]):
    """Exact field selection copied from crypto._secret_fields semantics."""
    def fields(container, names):
        if isinstance(container, dict):
            for name in names:
                if container.get(name):
                    yield container, name

    yield from fields(settings.get("olt_credentials"), ("password",))
    for collection in ("olts", "bras", "api_keys"):
        items = settings.get(collection)
        if isinstance(items, list):
            names = ("key",) if collection == "api_keys" else ("password",)
            for item in items:
                yield from fields(item, names)
    yield from fields(settings.get("zabbix"), ("token", "api_token"))
    yield from fields(settings.get("oxidized"), ("token",))
    yield from fields(settings.get("esb"), ("token", "url"))
    yield from fields(settings.get("incidents"), ("telegram_token", "vlogs_password"))
    yield from fields(settings, ("_secret_key",))


def transform_secrets(settings: dict[str, Any], old_key: bytes, new_key: bytes) -> tuple[dict[str, Any], int]:
    old_f = Fernet(old_key)
    new_f = Fernet(new_key)
    transformed = copy.deepcopy(settings)
    count = 0
    for container, field in list(secret_fields(transformed)):
        value = container[field]
        if not isinstance(value, str):
            raise RotationError(f"Secret field {field!r} is not a string")
        if value.startswith(PREFIX):
            try:
                plaintext = old_f.decrypt(value[len(PREFIX):].encode("ascii"))
            except (InvalidToken, ValueError, UnicodeEncodeError) as exc:
                raise RotationError(f"Cannot decrypt secret field {field!r} with current key") from exc
        else:
            # Plaintext is accepted only as migration input; output is always encrypted.
            plaintext = value.encode("utf-8")
        container[field] = PREFIX + new_f.encrypt(plaintext).decode("ascii")
        # Verify every output before any write.
        try:
            recovered = new_f.decrypt(container[field][len(PREFIX):].encode("ascii"))
        except InvalidToken as exc:
            raise RotationError(f"New ciphertext verification failed for {field!r}") from exc
        if recovered != plaintext:
            raise RotationError(f"Round-trip mismatch for secret field {field!r}")
        count += 1
    return transformed, count


def verify_new_secrets(settings: dict[str, Any], key: bytes) -> int:
    f = Fernet(key)
    count = 0
    for container, field in secret_fields(settings):
        value = container[field]
        if not isinstance(value, str) or not value.startswith(PREFIX):
            raise RotationError(f"Secret field {field!r} is not encrypted")
        try:
            f.decrypt(value[len(PREFIX):].encode("ascii"))
        except Exception as exc:
            raise RotationError(f"New key cannot decrypt field {field!r}") from exc
        count += 1
    return count


def verify_backup(path: Path, expected_database: str | None = None) -> int:
    if not path.is_file() or path.stat().st_size == 0:
        raise RotationError("MariaDB backup is missing or empty")
    count = 0
    footer = False
    dump_database = None
    try:
        with gzip.open(path, "rt", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                if line.startswith("CREATE TABLE"):
                    count += 1
                if line.startswith("-- Host:") and "Database:" in line:
                    dump_database = line.split("Database:", 1)[1].strip()
                if line.startswith("-- Dump completed on"):
                    footer = True
    except Exception as exc:
        raise RotationError("MariaDB backup gzip/stream validation failed") from exc
    if not footer:
        raise RotationError("MariaDB dump completion footer is missing")
    if count < 1:
        raise RotationError("No CREATE TABLE statements found in MariaDB dump")
    if expected_database is not None and dump_database != expected_database:
        raise RotationError(
            f"Backup database identity mismatch: expected {expected_database}, "
            f"found {dump_database or 'unknown'}"
        )
    return count


def verify_innodb(conn) -> int:
    with conn.cursor() as cur:
        cur.execute("""
            SELECT TABLE_NAME, ENGINE
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_TYPE = 'BASE TABLE'
        """)
        rows = cur.fetchall()
    non_innodb = [r["TABLE_NAME"] for r in rows if (r["ENGINE"] or "").upper() != "INNODB"]
    if non_innodb:
        raise RotationError("Non-InnoDB tables found: " + ", ".join(non_innodb))
    return len(rows)


def check_service_stopped() -> None:
    units = (
        "olt-man.service",
        "olt-connection.service",
        "olt-event-bridge.service",
        "olt-man-podman.service",
    )
    try:
        for unit in units:
            result = subprocess.run(
                ["systemctl", "show", "-p", "ActiveState", "--value", unit],
                check=False, capture_output=True, text=True,
            )
            state = (result.stdout or "").strip().lower()
            if state and state not in ("inactive", "failed"):
                raise RotationError(
                    f"{unit} is in state {state!r}; stop all settings writers first"
                )
    except FileNotFoundError as exc:
        raise RotationError("systemctl unavailable; refusing production apply") from exc
    # Also stop cron jobs, ad-hoc scripts, and any external settings writers.


def update_rows(conn, new_settings: dict[str, Any], old_raw: dict[str, str], legacy: bool,
                new_fernet: str) -> dict[str, str | None]:
    old_values: dict[str, str | None] = {}
    if legacy:
        old_values["main"] = old_raw.get("main")
        payload = json.dumps(new_settings, ensure_ascii=False, separators=(",", ":"))
        with conn.cursor() as cur:
            cur.execute("UPDATE app_settings SET `value`=%s WHERE `key`='main'", (payload,))
            if cur.rowcount != 1:
                raise RotationError("Failed to update legacy main settings row")
    else:
        changed = []
        # Compare top-level values with their decoded DB representation.
        for key, value in new_settings.items():
            old_serialized = old_raw.get(key)
            if old_serialized is None:
                # A new _secret_key may need a new key/value row.
                changed.append(key)
                old_values[key] = None
                continue
            try:
                old_value = json.loads(old_serialized or "{}")
            except Exception:
                old_value = old_serialized
            if old_value != value:
                changed.append(key)
                old_values[key] = old_serialized

        with conn.cursor() as cur:
            for key in changed:
                encoded = json.dumps(new_settings[key], ensure_ascii=False, separators=(",", ":"))
                cur.execute(
                    "INSERT INTO app_settings (`key`,`value`) VALUES (%s,%s) "
                    "ON DUPLICATE KEY UPDATE `value`=VALUES(`value`)",
                    (key, encoded),
                )

    # Never store the live production Fernet key in MariaDB app_settings._enc_key.
    # Record only its non-reversible SHA-256 fingerprint for state classification
    # and remove any legacy plaintext _enc_key row (preserving both in old_values for rollback).
    old_values["_enc_key"] = old_raw.get("_enc_key")
    old_values[DB_KEY_MARKER_KEY] = old_raw.get(DB_KEY_MARKER_KEY)
    marker = key_fingerprint(new_fernet)
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO app_settings (`key`,`value`) VALUES (%s,%s) "
            "ON DUPLICATE KEY UPDATE `value`=VALUES(`value`)",
            (DB_KEY_MARKER_KEY, marker),
        )
        if "_enc_key" in old_raw:
            cur.execute("DELETE FROM app_settings WHERE `key`='_enc_key'")
    return old_values


def restore_rows(conn, old_values: dict[str, str | None]) -> None:
    with conn.cursor() as cur:
        for key, value in old_values.items():
            if value is None:
                cur.execute("DELETE FROM app_settings WHERE `key`=%s", (key,))
            else:
                cur.execute(
                    "INSERT INTO app_settings (`key`,`value`) VALUES (%s,%s) "
                    "ON DUPLICATE KEY UPDATE `value`=VALUES(`value`)",
                    (key, value),
                )


def write_journal(path: Path, payload: dict[str, Any]) -> None:
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    atomic_write(path, encoded, 0o600)


def load_journal(path: Path) -> dict[str, Any]:
    if path.is_symlink() or not path.is_file() or path.stat().st_uid != 0:
        raise RotationError("Recovery journal missing, symlinked, or not root-owned")
    if stat.S_IMODE(path.stat().st_mode) != 0o600:
        raise RotationError("Recovery journal must have mode 0600")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RotationError("Recovery journal is invalid") from exc


def read_db_enc_key(env: dict[str, str]) -> str:
    conn = connect_db(env)
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT `key`, `value` FROM app_settings WHERE `key` IN ('_enc_key', %s)",
                (DB_KEY_MARKER_KEY,),
            )
            rows = {str(r["key"]): str(r["value"]) for r in cur.fetchall() if r.get("value")}
        return _db_marker_from_rows(rows)
    finally:
        conn.close()


def verify_restored_state(env: dict[str, str], old_rows: dict[str, str | None],
                          old_key_text: str, old_db_key_text: str) -> None:
    conn = connect_db(env)
    try:
        settings, rows, _legacy = load_settings_rows(conn)
        if _db_marker_from_rows(rows) != old_db_key_text:
            raise RotationError("Restored MariaDB key marker does not match its previous state")
        count = verify_new_secrets(settings, old_key_text.encode("ascii"))
        if count == 0:
            raise RotationError("Restored settings contain no verifiable encrypted secrets")
    finally:
        conn.close()


def mark_journal(path: Path | None, journal: dict[str, Any] | None,
                 status: str, **extra: Any) -> None:
    if path is None or journal is None:
        return
    journal["status"] = status
    journal["updated_at"] = int(time.time())
    journal.update(extra)
    write_journal(path, journal)



def classify_recovery_state(current_env_key: str, db_key: str,
                            old_env_key: str, old_db_key: str) -> str:
    """Classify only the states allowed by the write ordering."""
    if current_env_key == old_env_key and db_key == old_db_key:
        return "old"
    if current_env_key and current_env_key != old_env_key and db_key == old_db_key:
        return "env_new_db_old"
    if (current_env_key and current_env_key != old_env_key
            and db_key in (current_env_key, key_fingerprint(current_env_key))):
        return "new"
    raise RotationError(
        "Environment and MariaDB keys form an unexpected pair; refusing automatic recovery"
    )


def run_recover(args) -> None:
    env_path = Path(args.env_file)
    _current_raw, current_env = read_env(env_path)
    journal_path = Path(args.journal)
    if getattr(args, "isolated_test", False):
        validate_test_env_file(env_path, current_env)
        validate_test_recovery_dir(journal_path.parent)
        validate_test_journal(journal_path)
    else:
        if current_env.get(TEST_MODE_VARIABLE) == "1":
            raise RotationError("Test .env recovery requires the explicit --isolated-test flag")
        check_service_stopped()
    journal = load_journal(journal_path)
    if journal.get("env_file") != str(env_path):
        raise RotationError("Recovery journal belongs to a different environment file")
    status = journal.get("status")
    isolated_test = bool(getattr(args, "isolated_test", False))

    if status == "recovered":
        raise RotationError("Journal is already recovered")

    if status == "committed_verified" and not isolated_test:
        raise RotationError(
            "Committed rotation recovery is permitted only in isolated test mode"
        )
    try:
        old_env = base64.b64decode(journal["old_env_b64"], validate=True)
        old_env_text = old_env.decode("utf-8-sig")
        old_env_values = parse_env(old_env_text)
        old_rows = journal["old_rows"]
        old_key_text = old_env_values["OLT_ENCRYPT_KEY"]
        old_mode = int(journal["old_env_mode"])
        old_uid = int(journal["old_env_uid"])
        old_gid = int(journal["old_env_gid"])
        if getattr(args, "isolated_test", False):
            if journal.get("env_file") != DEFAULT_TEST_ENV:
                raise RotationError("Test recovery journal references a different environment file")
            if journal.get("backup") != DEFAULT_TEST_BACKUP:
                raise RotationError("Test recovery journal references a non-test backup")
            validate_test_env_values(old_env_values)
            if old_mode != 0o600 or old_uid != 0 or old_gid != 0:
                raise RotationError("Test recovery journal contains unsafe previous .env metadata")
    except RotationError:
        raise
    except Exception as exc:
        raise RotationError("Recovery journal lacks valid previous environment/DB snapshot metadata") from exc
    _require_fernet()
    if not isinstance(old_rows, dict):
        raise RotationError("Recovery journal is missing the previous DB row snapshot")
    old_db_key_text = _db_marker_from_rows({k: v for k, v in old_rows.items() if v})
    if old_rows.get("_enc_key") and not old_rows.get(DB_KEY_MARKER_KEY):
        try:
            Fernet(str(old_rows["_enc_key"]).encode("ascii"))
        except Exception as exc:
            raise RotationError("Recovery journal contains an invalid previous DB fallback key") from exc
    current_key_text = current_env.get("OLT_ENCRYPT_KEY", "")
    if current_key_text not in (old_key_text, ""):
        try:
            Fernet(current_key_text.encode("ascii"))
        except Exception as exc:
            raise RotationError("Current environment key is invalid; refusing recovery") from exc

    # In this protocol, .env is replaced before the DB transaction is committed.
    # Therefore only (old env, old DB) or (new env, new DB) is an admissible pair.
    db_key_text = read_db_enc_key(current_env)
    classify_recovery_state(
        current_key_text, db_key_text, old_key_text, old_db_key_text
    )

    # Idempotently restore DB first. If this fails, leave .env untouched.
    conn = connect_db(current_env)
    try:
        conn.begin()
        restore_rows(conn, old_rows)
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()

    verify_restored_state(current_env, old_rows, old_key_text, old_db_key_text)
    atomic_write(env_path, old_env, old_mode, old_uid, old_gid)
    restored_raw, restored_env = read_env(env_path)
    if restored_env.get("OLT_ENCRYPT_KEY") != old_key_text:
        raise RotationError("Restored .env key verification failed")
    if restored_env.get("OLT_SECRET") != old_env_values.get("OLT_SECRET"):
        raise RotationError("Restored Flask signing secret verification failed")
    journal["status"] = "recovered"
    journal["recovered_at"] = int(time.time())
    write_journal(journal_path, journal)
    print("Recovery completed and verified. Previous DB settings and .env restored.")


def validate_guard_status(path: Path, journal: dict[str, Any]) -> None:
    status = journal.get("status")
    if status not in ("committed_verified", "recovered"):
        raise RotationError(
            f"Unresolved key rotation journal {path.name} (status={status!r}); "
            "run recovery before starting olt-man"
        )


def run_guard(args) -> None:
    recovery_dir = Path(args.recovery_dir)
    if not recovery_dir.exists():
        raise RotationError(
            "Recovery directory is missing; create /etc/olt-man/recovery "
            "as root:root mode 0700 before enabling the startup guard"
        )
    if recovery_dir.is_symlink() or not recovery_dir.is_dir():
        raise RotationError("Recovery directory is not a trusted directory")
    st = recovery_dir.stat()
    if st.st_uid != 0 or stat.S_IMODE(st.st_mode) != 0o700:
        raise RotationError("Recovery directory must be root-owned mode 0700")
    for path in sorted(recovery_dir.glob("rotation-*.json")):
        journal = load_journal(path)
        validate_guard_status(path, journal)
    print("Recovery guard: no unresolved key rotations; startup allowed.")

def run_purge(args) -> None:
    """Remove accepted (terminal) recovery journals so old credentials do not linger on disk."""
    recovery_dir = Path(args.recovery_dir)
    if recovery_dir.is_symlink() or not recovery_dir.is_dir():
        raise RotationError("Recovery directory is not a trusted directory")
    st = recovery_dir.stat()
    if st.st_uid != 0 or stat.S_IMODE(st.st_mode) != 0o700:
        raise RotationError("Recovery directory must be root-owned mode 0700")
    targets = [Path(args.journal)] if args.journal else sorted(recovery_dir.glob("rotation-*.json"))
    removed = 0
    for path in targets:
        if path.parent.resolve() != recovery_dir.resolve():
            raise RotationError("Journal path must reside directly inside recovery directory")
        journal = load_journal(path)
        validate_guard_status(path, journal)
        path.unlink()
        removed += 1
    print(f"Purged {removed} terminal recovery journal(s).")


def run_readonly(args, mode: str) -> None:
    _require_fernet()
    env_path = Path(args.env_file)
    _, env = read_env(env_path)
    if env.get(TEST_MODE_VARIABLE) == "1":
        validate_test_env_file(env_path, env)
    old_key_text = env.get("OLT_ENCRYPT_KEY", "")
    if not old_key_text:
        raise RotationError("OLT_ENCRYPT_KEY is missing from .env")
    try:
        old_key = old_key_text.encode("ascii")
        Fernet(old_key)
    except Exception as exc:
        raise RotationError("OLT_ENCRYPT_KEY is not a valid Fernet key") from exc

    conn = connect_db(env)
    try:
        settings, rows, legacy = load_settings_rows(conn)
        db_key = rows.get("_enc_key", "")
        if db_key:
            Fernet(db_key.encode("ascii"))
        new_key = Fernet.generate_key()
        transformed, count = transform_secrets(settings, old_key, new_key)
        verified = verify_new_secrets(transformed, new_key)
        engines = verify_innodb(conn)
        if count == 0:
            raise RotationError("No non-empty sensitive settings found; refusing rotation")
        print(f"Mode: {mode}")
        print(f"Settings format: {'legacy main blob' if legacy else 'key/value'}")
        print(f"Existing secret values decryptable: {count}")
        print(f"New ciphertext round-trip verified: {verified}")
        print(f"MariaDB base tables, all InnoDB: {engines}")
        print(f"Legacy plaintext DB _enc_key present: {bool(db_key)}")
        print("No database or .env changes made.")
    finally:
        conn.close()


def run_apply(args) -> None:
    _require_fernet()
    isolated_test = bool(getattr(args, "isolated_test", False))
    env_path = Path(args.env_file)
    old_env_bytes, env = read_env(env_path)
    if isolated_test:
        if not getattr(args, "confirm_isolated_test", False):
            raise RotationError("Pass --confirm-isolated-test to confirm the isolated test DB operation")
        if getattr(args, "confirm_maintenance", False):
            raise RotationError("Do not combine --isolated-test with --confirm-maintenance")
        validate_test_env_file(env_path, env)
        validate_test_backup(Path(args.backup))
        validate_test_recovery_dir(Path(args.recovery_dir), create=True)
    else:
        if env.get(TEST_MODE_VARIABLE) == "1":
            raise RotationError("Test .env requires the explicit --isolated-test flag")
        if not args.confirm_maintenance:
            raise RotationError("Pass --confirm-maintenance only after stopping every application/settings writer")
        check_service_stopped()
    env_stat = env_path.stat()
    old_mode, old_uid, old_gid = (
        stat.S_IMODE(env_stat.st_mode), env_stat.st_uid, env_stat.st_gid
    )
    old_key_text = env.get("OLT_ENCRYPT_KEY", "")
    if not old_key_text or not env.get("OLT_SECRET"):
        raise RotationError("OLT_ENCRYPT_KEY and OLT_SECRET must both be configured")
    try:
        old_key = old_key_text.encode("ascii")
        Fernet(old_key)
    except Exception as exc:
        raise RotationError("OLT_ENCRYPT_KEY is not a valid Fernet key") from exc

    backup = Path(args.backup)
    backup_tables = verify_backup(
        backup, expected_database=TEST_DB_NAME if isolated_test else None
    )
    conn = connect_db(env)
    lock_acquired = False
    journal_path: Path | None = None
    journal_payload: dict[str, Any] | None = None
    old_values: dict[str, str | None] = {}
    new_env_bytes: bytes | None = None
    new_key_text: str | None = None
    old_db_key_text: str | None = None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT GET_LOCK('olt_manager_secret_rotation', 0) AS acquired")
            lock_acquired = bool(cur.fetchone()["acquired"])
        if not lock_acquired:
            raise RotationError("Another key rotation holds the MariaDB advisory lock")

        # Validate transactional assumptions before touching either store.
        engine_count = verify_innodb(conn)
        if engine_count != backup_tables:
            raise RotationError(
                f"Backup contains {backup_tables} tables but live DB has {engine_count}; "
                "take a fresh complete backup"
            )
        conn.begin()
        settings, raw_rows, legacy = load_settings_rows(conn, lock=True)
        legacy_db_key = raw_rows.get("_enc_key", "")
        if legacy_db_key:
            try:
                Fernet(legacy_db_key.encode("ascii"))
            except Exception as exc:
                raise RotationError("MariaDB _enc_key is not a valid Fernet key") from exc
        old_db_key_text = _db_marker_from_rows(raw_rows)

        new_key = Fernet.generate_key()
        new_key_text = new_key.decode("ascii")
        new_secret = secrets.token_urlsafe(48)
        settings["_secret_key"] = new_secret
        transformed, count = transform_secrets(settings, old_key, new_key)
        verified = verify_new_secrets(transformed, new_key)
        if count == 0 or verified != count:
            raise RotationError("Secret inventory verification failed")

        updates = {"OLT_ENCRYPT_KEY": new_key_text, "OLT_SECRET": new_secret}
        new_env_text = update_env_text(old_env_bytes.decode("utf-8-sig"), updates)
        new_env_bytes = new_env_text.encode("utf-8")

        # Capture the exact old DB values that update_rows will touch.
        if legacy:
            old_values["main"] = raw_rows.get("main")
        else:
            for key, value in transformed.items():
                if key == "_secret_key" or key not in raw_rows:
                    old_values[key] = raw_rows.get(key)
                else:
                    try:
                        before = json.loads(raw_rows[key] or "{}")
                    except Exception:
                        before = raw_rows[key]
                    if before != value:
                        old_values[key] = raw_rows[key]
        old_values["_enc_key"] = raw_rows.get("_enc_key")
        old_values[DB_KEY_MARKER_KEY] = raw_rows.get(DB_KEY_MARKER_KEY)

        recovery_dir = Path(args.recovery_dir)
        recovery_dir.mkdir(parents=True, exist_ok=True)
        if recovery_dir.is_symlink():
            raise RotationError("Recovery directory must not be a symlink")
        os.chmod(recovery_dir, 0o700)
        recovery_stat = recovery_dir.stat()
        if recovery_stat.st_uid != 0 or stat.S_IMODE(recovery_stat.st_mode) != 0o700:
            raise RotationError("Recovery directory must be root-owned mode 0700")
        journal_path = recovery_dir / f"rotation-{time.time_ns()}-{secrets.token_hex(4)}.json"
        journal_payload = {
            "version": 2,
            "status": "prepared",
            "created_at": int(time.time()),
            "env_file": str(env_path),
            "old_env_b64": base64.b64encode(old_env_bytes).decode("ascii"),
            "old_env_mode": old_mode,
            "old_env_uid": old_uid,
            "old_env_gid": old_gid,
            "old_rows": old_values,
            "old_db_key_fingerprint": key_fingerprint(old_db_key_text) if old_db_key_text else "",
            "backup": str(backup),
            "backup_sha256": _file_sha256(backup),
            "dump_tables": backup_tables,
            "secret_count": verified,
            "new_key_fingerprint": key_fingerprint(new_key_text),
        }
        write_journal(journal_path, journal_payload)

        # The journal is durable before the first production mutation.
        atomic_write(env_path, new_env_bytes, old_mode, old_uid, old_gid)
        mark_journal(journal_path, journal_payload, "env_replaced")
        update_rows(conn, transformed, raw_rows, legacy, new_key_text)
        mark_journal(journal_path, journal_payload, "db_transaction_open")
        conn.commit()

        # Verify through a fresh connection, not the transaction's connection.
        verify_env_raw, verify_env = read_env(env_path)
        if verify_env.get("OLT_ENCRYPT_KEY") != new_key_text:
            raise RotationError("New .env key did not persist")
        verify_conn = connect_db(verify_env)
        try:
            persisted, persisted_rows, _ = load_settings_rows(verify_conn)
            persisted_count = verify_new_secrets(persisted, new_key)
            if persisted_count != verified:
                raise RotationError("Persisted secret count differs after commit")
            if persisted_rows.get(DB_KEY_MARKER_KEY) != key_fingerprint(new_key_text):
                raise RotationError("Persisted key fingerprint does not match new environment key")
            if persisted_rows.get("_enc_key"):
                raise RotationError("Legacy plaintext _enc_key row unexpectedly remained in MariaDB")
        finally:
            verify_conn.close()

        mark_journal(
            journal_path, journal_payload, "committed_verified",
            verified_at=int(time.time())
        )
        print("Rotation committed and verified.")
        print(f"Encrypted settings values verified: {persisted_count}")
        print(f"Recovery journal: {journal_path}")
        print("Keep the recovery journal and source backup until acceptance.")

    except Exception as original_error:
        # A failed COMMIT call is ambiguous: query durable DB state instead of
        # trusting a local boolean or the outcome of rollback().
        try:
            conn.rollback()
        except Exception:
            pass

        if journal_path is not None and journal_payload is not None and new_key_text:
            try:
                current_env_raw = env_path.read_bytes()
                if current_env_raw == old_env_bytes:
                    current_env_key = old_key_text
                elif current_env_raw == new_env_bytes:
                    current_env_key = new_key_text
                else:
                    raise RotationError(".env contents are neither the recorded old nor new version")
                db_key_text = read_db_enc_key(env)
                state = classify_recovery_state(
                    current_env_key, db_key_text, old_key_text, old_db_key_text
                )
                if state == "new":
                    # COMMIT may have succeeded even if the client saw an error.
                    restore_conn = connect_db(env)
                    try:
                        restore_conn.begin()
                        restore_rows(restore_conn, old_values)
                        restore_conn.commit()
                    except Exception:
                        try:
                            restore_conn.rollback()
                        except Exception:
                            pass
                        raise
                    finally:
                        restore_conn.close()
                elif db_key_text != old_db_key_text:
                    raise RotationError("MariaDB key is neither the previous DB fallback key nor the new key")

                # Verify old DB state before restoring old .env.
                verify_restored_state(env, old_values, old_key_text, old_db_key_text)
                atomic_write(env_path, old_env_bytes, old_mode, old_uid, old_gid)
                restored_raw, restored_env = read_env(env_path)
                if restored_raw != old_env_bytes or restored_env.get("OLT_ENCRYPT_KEY") != old_key_text:
                    raise RotationError("Previous .env could not be verified after rollback")
                mark_journal(
                    journal_path, journal_payload, "recovered",
                    recovered_at=int(time.time()),
                    recovery_reason=type(original_error).__name__,
                )
            except Exception as recovery_exc:
                try:
                    mark_journal(
                        journal_path, journal_payload, "recovery_required",
                        recovery_error=type(recovery_exc).__name__,
                    )
                except Exception:
                    pass
                raise RotationError(
                    "Rotation failed and automatic recovery could not be verified. "
                    f"Journal: {journal_path}. Keep services stopped; startup guard will block. "
                    f"Recovery error: {type(recovery_exc).__name__}"
                ) from original_error
        raise
    finally:
        if lock_acquired:
            try:
                with conn.cursor() as cur:
                    cur.execute("SELECT RELEASE_LOCK('olt_manager_secret_rotation')")
            except Exception:
                pass
        conn.close()

def build_parser():
    parser = argparse.ArgumentParser(description="OLT Manager Fernet/signing key rotation")
    parser.add_argument("--env-file", default=DEFAULT_ENV)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("inspect", "dry-run"):
        p = sub.add_parser(name)
        p.set_defaults(func=lambda a, n=name: run_readonly(a, n))
    apply_p = sub.add_parser("apply")
    apply_p.add_argument("--backup", default=DEFAULT_BACKUP)
    apply_p.add_argument("--recovery-dir", default=DEFAULT_RECOVERY_DIR)
    apply_p.add_argument("--confirm-maintenance", action="store_true", help="Confirm all application/settings writers are stopped")
    apply_p.add_argument("--isolated-test", action="store_true", help="Use the hard-coded isolated test DB only")
    apply_p.add_argument("--confirm-isolated-test", action="store_true", help="Confirm rotation of olt_manager_restore_check only")
    apply_p.set_defaults(func=run_apply)
    recover = sub.add_parser("recover")
    recover.add_argument("--journal", required=True)
    recover.add_argument("--isolated-test", action="store_true", help="Recover only the isolated test DB")
    recover.set_defaults(func=run_recover)
    guard = sub.add_parser("guard")
    guard.add_argument("--recovery-dir", default=DEFAULT_RECOVERY_DIR)
    guard.set_defaults(func=run_guard)
    purge = sub.add_parser("purge")
    purge.add_argument("--recovery-dir", default=DEFAULT_RECOVERY_DIR)
    purge.add_argument("--journal", default="", help="Specific terminal journal to delete (default: all terminal journals)")
    purge.set_defaults(func=run_purge)
    return parser


def main():
    args = build_parser().parse_args()
    try:
        args.func(args)
    except RotationError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"ERROR: unexpected {type(exc).__name__}: {exc}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())