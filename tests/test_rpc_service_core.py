"""Consolidated tests for RPC transport, process ownership boundaries, service/CM/bridge lifecycle, and crash/restart recovery."""
from __future__ import annotations

import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
BASELINE = ROOT / 'policy' / 'olt_transport_route_baseline.json'

def _install_minus_s_stubs() -> None:
    for mod in ('config', 'telnetlib3', 'werkzeug'):
        try:
            __import__(mod)
        except ImportError:
            if mod == 'config' and 'config' not in sys.modules:
                cfg = types.ModuleType('config')
                cfg.DB_HOST = ''
                cfg.DB_NAME = ''
                cfg.DB_PASSWORD = ''
                cfg.DB_PATH = '/tmp/olt-man-minus-s-test.sqlite'
                cfg.DB_PORT = 3306
                cfg.DB_TYPE = 'sqlite'
                cfg.DB_USER = ''
                cfg.DEFAULT_SETTINGS = {}
                cfg.SETTINGS_FILE = '/tmp/olt-man-minus-s-settings.json'
                cfg.USERS_FILE = '/tmp/olt-man-minus-s-users.json'
                sys.modules['config'] = cfg
            elif mod == 'telnetlib3' and 'telnetlib3' not in sys.modules:
                t = types.ModuleType('telnetlib3')
                t.open_connection = AsyncMock()
                sys.modules['telnetlib3'] = t
            elif mod == 'werkzeug' and 'werkzeug' not in sys.modules:
                w = types.ModuleType('werkzeug')
                sec = types.ModuleType('werkzeug.security')
                sec.generate_password_hash = lambda value, *a, **k: 'test-hash'
                sec.check_password_hash = lambda hashed, value: True
                w.security = sec
                sys.modules['werkzeug'] = w
                sys.modules['werkzeug.security'] = sec

_install_minus_s_stubs()

import asyncio
import os
import tempfile
import unittest
from olt_rpc.client import RpcClient, RpcError
from olt_rpc.server import RpcServer
from olt_service.ownership import (
    flask_owns_olt_connections,
    flask_olt_health_enabled,
    flask_olt_rogue_timer_enabled,
    flask_olt_warmup_enabled,
)
import threading
import time
from connection_manager import ConnectionManager
from unittest.mock import Mock, patch
from olt_service.redis_events import RedisStreamEventRelay
from olt_event_bridge import EventBridge
import contextlib
import json
import sqlite3
import subprocess
import textwrap


# ══ From test_stage5a_rpc.py ═════════════════════════════════════════════

@unittest.skipUnless(hasattr(asyncio, "start_unix_server"), "AF_UNIX server requires POSIX")
class RpcStage5ATests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "olt-rpc.sock")
        self.token = "t" * 48
        async def ping(params):
            return {"pong": True, "echo": params.get("value")}
        async def slow(params):
            await asyncio.sleep(0.2)
            return "done"
        self.server = RpcServer(self.path, self.token,
                                {"health.ping": ping, "diagnostics.optical": slow})
        await self.server.start()

    async def asyncTearDown(self):
        await self.server.close()
        self.tmp.cleanup()

    async def test_authenticated_roundtrip(self):
        client = RpcClient(self.path, self.token)
        self.assertEqual(await client.call("health.ping", {"value": 7}),
                         {"pong": True, "echo": 7})

    async def test_bad_token_rejected(self):
        with self.assertRaises(RpcError) as ctx:
            await RpcClient(self.path, "x" * 48).call("health.ping")
        self.assertEqual(ctx.exception.code, "unauthorized")

    async def test_unregistered_method_rejected(self):
        with self.assertRaises(RpcError) as ctx:
            await RpcClient(self.path, self.token).call("system.exec", {"cmd": "id"})
        self.assertEqual(ctx.exception.code, "not_found")

    async def test_client_timeout(self):
        with self.assertRaises(asyncio.TimeoutError):
            await RpcClient(self.path, self.token, timeout=0.03).call("diagnostics.optical")

    async def test_socket_permissions_are_private(self):
        mode = os.stat(self.path).st_mode & 0o777
        self.assertEqual(mode, 0o660)

    async def test_refuses_to_replace_regular_file(self):
        other = Path(self.tmp.name) / "not-a-socket"
        other.write_text("keep", encoding="utf-8")
        server = RpcServer(str(other), self.token, {})
        with self.assertRaises(RuntimeError):
            await server.start()
        self.assertEqual(other.read_text(encoding="utf-8"), "keep")

    async def test_server_handler_failure_is_sanitized(self):
        async def fail(params):
            raise RuntimeError("secret password must not leak")
        await self.server.close()
        self.server = RpcServer(self.path, self.token, {"health.ping": fail})
        await self.server.start()
        with self.assertRaises(RpcError) as ctx:
            await RpcClient(self.path, self.token).call("health.ping")
        self.assertEqual(ctx.exception.code, "internal")
        self.assertNotIn("secret", str(ctx.exception))



