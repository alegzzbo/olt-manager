import asyncio
import threading
import time
import unittest
import sys
import types

# The lifecycle tests do not open Telnet sessions; provide an import stub so
# this focused suite can run without the optional equipment transport package.
sys.modules.setdefault("telnetlib3", types.ModuleType("telnetlib3"))

from connection_manager import ConnectionManager


class ConnectionManagerLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.manager = ConnectionManager()

    def tearDown(self):
        if self.manager.lifecycle_state != "STOPPED":
            self.manager.shutdown(timeout=5)

    def test_shutdown_is_idempotent_and_rejects_new_submissions(self):
        self.manager.shutdown(timeout=5)
        self.assertEqual(self.manager.lifecycle_state, "STOPPED")
        with self.assertRaises(RuntimeError):
            self.manager._submit(asyncio.sleep(0))
        self.manager.shutdown(timeout=1)
        self.assertEqual(self.manager.lifecycle_state, "STOPPED")

    def test_shutdown_waits_for_admitted_submission(self):
        started = threading.Event()
        release = threading.Event()
        result = []

        async def active_operation():
            started.set()
            await asyncio.to_thread(release.wait)
            return "finished"

        def submit():
            result.append(self.manager._submit(active_operation(), timeout=5))

        worker = threading.Thread(target=submit)
        worker.start()
        self.assertTrue(started.wait(2))

        with self.assertRaises(TimeoutError):
            self.manager.shutdown(timeout=0.05)
        self.assertEqual(self.manager.lifecycle_state, "STOPPING")
        self.assertTrue(worker.is_alive())

        # No new work is admitted after STOPPING; rejected coroutine is closed.
        rejected = asyncio.sleep(0)
        with self.assertRaises(RuntimeError):
            self.manager._submit(rejected)
        self.assertTrue(rejected.cr_frame is None)

        release.set()
        worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(result, ["finished"])

        self.manager.shutdown(timeout=5)
        self.assertEqual(self.manager.lifecycle_state, "STOPPED")

    def test_submit_timeout_keeps_operation_counted_until_coroutine_exits(self):
        started = threading.Event()
        release = threading.Event()
        errors = []

        async def cancellation_resistant_operation():
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                # Model a transport cleanup section that must finish before the
                # manager can safely close its event loop.
                await asyncio.to_thread(release.wait)

        def submit():
            try:
                self.manager._submit(cancellation_resistant_operation(), timeout=0.05)
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=submit)
        worker.start()
        self.assertTrue(started.wait(2))
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertTrue(errors)
        self.assertEqual(self.manager._active_submissions, 1)

        with self.assertRaises(TimeoutError):
            self.manager.shutdown(timeout=0.05)
        self.assertEqual(self.manager.lifecycle_state, "STOPPING")

        release.set()
        for _ in range(100):
            if self.manager._active_submissions == 0:
                break
            time.sleep(0.01)
        self.assertEqual(self.manager._active_submissions, 0)
        self.manager.shutdown(timeout=5)
        self.assertEqual(self.manager.lifecycle_state, "STOPPED")

    def test_background_submission_is_rejected_after_stop_begins(self):
        self.manager.shutdown(timeout=5)
        called = []
        self.manager._submit_bg(lambda: called.append("should-not-run"))
        time.sleep(0.02)
        self.assertEqual(called, [])

    def test_resource_cleanup_failure_keeps_manager_stopping_and_retryable(self):
        attempts = []

        async def close_pool(host):
            attempts.append(host)
            if len(attempts) == 1:
                raise OSError("temporary close failure")
            self.manager._olt_pools.pop(host, None)

        self.manager._olt_pools["olt-test"] = object()
        self.manager._close_pool_async = close_pool

        with self.assertLogs("connection_manager", level="ERROR") as captured:
            with self.assertRaises(RuntimeError):
                self.manager.shutdown(timeout=5)
        self.assertTrue(any(
            "OLT pool shutdown error for olt-test" in message
            and "temporary close failure" in message
            for message in captured.output
        ))
        self.assertEqual(self.manager.lifecycle_state, "STOPPING")
        self.assertTrue(self.manager._thread.is_alive())
        self.assertIn("olt-test", self.manager._olt_pools)

        self.manager.shutdown(timeout=5)
        self.assertEqual(attempts, ["olt-test", "olt-test"])
        self.assertEqual(self.manager.lifecycle_state, "STOPPED")
        self.assertFalse(self.manager._olt_pools)

    def test_shutdown_timeout_does_not_stop_event_loop_mid_cleanup(self):
        entered = threading.Event()
        release = threading.Event()

        async def slow_cleanup():
            entered.set()
            await asyncio.to_thread(release.wait)

        self.manager._shutdown_async = slow_cleanup
        with self.assertRaises(TimeoutError):
            self.manager.shutdown(timeout=0.05)
        self.assertEqual(self.manager.lifecycle_state, "STOPPING")
        self.assertTrue(self.manager._thread.is_alive())

        release.set()
        self.manager.shutdown(timeout=5)
        self.assertEqual(self.manager.lifecycle_state, "STOPPED")
        self.assertFalse(self.manager._thread.is_alive())


if __name__ == "__main__":
    unittest.main()
