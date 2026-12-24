#!/usr/bin/env python3
"""Fault-oriented tests for D5E.6 recovery invariants."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import rotate_olt_secrets as rotation


class RecoveryStateClassificationTests(unittest.TestCase):
    def setUp(self):
        self.old_env = "old-env-fernet-key"
        self.old_db = "independent-db-fallback-key"
        self.new_env = "new-env-fernet-key"

    def test_old_env_and_old_db_is_safe_old_state(self):
        self.assertEqual(
            rotation.classify_recovery_state(
                self.old_env, self.old_db, self.old_env, self.old_db
            ),
            "old",
        )

    def test_new_env_and_old_db_is_precommit_intermediate_state(self):
        self.assertEqual(
            rotation.classify_recovery_state(
                self.new_env, self.old_db, self.old_env, self.old_db
            ),
            "env_new_db_old",
        )

    def test_new_env_and_new_db_is_committed_state(self):
        self.assertEqual(
            rotation.classify_recovery_state(
                self.new_env, self.new_env, self.old_env, self.old_db
            ),
            "new",
        )

    def test_old_env_and_new_db_is_rejected_as_ambiguous(self):
        with self.assertRaises(rotation.RotationError):
            rotation.classify_recovery_state(
                self.old_env, self.new_env, self.old_env, self.old_db
            )

    def test_unrelated_db_key_is_rejected(self):
        with self.assertRaises(rotation.RotationError):
            rotation.classify_recovery_state(
                self.new_env, "unexpected-key", self.old_env, self.old_db
            )


@unittest.skipIf(os.name == "nt", "atomic_write uses POSIX fchmod/dir fsync")
class AtomicWriteTests(unittest.TestCase):
    def test_directory_fsync_error_is_reported_after_replace(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / ".env"
            target.write_bytes(b"old")
            real_fsync = os.fsync
            calls = 0

            def fail_on_directory_fsync(fd):
                nonlocal calls
                calls += 1
                if calls == 2:
                    raise OSError("simulated directory fsync failure")
                return real_fsync(fd)

            with patch.object(rotation.os, "fsync", side_effect=fail_on_directory_fsync):
                with self.assertRaises(OSError):
                    rotation.atomic_write(target, b"new", 0o600)

            # os.replace already happened. Caller must inspect actual bytes.
            self.assertEqual(target.read_bytes(), b"new")
            self.assertEqual(calls, 2)

    def test_write_failure_before_replace_preserves_old_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / ".env"
            target.write_bytes(b"old")

            with patch.object(rotation.os, "replace", side_effect=OSError("replace failed")):
                with self.assertRaises(OSError):
                    rotation.atomic_write(target, b"new", 0o600)

            self.assertEqual(target.read_bytes(), b"old")


class StartupGuardTests(unittest.TestCase):
    def test_terminal_journal_states_are_allowed(self):
        for status in ("committed_verified", "recovered"):
            with self.subTest(status=status):
                rotation.validate_guard_status(
                    Path("rotation-test.json"), {"status": status}
                )

    def test_intermediate_and_unknown_states_block_startup(self):
        for status in ("prepared", "env_replaced", "db_transaction_open",
                       "recovery_required", None, "unknown"):
            with self.subTest(status=status):
                with self.assertRaises(rotation.RotationError):
                    rotation.validate_guard_status(
                        Path("rotation-test.json"), {"status": status}
                    )


class EnvironmentSafetyTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "symlink creation requires elevated privileges on Windows")
    def test_read_env_rejects_symlink(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            actual = root / "actual.env"
            link = root / "linked.env"
            actual.write_text("OLT_SECRET=not-a-real-secret\n", encoding="utf-8")
            link.symlink_to(actual)
            with self.assertRaises(rotation.RotationError):
                rotation.read_env(link)


if __name__ == "__main__":
    unittest.main()