# ══ From test_stage5b_delta4d5d_d3a.py ═════════════════════════════════════════════

class Delta4D5DD3OwnershipTests(unittest.TestCase):
    def test_default_preserves_legacy_flask_ownership(self):
        env = {}
        self.assertTrue(flask_owns_olt_connections(env))
        self.assertTrue(flask_olt_warmup_enabled(env))
        self.assertTrue(flask_olt_health_enabled(env))
        self.assertTrue(flask_olt_rogue_timer_enabled(env))

    def test_service_owner_disables_all_flask_olt_lifecycle_tasks(self):
        env = {
            "OLT_CONNECTION_OWNER": "service",
            "OLT_WARMUP": "1",
            "OLT_HEALTH": "1",
        }
        self.assertFalse(flask_owns_olt_connections(env))
        self.assertFalse(flask_olt_warmup_enabled(env))
        self.assertFalse(flask_olt_health_enabled(env))
        self.assertFalse(flask_olt_rogue_timer_enabled(env))

    def test_explicit_flags_still_disable_flask_tasks(self):
        env = {
            "OLT_CONNECTION_OWNER": "flask",
            "OLT_WARMUP": "0",
            "OLT_HEALTH": "0",
        }
        self.assertTrue(flask_owns_olt_connections(env))
        self.assertFalse(flask_olt_warmup_enabled(env))
        self.assertFalse(flask_olt_health_enabled(env))
        self.assertTrue(flask_olt_rogue_timer_enabled(env))

    def test_owner_value_is_normalized(self):
        self.assertFalse(flask_owns_olt_connections({
            "OLT_CONNECTION_OWNER": " SERVICE "
        }))



# ══ From test_stage5b_delta4d5d_d3d1.py ═════════════════════════════════════════════

