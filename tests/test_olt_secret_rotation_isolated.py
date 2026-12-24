import gzip
import importlib.util
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_MODULE = Path(__file__).resolve().parents[1] / "tools" / "rotate_olt_secrets.py"
MODULE_PATH = REPO_MODULE if REPO_MODULE.is_file() else Path(__file__).with_name("rotate_olt_secrets_isolated.py")
spec = importlib.util.spec_from_file_location("rotate_olt_secrets_under_test", MODULE_PATH)
rotation = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = rotation
spec.loader.exec_module(rotation)


def make_test_env():
    return {
        "OLT_ROTATION_TEST_MODE": "1",
        "OLT_DB_HOST": "127.0.0.1",
        "OLT_DB_PORT": "3306",
        "OLT_DB_NAME": "olt_manager_restore_check",
        "OLT_DB_USER": "olt_rotation_test",
        "OLT_DB_PASSWORD": "not-a-real-password",
    }


class IsolatedConfigTests(unittest.TestCase):
    def test_exact_test_db_configuration_passes(self):
        rotation.validate_test_env_values(make_test_env())

    def test_wrong_database_fails_closed(self):
        env = make_test_env()
        env["OLT_DB_NAME"] = "olt_manager"
        with self.assertRaises(rotation.RotationError):
            rotation.validate_test_env_values(env)

    def test_wrong_user_fails_closed(self):
        env = make_test_env()
        env["OLT_DB_USER"] = "olt_manager"
        with self.assertRaises(rotation.RotationError):
            rotation.validate_test_env_values(env)

    def test_missing_password_fails_closed(self):
        env = make_test_env()
        env["OLT_DB_PASSWORD"] = ""
        with self.assertRaises(rotation.RotationError):
            rotation.validate_test_env_values(env)

    def test_test_env_path_is_not_configurable(self):
        with self.assertRaises(rotation.RotationError):
            rotation.validate_test_env_file(Path("/tmp/attacker.env"), make_test_env())

    @unittest.skipIf(os.name == "nt", "POSIX chmod(0600) permissions check requires POSIX")
    def test_critical_duplicate_env_assignment_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text(
                "OLT_DB_NAME=olt_manager_restore_check\n"
                "OLT_DB_NAME=olt_manager\n",
                encoding="utf-8",
            )
            path.chmod(0o600)
            with self.assertRaisesRegex(rotation.RotationError, "Duplicate critical"):
                rotation.read_env(path)



class ConnectionIsolationTests(unittest.TestCase):
    def _install_fake_pymysql(self, identity, grants):
        class FakeCursor:
            def __enter__(self):
                return self
            def __exit__(self, *exc):
                return False
            def execute(self, query):
                self.query = query
            def fetchone(self):
                return identity
            def fetchall(self):
                return grants

        class FakeConnection:
            def __init__(self):
                self.closed = False
            def cursor(self):
                return FakeCursor()
            def close(self):
                self.closed = True

        connection = FakeConnection()
        pymysql = types.ModuleType("pymysql")
        pymysql.connect = lambda **kwargs: connection
        cursors = types.ModuleType("pymysql.cursors")
        cursors.DictCursor = object()
        pymysql.cursors = cursors
        return connection, patch.dict(
            sys.modules, {"pymysql": pymysql, "pymysql.cursors": cursors}
        )

    def test_exact_database_user_and_grants_pass(self):
        grants = [
            {"grant": "GRANT USAGE ON *.* TO `olt_rotation_test`@`127.0.0.1`"},
            {"grant": "GRANT SELECT, INSERT, UPDATE, DELETE ON `olt_manager_restore_check`.* TO `olt_rotation_test`@`127.0.0.1`"},
        ]
        connection, patcher = self._install_fake_pymysql(
            {"db_name": rotation.TEST_DB_NAME, "db_user": "olt_rotation_test@127.0.0.1"},
            grants,
        )
        with patcher:
            self.assertIs(rotation.connect_db(make_test_env()), connection)
        self.assertFalse(connection.closed)

    def test_wrong_database_closes_connection(self):
        connection, patcher = self._install_fake_pymysql(
            {"db_name": "olt_manager", "db_user": "olt_rotation_test@127.0.0.1"},
            [],
        )
        with patcher:
            with self.assertRaisesRegex(rotation.RotationError, "not the isolated test database"):
                rotation.connect_db(make_test_env())
        self.assertTrue(connection.closed)

    def test_extra_grant_closes_connection(self):
        grants = [
            {"grant": "GRANT USAGE ON *.* TO `olt_rotation_test`@`127.0.0.1`"},
            {"grant": "GRANT SELECT, INSERT, UPDATE, DELETE ON `olt_manager_restore_check`.* TO `olt_rotation_test`@`127.0.0.1`"},
            {"grant": "GRANT SELECT ON `olt_manager`.* TO `olt_rotation_test`@`127.0.0.1`"},
        ]
        connection, patcher = self._install_fake_pymysql(
            {"db_name": rotation.TEST_DB_NAME, "db_user": "olt_rotation_test@127.0.0.1"},
            grants,
        )
        with patcher:
            with self.assertRaisesRegex(rotation.RotationError, "unexpected additional grants"):
                rotation.connect_db(make_test_env())
        self.assertTrue(connection.closed)


class BackupIdentityTests(unittest.TestCase):
    def test_test_backup_database_identity_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dump.sql.gz"
            with gzip.open(path, "wt", encoding="utf-8") as stream:
                stream.write("-- Host: 127.0.0.1    Database: olt_manager_restore_check\n")
                stream.write("CREATE TABLE `app_settings` (`key` varchar(32));\n")
                stream.write("-- Dump completed on 2026-12-13 00:00:00\n")
            self.assertEqual(
                rotation.verify_backup(path, expected_database=rotation.TEST_DB_NAME), 1
            )

    def test_production_dump_rejected_as_test_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dump.sql.gz"
            with gzip.open(path, "wt", encoding="utf-8") as stream:
                stream.write("-- Host: 127.0.0.1    Database: olt_manager\n")
                stream.write("CREATE TABLE `app_settings` (`key` varchar(32));\n")
                stream.write("-- Dump completed on 2026-12-13 00:00:00\n")
            with self.assertRaisesRegex(rotation.RotationError, "identity mismatch"):
                rotation.verify_backup(path, expected_database=rotation.TEST_DB_NAME)


if __name__ == "__main__":
    unittest.main()