@unittest.skipUnless(hasattr(asyncio, "start_unix_server"), "AF_UNIX server requires POSIX")
class RpcServerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.tmp.name) / "rpc.sock")
        self.token = "l" * 48
        self.entered = asyncio.Event()
        self.all_entered = asyncio.Event()
        self.entered_count = 0
        self.release = asyncio.Event()

        async def slow(params):
            self.entered_count += 1
            self.entered.set()
            if self.entered_count >= 3:
                self.all_entered.set()
            await self.release.wait()
            return {"completed": True}

        self.server = RpcServer(self.path, self.token, {"health.ping": slow})
        await self.server.start()

    async def asyncTearDown(self):
        self.release.set()
        await self.server.close()
        self.tmp.cleanup()

    async def test_close_stops_listener_and_drains_inflight_rpc(self):
        call = asyncio.create_task(RpcClient(self.path, self.token).call("health.ping"))
        await asyncio.wait_for(self.entered.wait(), 1)

        closing = asyncio.create_task(self.server.close())
        await asyncio.sleep(0)
        self.assertEqual(self.server.state, "STOPPING")
        self.assertEqual(self.server.active_clients, 1)
        self.assertFalse(closing.done())
        self.assertFalse(Path(self.path).exists())

        with self.assertRaises((FileNotFoundError, ConnectionRefusedError)):
            await asyncio.open_unix_connection(self.path)

        self.release.set()
        self.assertEqual(await asyncio.wait_for(call, 1), {"completed": True})
        await asyncio.wait_for(closing, 1)
        self.assertEqual(self.server.state, "STOPPED")
        self.assertEqual(self.server.active_clients, 0)

    async def test_drain_timeout_does_not_cancel_inflight_handler(self):
        call = asyncio.create_task(RpcClient(self.path, self.token).call("health.ping"))
        await asyncio.wait_for(self.entered.wait(), 1)

        with self.assertRaises(asyncio.TimeoutError):
            await self.server.close(timeout=0.01)

        self.assertEqual(self.server.state, "STOPPING")
        self.assertEqual(self.server.active_clients, 1)
        self.assertFalse(call.done())

        self.release.set()
        self.assertEqual(await asyncio.wait_for(call, 1), {"completed": True})
        await asyncio.wait_for(self.server.close(), 1)
        self.assertEqual(self.server.state, "STOPPED")

    async def test_close_is_idempotent_and_server_cannot_restart(self):
        await self.server.close()
        await self.server.close()
        self.assertEqual(self.server.state, "STOPPED")
        with self.assertRaises(RuntimeError):
            await self.server.start()

    async def test_close_drains_multiple_clients(self):
        calls = [
            asyncio.create_task(RpcClient(self.path, self.token).call("health.ping"))
            for _ in range(3)
        ]
        await asyncio.wait_for(self.all_entered.wait(), 1)
        self.assertEqual(self.server.active_clients, 3)

        closing = asyncio.create_task(self.server.close())
        await asyncio.sleep(0)
        self.assertFalse(closing.done())
        self.release.set()
        results = await asyncio.gather(*calls)
        self.assertEqual(results, [{"completed": True}] * 3)
        await asyncio.wait_for(closing, 1)



# ══ From test_stage5b_delta4d5d_d3d2.py ═════════════════════════════════════════════

class ServiceDrainTests(unittest.IsolatedAsyncioTestCase):
    async def test_shutdown_waits_for_migration_and_detached_write(self):
        from olt_connection_service import _drain_rpc
        from olt_rpc.migration import MigrationJobManager
        from olt_rpc.operations import OperationLedger

        ledger = OperationLedger()
        jobs = MigrationJobManager(ledger)
        manager = types.SimpleNamespace(_migration_job_manager=jobs, _operation_ledger=ledger)
        server = types.SimpleNamespace(active_clients=0, close=AsyncMock())
        writing, release_write = asyncio.Event(), asyncio.Event()
        moving, release_move = asyncio.Event(), asyncio.Event()

        async def write():
            writing.set()
            await release_write.wait()
            return {"ok": True}

        async def migrate(params, ledger):
            moving.set()
            await release_move.wait()
            return {"state": "completed"}

        rpc = asyncio.create_task(ledger.execute("register-01", {}, write))
        await asyncio.wait_for(writing.wait(), 2)
        rpc.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await rpc
        with patch("olt_rpc.migration.validate_migration_params",
                   return_value=({}, "migrate-01", "operator", [])), \
             patch("olt_rpc.migration.migrate_onus", migrate), \
             patch.object(ledger, "drain", wraps=ledger.drain) as drain_writes:
            await jobs.start({})
            await asyncio.wait_for(moving.wait(), 2)
            stopping = asyncio.create_task(_drain_rpc(server, manager))
            await asyncio.sleep(0)
            server.close.assert_awaited_once()
            drain_writes.assert_not_awaited()
            self.assertFalse(stopping.done())
            release_move.set()
            await asyncio.wait_for(jobs.drain(), 2)
            drain_writes.assert_awaited_once()
            self.assertFalse(stopping.done())
            release_write.set()
            await asyncio.wait_for(stopping, 2)
        self.assertEqual((await ledger.status("register-01"))["state"], "completed")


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

    def test_shutdown_overlaps_only_bounded_number_of_independent_pools(self):
        active = peak = 0
        closed = []

        async def close_pool(host):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            await asyncio.sleep(0)
            self.manager._olt_pools.pop(host)
            closed.append(host)
            active -= 1

        hosts = [f"olt-{i}" for i in range(19)]
        self.manager._olt_pools = {host: object() for host in hosts}
        self.manager._close_pool_async = close_pool
        self.manager.shutdown(timeout=5)
        self.assertEqual(peak, 8)
        self.assertCountEqual(closed, hosts)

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



# ══ From test_stage5b_delta4d5d_d3d3.py ═════════════════════════════════════════════

class BlockingRedis:
    def __init__(self):
        self.entered = threading.Event()
        self.release = threading.Event()
        self.xadd_calls = 0
        self.closed = False

    def xadd(self, *args, **kwargs):
        self.xadd_calls += 1
        self.entered.set()
        self.release.wait(3)
        return "1-0"

    def close(self):
        self.closed = True


class RelayLifecycleTests(unittest.TestCase):
    def test_close_drains_inflight_emit_and_rejects_new_events(self):
        redis = BlockingRedis()
        relay = RedisStreamEventRelay(redis)
        emitted = []
        worker = threading.Thread(
            target=lambda: emitted.append(relay.emit("incident_new", {"id": 1})))
        worker.start()
        self.assertTrue(redis.entered.wait(1))

        with self.assertRaises(TimeoutError):
            relay.close(timeout=0.02)
        self.assertFalse(relay.closed)
        self.assertIsNone(relay.emit("incident_new", {"id": 2}))
        self.assertEqual(redis.xadd_calls, 1)

        redis.release.set()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        self.assertEqual(emitted, ["1-0"])
        relay.close(timeout=1)
        self.assertTrue(relay.closed)
        self.assertFalse(redis.closed)  # injected clients remain caller-owned

    def test_owned_redis_client_is_closed_once(self):
        client = Mock()
        fake_redis_module = types.SimpleNamespace(
            Redis=types.SimpleNamespace(from_url=Mock(return_value=client)))
        with patch.dict(sys.modules, {"redis": fake_redis_module}):
            relay = RedisStreamEventRelay()
        relay.close()
        relay.close()
        client.close.assert_called_once_with()
        self.assertTrue(relay.closed)

    def test_manager_retries_after_owned_redis_close_failure(self):
        client = Mock()
        client.close.side_effect = [OSError("temporary close failure"), None]
        fake_redis_module = types.SimpleNamespace(
            Redis=types.SimpleNamespace(from_url=Mock(return_value=client)))
        with patch.dict(sys.modules, {"redis": fake_redis_module}):
            relay = RedisStreamEventRelay()
        manager = ConnectionManager()
        manager._sio = relay
        with self.assertLogs("connection_manager", level="ERROR") as captured:
            with self.assertRaises(OSError):
                manager.shutdown(timeout=3)
        self.assertTrue(any(
            "Redis event relay shutdown failed" in message
            and "temporary close failure" in message
            for message in captured.output
        ))
        self.assertEqual(manager.lifecycle_state, "STOPPING")
        self.assertFalse(relay.closed)
        self.assertTrue(manager._thread.is_alive())

        manager.shutdown(timeout=3)
        self.assertEqual(manager.lifecycle_state, "STOPPED")
        self.assertTrue(relay.closed)
        self.assertEqual(client.close.call_count, 2)

    def test_manager_closes_shared_relay_once_after_shutdown(self):
        redis = Mock()
        relay = RedisStreamEventRelay(redis)
        manager = ConnectionManager()
        manager._sio = relay
        manager._rpc_event_relay = relay
        manager.shutdown(timeout=3)
        self.assertTrue(relay.closed)
        redis.close.assert_not_called()


class BridgeLifecycleTests(unittest.TestCase):
    def test_stop_during_batch_leaves_remaining_messages_pending(self):
        redis = Mock()
        sio = Mock()
        bridge = EventBridge(redis, sio)
        sio.emit.side_effect = lambda *a, **k: bridge.stop()
        batches = [("stream", [
            ("1-0", {"event": "incident_new", "data": '{"id":1}', "room": ""}),
            ("2-0", {"event": "incident_new", "data": '{"id":2}', "room": ""}),
        ])]
        processed = bridge._process_batch(batches)
        self.assertEqual(processed, 1)
        sio.emit.assert_called_once()
        self.assertEqual(redis.pipeline.call_count, 1)

    def test_start_is_idempotent(self):
        redis = Mock()
        bridge = EventBridge(redis, Mock())
        bridge.start()
        bridge.start()
        redis.xgroup_create.assert_called_once_with(
            bridge.stream, bridge.group, id="0-0", mkstream=True)



# ══ From test_stage5b_delta4d5d_d3d4.py ═════════════════════════════════════════════

class _DbShim:
    def __init__(self, path):
        self.path = path

    @contextlib.contextmanager
    def db_conn(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    @staticmethod
    def db_type():
        return "sqlite"

    @staticmethod
    def fetchone(conn, sql, params=()):
        row = conn.execute(sql, params).fetchone()
        return dict(row) if row else None


class CrashRestartAcceptanceTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX fcntl flock process lock")
    def test_owner_lock_is_released_after_abrupt_process_exit(self):
        from olt_service.lock import OwnershipLock

        with tempfile.TemporaryDirectory() as td:
            lock_path = str(Path(td) / "owner.lock")
            code = textwrap.dedent("""
                import sys, time
                from olt_service.lock import OwnershipLock
                lock = OwnershipLock(sys.argv[1])
                lock.acquire()
                print("READY", flush=True)
                time.sleep(60)
            """)
            env = dict(os.environ)
            env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
            proc = subprocess.Popen(
                [sys.executable, "-c", code, lock_path],
                cwd=str(ROOT), env=env, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True,
                encoding="utf-8",
            )
            try:
                self.assertEqual(proc.stdout.readline().strip(), "READY")
                contender = OwnershipLock(lock_path)
                with self.assertRaises(RuntimeError):
                    contender.acquire()
                proc.kill()
                proc.wait(timeout=5)

                # flock is kernel-owned: SIGKILL closes the fd and releases it.
                recovered = OwnershipLock(lock_path)
                recovered.acquire()
                recovered.release()
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_restart_marks_running_write_uncertain_and_never_replays(self):
        tmp = tempfile.TemporaryDirectory()
        shim = _DbShim(str(Path(tmp.name) / "journal.sqlite"))
        db_module = types.ModuleType("db")
        db_module.db_conn = shim.db_conn
        db_module.db_type = shim.db_type
        db_module.fetchone = shim.fetchone
        db_module.execute = lambda conn, sql, params=(): conn.execute(sql, params).lastrowid

        try:
            with patch.dict(sys.modules, {"db": db_module}):
                from olt_service.operation_journal import OperationJournal
                from olt_rpc.operations import OperationLedger

                journal_before_crash = OperationJournal()
                payload = {"serial": "ABC123", "target": "gpon-olt_1/1/1"}
                import hashlib
                fingerprint = hashlib.sha256(json.dumps(
                    payload, sort_keys=True, ensure_ascii=False,
                    separators=(",", ":")
                ).encode()).hexdigest()
                journal_before_crash.claim(
                    "restart-op-0001", fingerprint, "register",
                    {"olt": "OLT-A", "target": payload["target"]}
                )

                # A new service process initializes the same durable journal.
                journal_after_restart = OperationJournal()
                self.assertEqual(journal_after_restart.mark_interrupted(), 1)
                row = journal_after_restart.get("restart-op-0001")
                self.assertEqual(row["state"], "uncertain")
                self.assertEqual(row["result"]["state"], "uncertain")

                calls = []
                async def must_never_run():
                    calls.append("replayed")
                    raise AssertionError("uncertain write must not replay")

                async def verify():
                    ledger = OperationLedger(journal=journal_after_restart)
                    result = await ledger.execute(
                        "restart-op-0001", payload, must_never_run,
                        operation_type="register",
                        metadata={"olt": "OLT-A", "target": payload["target"]},
                    )
                    return result

                result = asyncio.run(verify())
                self.assertEqual(result["state"], "uncertain")
                self.assertEqual(calls, [])
        finally:
            tmp.cleanup()

    def test_new_bridge_consumer_reclaims_previous_consumers_pending_event(self):
        from olt_event_bridge import EventBridge

        class PendingRedis:
            def __init__(self):
                self.pending = [(
                    "44-0",
                    {"event": "incident_new", "data": '{"id":44}', "room": "operators"},
                )]
                self.claimed_by = None
                self.acked = []

            def xautoclaim(self, stream, group, consumer, **kwargs):
                self.claimed_by = consumer
                rows, self.pending = self.pending, []
                return ["0-0", rows, []]

            def pipeline(self, transaction=True):
                outer = self
                class Pipe:
                    def xack(self, *args):
                        outer.acked.append(("xack", args)); return self
                    def xdel(self, *args):
                        outer.acked.append(("xdel", args)); return self
                    def execute(self):
                        return [1, 1]
                return Pipe()

        redis = PendingRedis()
        sio = Mock()
        restarted = EventBridge(redis, sio, consumer="consumer-after-restart")
        claimed = restarted._claim_pending()
        self.assertEqual([row[0] for row in claimed], ["44-0"])
        self.assertEqual(redis.claimed_by, "consumer-after-restart")
        self.assertTrue(restarted.process(*claimed[0]))
        sio.emit.assert_called_once_with(
            "incident_new", {"id": 44, "_relay_event_id": "44-0"},
            to="operators",
        )
        self.assertEqual([row[0] for row in redis.acked], ["xack", "xdel"])

    def test_flask_unit_does_not_require_connection_service_runtime_directory(self):
        unit = (ROOT / "deploy" / "olt-man.service.example").read_text(encoding="utf-8")
        self.assertIn("ReadWritePaths=/opt/olt-man\n", unit)
        self.assertNotIn("/run/olt-connection", unit)

    def test_connection_service_systemd_policy_supports_restart_and_drain(self):
        unit = (ROOT / "deploy" / "olt-connection.service.example").read_text(encoding="utf-8")
        self.assertIn("ExecStart=/opt/olt-man/venv/bin/python -m olt_connection_service", unit)
        self.assertIn("Restart=on-failure", unit)
        self.assertIn("RuntimeDirectory=olt-connection", unit)
        self.assertIn("RuntimeDirectoryMode=0750", unit)
        self.assertIn("TimeoutStopSec=210", unit)
        self.assertIn("KillSignal=SIGTERM", unit)
        self.assertIn("KillMode=control-group", unit)

    def test_service_acquires_exclusive_lock_before_marking_journal_and_listening(self):
        source = (ROOT / "olt_connection_service.py").read_text(encoding="utf-8")
        acquire = source.index("ownership.acquire()")
        mark = source.index("journal.mark_interrupted")
        listen = source.index("await server.start()")
        self.assertLess(acquire, mark)
        self.assertLess(mark, listen)



if __name__ == '__main__':
    unittest.main()
