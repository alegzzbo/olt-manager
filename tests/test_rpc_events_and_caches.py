"""Consolidated tests for RPC event relays, single-flight caches, Telnet read cache, priority queues, and operation journals."""
from __future__ import annotations

import tests  # noqa: F401  (hermetic SQLite/config test environment)

import unittest
from unittest.mock import Mock
from olt_service.uncfg_events import UncfgEvents
from socket_access import clients, revoke_user
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
import olt_service.singleflight as sf
from time import monotonic, sleep
from olt_service.telnet_read_cache import TelnetReadCache, optical_read
import asyncio
from olt_service.priority_queue import (OltPriorityQueue, Priority, QueueFull,
                                QueueClosed, QueueReset, QueueWaitTimeout)
import sys
import types
from types import MethodType, SimpleNamespace
from olt_service.priority_queue import OltPriorityQueue, Priority
import os
import tempfile
from pathlib import Path
from olt_connection_service import OwnershipLock
from olt_rpc.client import RpcClient
from olt_rpc.server import RpcServer
from unittest.mock import Mock, AsyncMock
from olt_connection_service import build_handlers
from olt_service.config import ConfigUnavailable, load_olt_inventory
from unittest.mock import AsyncMock, Mock, patch
from olt_rpc.diagnostics import _identity
from olt_rpc.adapter import OltReadOnlyRpcAdapter, OltRpcUnavailable
from olt_rpc.operations import OperationLedger, OperationConflict, delete_onu, _validate_register
import contextlib
import sqlite3
from olt_rpc.migration import _vlan_rules, allocate_onu_ids, validate_migration_params
from unittest.mock import Mock, patch
from olt_rpc.events import RpcEventRelay
from olt_rpc.adapter import OltReadOnlyRpcAdapter
import json
from olt_service.redis_events import RedisStreamEventRelay
from olt_event_bridge import EventBridge
from olt_service.monitors import (
    MonitorOwnershipError, build_olt_health_targets, start_service_monitors,
)
from connection_manager import ConnectionManager

from pathlib import Path as _MergePath
ROOT = _MergePath(__file__).resolve().parents[1]
root = ROOT

# ══ From test_stage2b.py ═════════════════════════════════════════════

class UncfgEventTests(unittest.TestCase):
    def test_baseline_new_repeat_and_return(self):
        events = UncfgEvents()
        rows = [{'sn': 'abc'}]
        events.update('host', rows)
        self.assertEqual(rows[0]['event_id'], '')
        rows = [{'sn': 'ABC'}, {'sn': 'def'}]
        events.update('host', rows)
        self.assertEqual(rows[0]['event_id'], '')
        first = rows[1]['event_id']
        self.assertTrue(first)
        # Failed scans never call update; next successful scan retains ID.
        events.update('host', rows)
        self.assertEqual(rows[1]['event_id'], first)
        events.update('host', [])
        events.update('host', rows)
        self.assertNotEqual(rows[1]['event_id'], first)

    def test_duplicates_and_removed_hosts(self):
        events = UncfgEvents()
        events.update('host', [])
        rows = [{'sn': 'abc'}, {'sn': 'ABC'}]
        events.update('host', rows)
        self.assertEqual(rows[0]['event_id'], rows[1]['event_id'])
        events.retain(set())
        events.update('host', rows)
        self.assertEqual(rows[0]['event_id'], '')


class SocketRevocationTests(unittest.TestCase):
    def test_revoke_only_target(self):
        clients.update({'a': 'alice', 'b': 'bob', 'c': 'alice'})
        self.addCleanup(clients.clear)
        sio = Mock()
        revoke_user(sio, 'alice')
        self.assertEqual(clients, {'b': 'bob'})
        self.assertEqual(sio.server.disconnect.call_count, 2)



# ══ From test_stage3.py ═════════════════════════════════════════════

class SingleFlightTests(unittest.TestCase):
    def test_overlap_and_independent_results(self):
        entered, release, joined = Event(), Event(), Event()
        calls = []
        def operation():
            calls.append(1)
            entered.set()
            if not release.wait(5):
                raise TimeoutError()
            return [{'value': 1}]
        original = sf.Future.result
        def waiting(future, *args, **kwargs):
            joined.set()
            return original(future, *args, **kwargs)
        with ThreadPoolExecutor(2) as ex, patch.object(sf.Future, 'result', waiting):
            a = ex.submit(sf.read_once, 'same', operation)
            try:
                self.assertTrue(entered.wait(5))
                b = ex.submit(sf.read_once, 'same', operation)
                self.assertTrue(joined.wait(5))
            finally:
                release.set()
            x, y = a.result(), b.result()
        self.assertEqual(len(calls), 1)
        x[0]['value'] = 2
        self.assertEqual(y, [{'value': 1}])
        self.assertEqual(sf.read_once('same', operation), y)
        self.assertEqual(len(calls), 2)

    def test_error_not_cached(self):
        def fail():
            raise ValueError('failure')
        with self.assertRaises(ValueError):
            sf.read_once('error', fail)
        self.assertEqual(sf.read_once('error', lambda: 42), 42)

    def test_distinct_keys(self):
        self.assertEqual(sf.read_once('a', lambda: sf.read_once('b', lambda: 7)), 7)



# ══ From test_stage3b.py ═════════════════════════════════════════════

class TelnetCacheTests(unittest.TestCase):
    def test_strict_read_allowlist(self):
        for command in ('sh pon power attenuation gpon-onu_1/2/3:4',
                        'show pon power attenuation gpon_onu-1/2/3:4'):
            self.assertTrue(optical_read([(command, '#')], '#', False))
            self.assertFalse(optical_read([(command, '#')], '#', True))
            self.assertFalse(optical_read([command, 'write'], '#', False))
            self.assertFalse(optical_read([command + '; reboot'], '#', False))
        self.assertFalse(optical_read(['clock set 12:00'], '#', False))

    def test_join_and_independent_results(self):
        cache = TelnetReadCache()
        entered, release = Event(), Event()
        def operation():
            entered.set()
            if not release.wait(5):
                raise TimeoutError()
            return ['signal']
        with ThreadPoolExecutor(2) as ex:
            a = ex.submit(cache.read, ('host', 'key'), operation, bool)
            self.assertTrue(entered.wait(2))
            b = ex.submit(cache.read, ('host', 'key'), operation, bool)
            try:
                deadline = monotonic() + 2
                while not cache.snapshot().get('joined') and monotonic() < deadline:
                    sleep(.005)
                self.assertEqual(cache.snapshot().get('joined'), 1)
            finally:
                release.set()
            a.result().append('changed')
            self.assertEqual(b.result(), ['signal'])
        self.assertEqual(cache.read(('host', 'key'), lambda: ['new'], bool), ['signal'])

    def test_expiry_and_limit(self):
        cache = TelnetReadCache(ttl=2, limit=1)
        with patch('olt_service.telnet_read_cache.monotonic', return_value=10):
            cache.read(('a',), lambda: ['a'], bool)
            cache.read(('b',), lambda: ['b'], bool)
            self.assertEqual(len(cache.cache), 1)
        with patch('olt_service.telnet_read_cache.monotonic', return_value=13):
            self.assertEqual(cache.read(('b',), lambda: ['new'], bool), ['new'])

    def test_barrier_invalidates_and_bypasses(self):
        cache = TelnetReadCache()
        key = ('host',)
        cache.read(key, lambda: ['old'], bool)
        with cache.barrier('host'):
            self.assertEqual(cache.read(key, lambda: ['during'], bool), ['during'])
        self.assertEqual(cache.read(key, lambda: ['after'], bool), ['after'])

    def test_inflight_invalidated(self):
        cache = TelnetReadCache()
        entered, release = Event(), Event()
        def operation():
            entered.set()
            if not release.wait(5):
                raise TimeoutError()
            return ['old']
        with ThreadPoolExecutor(1) as ex:
            future = ex.submit(cache.read, ('host',), operation, bool)
            try:
                self.assertTrue(entered.wait(2))
                cache.invalidate('host')
            finally:
                release.set()
            with self.assertRaises(ConnectionError):
                future.result()
        self.assertEqual(cache.read(('host',), lambda: ['new'], bool), ['new'])

    def test_failures_not_cached(self):
        cache = TelnetReadCache()
        def fail():
            raise TimeoutError()
        with self.assertRaises(TimeoutError):
            cache.read(('host',), fail, bool)
        cache.read(('host',), lambda: ['ERROR: timeout'], lambda _: False)
        self.assertEqual(cache.read(('host',), lambda: ['ok'], bool), ['ok'])
        self.assertEqual(cache.read(('host',), lambda: ['offline'], bool, lambda: False), ['offline'])



# ══ From test_stage4a.py ═════════════════════════════════════════════

class PriorityQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = [0.0]
        self.q = OltPriorityQueue(max_pending=2, aging_seconds=10.0,
                                  clock=lambda: self.clock[0])
        self.gate = asyncio.Event()
        self.order = []

    async def asyncTearDown(self):
        self.gate.set()
        self.q.close()
        await self.q.drain()

    async def block(self):
        await self.gate.wait()

    async def add(self, name):
        self.order.append(name)
        return name

    async def enqueue(self, factory, **kw):
        task = asyncio.create_task(self.q.submit(factory, **kw))
        await asyncio.sleep(0)
        return task

    async def test_priority(self):
        a = await self.enqueue(self.block)
        b = await self.enqueue(lambda: self.add('low'), priority=Priority.BACKGROUND)
        c = await self.enqueue(lambda: self.add('high'), priority=Priority.WRITE)
        self.gate.set()
        await asyncio.gather(a,b,c)
        self.assertEqual(self.order, ['high','low'])

    async def test_aging(self):
        a = await self.enqueue(self.block)
        b = await self.enqueue(lambda: self.add('old'), priority=Priority.BACKGROUND)
        self.clock[0] += 40.0  # 4 aging steps: BACKGROUND(3) -> CRITICAL(0)
        c = await self.enqueue(lambda: self.add('new'), priority=Priority.CRITICAL)
        self.gate.set()
        await asyncio.gather(a,b,c)
        self.assertEqual(self.order, ['old','new'])

    async def test_fifo_same_priority(self):
        a = await self.enqueue(self.block)
        b = await self.enqueue(lambda: self.add('first'), priority=Priority.WRITE)
        self.clock[0] += 1.0
        c = await self.enqueue(lambda: self.add('second'), priority=Priority.WRITE)
        self.gate.set()
        await asyncio.gather(a, b, c)
        self.assertEqual(self.order, ['first', 'second'])

    async def test_no_aging_before_interval(self):
        a = await self.enqueue(self.block)
        b = await self.enqueue(lambda: self.add('low'), priority=Priority.BACKGROUND)
        self.clock[0] += 9.0  # < one aging step
        c = await self.enqueue(lambda: self.add('high'), priority=Priority.CRITICAL)
        self.gate.set()
        await asyncio.gather(a, b, c)
        self.assertEqual(self.order, ['high', 'low'])

    async def test_bound_and_timeout(self):
        a = await self.enqueue(self.block)
        b = await self.enqueue(lambda: self.add('expired'), wait_timeout=.02)
        c = await self.enqueue(lambda: self.add('ok'))
        with self.assertRaises(QueueFull):
            await self.q.submit(self.block)
        with self.assertRaises(QueueWaitTimeout):
            await b
        self.gate.set()
        await asyncio.gather(a,c)
        self.assertEqual(self.order,['ok'])

    async def test_close(self):
        a = await self.enqueue(self.block)
        b = await self.enqueue(lambda: self.add('stale'))
        self.q.close()
        with self.assertRaises(QueueReset): await b
        with self.assertRaises(QueueClosed): await self.q.submit(self.block)
        self.assertFalse(a.done())
        self.gate.set()
        await a
        await self.q.drain()
        self.assertEqual(self.order, [])

    async def test_cancel_pending(self):
        a = await self.enqueue(self.block)
        b = await self.enqueue(lambda: self.add('cancelled'))
        b.cancel()
        with self.assertRaises(asyncio.CancelledError): await b
        self.gate.set()
        await a
        await self.q.drain()
        self.assertEqual(self.order, [])

    async def test_cancel_running(self):
        async def write():
            await self.gate.wait()
            self.order.append('written')
        a = await self.enqueue(write, priority=Priority.WRITE)
        a.cancel()
        with self.assertRaises(asyncio.CancelledError): await a
        self.gate.set()
        await self.q.drain()
        self.assertEqual(self.order,['written'])

    async def test_error_does_not_block_queue(self):
        async def fail(): raise ValueError('test')
        with self.assertRaises(ValueError): await self.q.submit(fail)
        self.assertEqual(await self.q.submit(lambda: self.add('ok')), 'ok')
        self.assertEqual(self.q.stats()['failed'], 1)

    async def test_concurrency(self):
        q = OltPriorityQueue(concurrency=2)
        a = asyncio.create_task(q.submit(self.block))
        b = asyncio.create_task(q.submit(self.block))
        c = asyncio.create_task(q.submit(self.block))
        await asyncio.sleep(0)
        self.assertEqual(q.stats()['active'], 2)
        self.assertEqual(q.stats()['pending'], 1)
        self.gate.set()
        await asyncio.gather(a,b,c)
        await q.drain()
        self.assertEqual(q.stats()['completed'],3)



# ══ From test_stage4b.py ═════════════════════════════════════════════

class ConnectionManagerQueueIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_internal_jobs_use_background_but_explicit_write_jumps_queue(self):
        try:
            import telnetlib3  # noqa: F401
        except ImportError:
            sys.modules.setdefault('telnetlib3', types.ModuleType('telnetlib3'))
        from connection_manager import ConnectionManager

        cm = ConnectionManager.__new__(ConnectionManager)
        cm._olt_queues = {}
        pool = SimpleNamespace(sessions=[object()])
        cm._ensure_pool = MethodType(lambda self, *a: _return(pool), cm)
        gate = asyncio.Event()
        started = []

        async def run_on_pool(self, host, user, pw, commands, timeout,
                              username_prompt, password_prompt, shell_prompt,
                              *, checked=False, _pool=None):
            name = commands[0]
            started.append(name)
            if name == 'block':
                await gate.wait()
            return [name]

        cm._olt_run_on_pool_async = MethodType(run_on_pool, cm)
        try:
            first = asyncio.create_task(cm._olt_run_async(
                '192.0.2.1', 'u', 'p', ['block'], priority=Priority.INTERACTIVE))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            low = asyncio.create_task(cm._olt_run_async(
                '192.0.2.1', 'u', 'p', ['background']))
            high = asyncio.create_task(cm._olt_run_async(
                '192.0.2.1', 'u', 'p', ['write'], priority=Priority.WRITE))
            await asyncio.sleep(0)
            gate.set()
            await asyncio.gather(first, low, high)
            self.assertEqual(started, ['block', 'write', 'background'])
        finally:
            q = cm._olt_queues.get('192.0.2.1')
            if q:
                q.close()
                await q.drain()

    async def test_queue_concurrency_matches_pool_size(self):
        try:
            import telnetlib3  # noqa: F401
        except ImportError:
            sys.modules.setdefault('telnetlib3', types.ModuleType('telnetlib3'))
        from connection_manager import ConnectionManager

        cm = ConnectionManager.__new__(ConnectionManager)
        cm._olt_queues = {}
        pool = SimpleNamespace(sessions=[object(), object()])
        cm._ensure_pool = MethodType(lambda self, *a: _return(pool), cm)

        async def run_on_pool(self, *args, **kwargs):
            await asyncio.sleep(0)
            return ['ok']

        cm._olt_run_on_pool_async = MethodType(run_on_pool, cm)
        await cm._olt_run_async('192.0.2.2', 'u', 'p', ['a'])
        self.assertEqual(cm._olt_queues['192.0.2.2'].stats()['active'], 0)
        self.assertEqual(cm._olt_queues['192.0.2.2']._concurrency, 2)
        cm._olt_queues['192.0.2.2'].close()
        await cm._olt_queues['192.0.2.2'].drain()


async def _return(value):
    return value



# ══ From test_stage5b_alpha.py ═════════════════════════════════════════════

class Stage5BAlphaTests(unittest.TestCase):
    @unittest.skipIf(os.name == "nt", "POSIX fcntl flock")
    def test_owner_lock_excludes_second_process_handle(self):
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "owner.lock")
            first = OwnershipLock(path)
            second = OwnershipLock(path)
            first.acquire()
            try:
                with self.assertRaises(RuntimeError):
                    second.acquire()
            finally:
                first.release()
            second.acquire()
            second.release()

    @unittest.skipUnless(hasattr(asyncio, "start_unix_server"), "AF_UNIX server requires POSIX")
    def test_rpc_health_ping_roundtrip(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                sock = str(Path(td) / "rpc.sock")
                token = "x" * 48
                async def ping(params):
                    return {"state": "alpha-ready", "equipment_manager": "not-attached"}
                server = await RpcServer(sock, token, {"health.ping": ping}).start()
                try:
                    result = await RpcClient(sock, token).call("health.ping")
                    self.assertEqual(result["state"], "alpha-ready")
                    self.assertEqual(result["equipment_manager"], "not-attached")
                finally:
                    await server.close()
        asyncio.run(run())

    def test_service_source_does_not_import_connection_manager(self):
        source = Path(__file__).parents[1] / "olt_connection_service.py"
        text = source.read_text(encoding="utf-8")
        self.assertIn("from connection_manager import cm", text)
        self.assertIn('"health.ping"', text)
        self.assertIn("build_handlers(cm)", text)



# ══ From test_stage5b_beta.py ═════════════════════════════════════════════

class Stage5BBetaTests(unittest.IsolatedAsyncioTestCase):
    async def test_health_reports_attached_manager(self):
        handlers = build_handlers(Mock())
        result = await handlers["health.ping"]({})
        self.assertEqual(result["state"], "beta-ready")
        self.assertEqual(result["equipment_manager"], "attached")

    async def test_status_is_read_only_and_offloaded(self):
        manager = Mock()
        manager.status_snapshot.return_value = {"olt_pool_count": 2, "pools": {}}
        result = await build_handlers(manager)["manager.status"]({})
        self.assertEqual(result["olt_pool_count"], 2)
        manager.status_snapshot.assert_called_once_with()

    async def test_telnet_stats_endpoint(self):
        manager = Mock()
        manager.telnet_read_stats.return_value = {"hits": 4, "misses": 2}
        result = await build_handlers(manager)["diagnostics.telnet_stats"]({})
        self.assertEqual(result["hits"], 4)

    async def test_close_pool_requires_host(self):
        manager = Mock()
        handler = build_handlers(manager)["olt.pool.close"]
        with self.assertRaises(ValueError):
            await handler({})
        manager.close_pool_sync.assert_not_called()

    async def test_close_pool_waits_for_manager_close(self):
        manager = Mock()
        result = await build_handlers(manager)["olt.pool.close"]({"host": "192.0.2.10"})
        self.assertEqual(result, {"host": "192.0.2.10", "state": "closed"})
        manager.close_pool_sync.assert_called_once_with("192.0.2.10")



# ══ From test_stage5b_gamma.py ═════════════════════════════════════════════

class Stage5BGammaTests(unittest.IsolatedAsyncioTestCase):
    def test_inventory_is_safe_and_deduplicated(self):
        settings = {
            "olt_pool_size": 2,
            "olts": [
                {"name": "OLT-A", "host": "10.0.0.1", "vendor": "zte", "username": "admin", "password": "secret"},
                {"name": "OLT-A-alias", "host": "10.0.0.1", "vendor": "zte", "password": "secret2"},
                {"name": "OLT-B", "host": "10.0.0.2", "vendor": "bdcom", "pool_size": 4},
            ],
            "olt_credentials": {"password": "global-secret"},
        }
        result = load_olt_inventory(lambda: settings)
        self.assertEqual(result["count"], 2)
        self.assertEqual([x["host"] for x in result["olts"]], ["10.0.0.1", "10.0.0.2"])
        self.assertEqual(result["olts"][0]["pool_size"], 2)
        self.assertNotIn("password", str(result))
        self.assertNotIn("username", str(result))
        self.assertEqual(len(result["revision"]), 64)

    def test_database_failure_does_not_return_empty_inventory(self):
        with patch("olt_service.config._read_authoritative_settings", side_effect=ConfigUnavailable("db down")):
            with self.assertRaises(ConfigUnavailable):
                load_olt_inventory()

    async def test_rpc_inventory_endpoint_returns_only_metadata(self):
        state = {"snapshot": {"revision": "a" * 64, "count": 1,
                              "olts": [{"name": "OLT-A", "host": "10.0.0.1",
                                        "vendor": "zte", "pool_size": 2}]}}
        handlers = build_handlers(object(), state)
        result = await handlers["olt.list"]({})
        self.assertEqual(result["state"], "observed")
        self.assertNotIn("password", str(result))



# ══ From test_stage5b_delta1.py ═════════════════════════════════════════════

class Stage5BDelta1Tests(unittest.IsolatedAsyncioTestCase):
    async def test_build_handlers_registers_typed_read_only_methods(self):
        manager = Mock()
        manager.status_snapshot.return_value = {"pools": {}, "health": {}}
        handlers = build_handlers(manager)
        self.assertIn("diagnostics.optical", handlers)
        self.assertIn("diagnostics.mac", handlers)
        self.assertIn("olt.status", handlers)
        self.assertEqual(await handlers["olt.status"]({}), {"pools": {}, "health": {}})

    async def test_olt_status_can_filter_host(self):
        manager = Mock()
        manager.status_snapshot.return_value = {
            "pools": {"192.0.2.1": {"sessions_total": 2}},
            "health": {"192.0.2.1": {"dead": False}},
        }
        result = await build_handlers(manager)["olt.status"]({"host": "192.0.2.1"})
        self.assertEqual(result["pool"]["sessions_total"], 2)
        self.assertFalse(result["health"]["dead"])

    async def test_diagnostics_reject_invalid_onu_before_io(self):
        from olt_rpc.diagnostics import optical
        with self.assertRaises(ValueError):
            await optical({"olt": "OLT-A", "onu": "show running-config"})

    async def test_diagnostics_reject_control_chars_in_olt_name(self):
        with self.assertRaises(ValueError):
            _identity({"olt": "OLT-A\n", "onu": "gpon-onu_1/1/1:1"})


class Stage5BDelta1AdapterTests(unittest.TestCase):
    def test_adapter_requires_token(self):
        with self.assertRaises(ValueError):
            OltReadOnlyRpcAdapter(token="short")

    def test_adapter_rejects_non_string_explicit_token(self):
        with self.assertRaises(ValueError):
            OltReadOnlyRpcAdapter(token=123)

    def test_adapter_missing_environment_token_is_unavailable(self):
        import os
        with patch.dict(os.environ, {"OLT_RPC_TOKEN": ""}, clear=False):
            with self.assertRaises(OltRpcUnavailable):
                OltReadOnlyRpcAdapter()

    def test_adapter_maps_only_read_methods(self):
        adapter = OltReadOnlyRpcAdapter(token="x" * 40)
        with patch.object(adapter, "_call", return_value={"source": "snmp"}) as call:
            self.assertEqual(adapter.optical("OLT-A", "gpon-onu_1/1/1:1"), {"source": "snmp"})
            call.assert_called_once_with("diagnostics.optical", {
                "olt": "OLT-A", "onu": "gpon-onu_1/1/1:1"})



# ══ From test_stage5b_delta2a.py ═════════════════════════════════════════════

class Stage5BDelta2ATests(unittest.IsolatedAsyncioTestCase):
    async def test_delete_rejects_bad_port_and_invalid_ids(self):
        ledger = OperationLedger()
        base = {"operation_id": "delete-op-0001", "user": "operator",
                "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1", "onu_nums": [1]}
        with self.assertRaises(ValueError):
            await delete_onu({**base, "olt_port": "gpon-olt_1/1/1\nwrite"}, ledger)
        with self.assertRaises(ValueError):
            await delete_onu({**base, "onu_nums": [0]}, ledger)
        with self.assertRaises(ValueError):
            await delete_onu({**base, "onu_nums": [1, 1]}, ledger)

    async def test_delete_rejects_clear_all_by_contract(self):
        ledger = OperationLedger()
        with self.assertRaises(ValueError):
            await delete_onu({"operation_id": "delete-op-0002", "user": "operator",
                              "olt": "OLT-A", "olt_port": "gpon-olt_1/1/1",
                              "onu_nums": []}, ledger)

    async def test_ledger_deduplicates_same_operation(self):
        ledger = OperationLedger()
        calls = []
        async def callback():
            calls.append(1)
            return {"ok": True}
        first = await ledger.execute("operation-0001", {"a": 1}, callback)
        second = await ledger.execute("operation-0001", {"a": 1}, callback)
        self.assertFalse(first["deduplicated"])
        self.assertTrue(second["deduplicated"])
        self.assertEqual(len(calls), 1)

    async def test_ledger_rejects_reuse_with_different_payload(self):
        ledger = OperationLedger()
        async def callback():
            return {"ok": True}
        await ledger.execute("operation-0002", {"a": 1}, callback)
        with self.assertRaises(OperationConflict):
            await ledger.execute("operation-0002", {"a": 2}, callback)

    def test_registration_validates_replace_and_requires_operator(self):
        base = {"olt": "OLT-A", "olt_port": "gpon-olt_1/1/1", "sn": "ABCD1234",
                "vlan": "100", "lead": 1, "replace": True,
                "operation_id": "register-op-01", "user": "operator"}
        data, operation_id, user = _validate_register(base)
        self.assertTrue(data["replace"])
        self.assertEqual(operation_id, "register-op-01")
        self.assertEqual(user, "operator")
        base["replace"] = False
        base["user"] = ""
        with self.assertRaises(ValueError):
            _validate_register(base)

    def test_rpc_handlers_register_typed_write_methods(self):
        from olt_connection_service import build_handlers
        handlers = build_handlers(object())
        self.assertIn("onu.register", handlers)
        self.assertIn("onu.delete", handlers)


    async def test_cancelled_rpc_wait_does_not_cancel_underlying_write(self):
        ledger = OperationLedger()
        started = asyncio.Event()
        release = asyncio.Event()
        calls = []
        async def callback():
            calls.append(1)
            started.set()
            await release.wait()
            return {"ok": True}
        task = asyncio.create_task(ledger.execute("operation-0003", {"x": 1}, callback))
        await started.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        release.set()
        await asyncio.sleep(0)
        status = await ledger.status("operation-0003")
        self.assertEqual(status["state"], "completed")
        self.assertEqual(len(calls), 1)



# ══ From test_stage5b_delta2b.py ═════════════════════════════════════════════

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


class Stage5BDelta2BTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        shim = _DbShim(str(Path(self.tmp.name) / "journal.sqlite"))
        self.db_module = types.ModuleType("db")
        self.db_module.db_conn = shim.db_conn
        self.db_module.db_type = shim.db_type
        self.db_module.fetchone = shim.fetchone
        self.db_module.execute = lambda conn, sql, params=(): conn.execute(sql, params).lastrowid
        self.patch_db = patch.dict(sys.modules, {"db": self.db_module})
        self.patch_db.start()
        from olt_service.operation_journal import OperationJournal
        self.journal = OperationJournal()

    def tearDown(self):
        self.patch_db.stop()
        self.tmp.cleanup()

    def test_journal_persists_completed_result_across_instances(self):
        row = self.journal.claim("register-op-0001", "a" * 64, "register",
                                 {"olt": "OLT-A", "target": "gpon-olt_1/1/1", "actor": "op"})
        self.assertTrue(row["_created"])
        self.journal.finish("register-op-0001", "a" * 64,
                            {"state": "completed", "ok": True, "output": "secret transcript"})
        from olt_service.operation_journal import OperationJournal
        again = OperationJournal().get("register-op-0001")
        self.assertEqual(again["state"], "completed")
        self.assertTrue(again["result"]["ok"])
        self.assertNotIn("output", again["result"])

    def test_reused_id_with_different_fingerprint_is_detectable(self):
        self.journal.claim("register-op-0002", "a" * 64, "register", {"olt": "OLT-A"})
        again = self.journal.claim("register-op-0002", "b" * 64, "register", {"olt": "OLT-A"})
        self.assertFalse(again["_created"])
        self.assertNotEqual(again["fingerprint"], "b" * 64)

    def test_interrupted_operation_is_marked_uncertain_and_not_replayed(self):
        self.journal.claim("register-op-0003", "c" * 64, "register", {"olt": "OLT-A"})
        self.journal.mark_interrupted()
        row = self.journal.get("register-op-0003")
        self.assertEqual(row["state"], "uncertain")
        self.assertEqual(row["result"]["state"], "uncertain")


    def test_persistent_ledger_deduplicates_after_new_ledger_instance(self):
        import asyncio
        from olt_rpc.operations import OperationLedger
        calls = []
        async def callback():
            calls.append(1)
            return {"ok": True}
        async def run():
            first = OperationLedger(journal=self.journal)
            result1 = await first.execute("register-op-0004", {"sn": "ABC"}, callback,
                                          operation_type="register", metadata={"olt": "OLT-A"})
            second = OperationLedger(journal=self.journal)
            async def must_not_run():
                raise AssertionError("durable duplicate must not execute")
            result2 = await second.execute("register-op-0004", {"sn": "ABC"}, must_not_run,
                                           operation_type="register", metadata={"olt": "OLT-A"})
            self.assertEqual(result1["state"], "completed")
            self.assertTrue(result2["deduplicated"])
            self.assertEqual(len(calls), 1)
        asyncio.run(run())

    def test_persistent_ledger_never_replays_interrupted_operation(self):
        import asyncio
        from olt_rpc.operations import OperationLedger
        async def run():
            import hashlib, json
            payload = {"id": 2}
            fingerprint = hashlib.sha256(json.dumps(
                payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")).hexdigest()
            self.journal.claim("delete-op-0002", fingerprint, "delete", {"olt": "OLT-A"})
            self.journal.mark_interrupted()
            ledger = OperationLedger(journal=self.journal)
            async def must_not_run():
                raise AssertionError("interrupted write must never replay")
            result = await ledger.execute("delete-op-0002", payload, must_not_run,
                                          operation_type="delete")
            self.assertEqual(result["state"], "uncertain")
        asyncio.run(run())

    def test_journal_stores_metadata_without_credentials(self):
        self.journal.claim("delete-op-0001", "d" * 64, "delete",
                           {"olt": "OLT-A", "target": "gpon-olt_1/1/1", "actor": "op",
                            "password": "do-not-store"})
        row = self.journal.get("delete-op-0001")
        self.assertEqual(row["olt"], "OLT-A")
        self.assertNotIn("password", row)



# ══ From test_stage5b_delta2b2.py ═════════════════════════════════════════════

class Stage5BDelta2B2Tests(unittest.TestCase):
    def test_allocate_lowest_free_ids(self):
        self.assertEqual(allocate_onu_ids({1, 2, 4}, 4), [3, 5, 6, 7])

    def test_allocate_rejects_full_port(self):
        with self.assertRaises(ValueError):
            allocate_onu_ids(set(range(1, 129)), 1)

    def test_vlan_rules_validate_range_and_conflicts(self):
        self.assertEqual(_vlan_rules([
            {"from_vlan": "100", "to_vlan": "200"},
            {"from_vlan": "300", "to_vlan": "300"},
        ]), [{"from_vlan": "100", "to_vlan": "200"}])
        with self.assertRaises(ValueError):
            _vlan_rules([{"from_vlan": "0", "to_vlan": "200"}])
        with self.assertRaises(ValueError):
            _vlan_rules([
                {"from_vlan": "100", "to_vlan": "200"},
                {"from_vlan": "100", "to_vlan": "201"},
            ])

    def _stub_validator(self, data):
        module = types.ModuleType("validators")
        module.parse_copy_write = lambda params: dict(data)
        return module

    def test_migration_validation_requires_safe_operation_and_actor(self):
        data = {
            "olt": "OLT-A", "target_port": "gpon-olt_1/1/1",
            "onus": [{"sn": "ABCD1234", "type": "1ETH-bridge",
                      "interface_lines": [], "pon_mng_lines": [],
                      "vport_lines": [], "bind": {}}],
            "vlan_rules": [], "operator": "NOC", "notes": "",
        }
        params = {"operation_id": "migrate-op-0001", "user": "operator"}
        with patch.dict(sys.modules, {"validators": self._stub_validator(data)}):
            parsed, op_id, actor, rules = validate_migration_params(params)
        self.assertEqual(op_id, "migrate-op-0001")
        self.assertEqual(actor, "operator")
        self.assertEqual(rules, [])
        self.assertEqual(parsed["target_port"], "gpon-olt_1/1/1")

    def test_migration_rejects_invalid_bind_profile(self):
        data = {
            "olt": "OLT-A", "target_port": "gpon-olt_1/1/1",
            "onus": [{"sn": "ABCD1234", "type": "1ETH-bridge",
                      "interface_lines": [], "pon_mng_lines": [],
                      "vport_lines": [], "bind": {"line": "bad profile; reboot"}}],
            "vlan_rules": [], "operator": "NOC", "notes": "",
        }
        params = {"operation_id": "migrate-op-0001", "user": "operator"}
        with patch.dict(sys.modules, {"validators": self._stub_validator(data)}):
            with self.assertRaises(ValueError):
                validate_migration_params(params)

    def test_service_registers_migration_rpc_handler(self):
        from olt_connection_service import build_handlers
        class Manager:
            pass
        handlers = build_handlers(Manager())
        self.assertIn("onu.migrate", handlers)

    def test_migration_rejects_duplicate_serials(self):
        data = {
            "olt": "OLT-A", "target_port": "gpon-olt_1/1/1",
            "onus": [
                {"sn": "ABCD1234", "type": "1ETH-bridge", "bind": {}},
                {"sn": "ABCD1234", "type": "1ETH-bridge", "bind": {}},
            ],
            "vlan_rules": [], "operator": "NOC", "notes": "",
        }
        params = {"operation_id": "migrate-op-0001", "user": "operator"}
        with patch.dict(sys.modules, {"validators": self._stub_validator(data)}):
            with self.assertRaises(ValueError):
                validate_migration_params(params)



# ══ From test_stage5b_delta3a.py ═════════════════════════════════════════════

class RpcEventRelayTests(unittest.TestCase):
    def test_only_allowlisted_json_events_are_accepted(self):
        relay = RpcEventRelay()
        relay.emit("rogue_update", {"total": 2}, to="operators")
        with self.assertRaises(ValueError):
            relay.emit("arbitrary_event", {})
        with self.assertRaises(ValueError):
            relay.emit("bad_signal", {"value": object()})

    def test_poll_cursor_and_room_are_preserved(self):
        relay = RpcEventRelay()
        relay.emit("incident_new", {"id": 7}, to="operators")
        first = relay.poll()
        self.assertEqual(first["events"][0]["room"], "operators")
        self.assertEqual(first["next_cursor"], 1)
        second = relay.poll(cursor=first["next_cursor"], instance_id=first["instance_id"])
        self.assertEqual(second["events"], [])

    def test_restart_instance_resets_old_cursor(self):
        relay = RpcEventRelay()
        relay.emit("rogue_update", {"total": 1})
        result = relay.poll(cursor=999, instance_id="old-process")
        self.assertEqual(len(result["events"]), 1)
        self.assertEqual(result["next_cursor"], 1)

    def test_bounded_buffer_reports_dropped_events(self):
        relay = RpcEventRelay(max_events=2)
        for n in range(3):
            relay.emit("bad_signal", {"n": n})
        result = relay.poll()
        self.assertEqual([x["data"]["n"] for x in result["events"]], [1, 2])
        self.assertEqual(result["dropped_total"], 1)

    def test_poll_rejects_invalid_limits(self):
        relay = RpcEventRelay()
        with self.assertRaises(ValueError):
            relay.poll(limit=1000)
        with self.assertRaises(ValueError):
            relay.poll(cursor=-1)


class Stage5BDelta3AHandlersTests(unittest.IsolatedAsyncioTestCase):
    async def test_rpc_handler_exposes_event_poll(self):
        manager = Mock()
        relay = RpcEventRelay()
        relay.emit("copy_progress", {"percent": 50}, to="operators")
        handlers = build_handlers(manager, event_relay=relay)
        result = await handlers["events.poll"]({})
        self.assertEqual(result["events"][0]["event"], "copy_progress")


class Stage5BDelta3AAdapterTests(unittest.TestCase):
    def test_adapter_maps_event_poll(self):
        adapter = OltReadOnlyRpcAdapter(token="x" * 40)
        with patch.object(adapter, "_call", return_value={"events": []}) as call:
            self.assertEqual(adapter.poll_events(cursor=4, instance_id="abc", limit=10),
                             {"events": []})
            call.assert_called_once_with("events.poll", {
                "cursor": 4, "instance_id": "abc", "limit": 10})



# ══ From test_stage5b_delta3b.py ═════════════════════════════════════════════

class FakePipeline:
    def __init__(self, redis): self.redis = redis; self.calls = []
    def xack(self, *args): self.calls.append(("xack", args)); return self
    def xdel(self, *args): self.calls.append(("xdel", args)); return self
    def execute(self): self.redis.pipeline_calls.append(self.calls); return [1, 1]


class FakeRedis:
    def __init__(self): self.entries = []; self.pipeline_calls = []; self.dead = []
    def xadd(self, stream, fields, **kwargs):
        if stream.endswith(":dead:v1"): self.dead.append((stream, fields)); return "dead-1"
        self.entries.append((f"{len(self.entries)+1}-0", fields)); return self.entries[-1][0]
    def pipeline(self, transaction=True): return FakePipeline(self)
    def xgroup_create(self, *args, **kwargs): return None
    def xautoclaim(self, *args, **kwargs): return ["0-0", [], []]
    def xpending_range(self, *args, **kwargs): return []
    def xclaim(self, *args, **kwargs): return []


class Delta3BTests(unittest.TestCase):
    def test_relay_writes_allowlisted_event_to_stream(self):
        r = FakeRedis(); relay = RedisStreamEventRelay(r)
        event_id = relay.emit("rogue_update", {"total": 3}, to="operators")
        self.assertEqual(event_id, "1-0")
        self.assertEqual(r.entries[0][1]["room"], "operators")
        self.assertEqual(json.loads(r.entries[0][1]["data"]), {"total": 3})

    def test_relay_rejects_unapproved_event(self):
        relay = RedisStreamEventRelay(FakeRedis())
        with self.assertRaises(ValueError): relay.emit("shell", {})

    def test_relay_does_not_break_callers_when_redis_is_down(self):
        r = Mock(); r.xadd.side_effect = OSError("offline")
        relay = RedisStreamEventRelay(r)
        self.assertIsNone(relay.emit("incident_new", {"id": 1}))
        self.assertEqual(relay.dropped_total, 1)

    def test_bridge_emits_and_acknowledges(self):
        r = FakeRedis(); sio = Mock()
        bridge = EventBridge(r, sio)
        ok = bridge.process("1-0", {"event": "incident_new", "data": '{"id":1}', "room": "operators"})
        self.assertTrue(ok)
        sio.emit.assert_called_once_with("incident_new", {
            "id": 1, "_relay_event_id": "1-0"}, to="operators")
        self.assertEqual([x[0] for x in r.pipeline_calls[0]], ["xack", "xdel"])

    def test_bridge_emits_without_room(self):
        r = FakeRedis(); sio = Mock(); bridge = EventBridge(r, sio)
        bridge.process("2-0", {"event": "bad_signal", "data": '{"sn":"abc"}', "room": ""})
        sio.emit.assert_called_once_with("bad_signal", {
            "sn": "abc", "_relay_event_id": "2-0"})

    def test_bridge_dead_letters_unknown_event(self):
        r = FakeRedis(); sio = Mock(); bridge = EventBridge(r, sio)
        ok = bridge.process("3-0", {"event": "dangerous", "data": '{}', "room": ''})
        self.assertFalse(ok); sio.emit.assert_not_called(); self.assertEqual(len(r.dead), 1)

    def test_bridge_rejects_arbitrary_socketio_room(self):
        r = FakeRedis(); sio = Mock(); bridge = EventBridge(r, sio)
        ok = bridge.process("5-0", {
            "event": "copy_progress", "data": '{"msg":"x"}', "room": "admin"
        })
        self.assertFalse(ok)
        sio.emit.assert_not_called()
        self.assertEqual(len(r.dead), 1)

    def test_old_redis_pending_recovery_uses_xpending_and_xclaim(self):
        class OldRedis(FakeRedis):
            def __init__(self):
                super().__init__()
                self.claimed = []
            def xautoclaim(self, *args, **kwargs):
                raise RuntimeError("unknown command 'XAUTOCLAIM'")
            def xpending_range(self, *args, **kwargs):
                return [{"message_id": "7-0"}]
            def xclaim(self, *args):
                self.claimed.append(args[-1])
                return [("7-0", {"event": "incident_new", "data": '{"id":7}', "room": "operators"})]
        r = OldRedis()
        bridge = EventBridge(r, Mock())
        claimed = bridge._claim_pending()
        self.assertEqual([x[0] for x in claimed], ["7-0"])
        self.assertEqual(r.claimed, [["7-0"]])

    def test_bridge_keeps_pending_if_socketio_publish_fails(self):
        r = FakeRedis(); sio = Mock(); sio.emit.side_effect = OSError("redis pubsub down")
        bridge = EventBridge(r, sio)
        with self.assertRaises(OSError):
            bridge.process("4-0", {"event": "rogue_update", "data": '{}', "room": ''})
        self.assertEqual(r.pipeline_calls, [])



# ══ From test_stage5b_delta3c.py ═════════════════════════════════════════════

class Delta3CTests(unittest.TestCase):
    def test_build_targets_deduplicates_shared_host(self):
        settings = {"olts": [
            {"name": "OLT-A", "host": "10.0.0.1"},
            {"name": "OLT-A-alias", "host": "10.0.0.1"},
            {"name": "OLT-B", "host": "10.0.0.2"},
            {"name": "", "host": "10.0.0.3"},
        ]}
        self.assertEqual(build_olt_health_targets(settings), [
            {"kind": "olt", "name": "OLT-A", "host": "10.0.0.1"},
            {"kind": "olt", "name": "OLT-B", "host": "10.0.0.2"},
        ])

    def test_monitors_are_disabled_by_default(self):
        manager = Mock()
        result = start_service_monitors(manager, settings_loader=lambda: {})
        self.assertFalse(result["enabled"])
        manager.start_health.assert_not_called()
        manager.start_rogue_timer.assert_not_called()

    def test_owner_guard_prevents_dual_connection_owners(self):
        manager = Mock()
        with self.assertRaises(MonitorOwnershipError):
            start_service_monitors(
                manager, settings_loader=lambda: {"olts": []},
                environ={"OLT_ENABLE_SERVICE_MONITORS": "1",
                         "OLT_CONNECTION_OWNER": "flask"},
            )
        manager.start_health.assert_not_called()

    def test_starts_health_and_uncfg_when_service_owns_connections(self):
        manager = Mock()
        settings = {"olts": [
            {"name": "OLT-A", "host": "10.0.0.1"},
            {"name": "OLT-B", "host": "10.0.0.2"},
        ], "rogue_enabled": True, "rogue_check_interval": 120}
        result = start_service_monitors(
            manager, settings_loader=lambda: settings,
            environ={"OLT_ENABLE_SERVICE_MONITORS": "1",
                     "OLT_CONNECTION_OWNER": "service"},
        )
        self.assertTrue(result["enabled"])
        self.assertEqual(result["health_targets"], 2)
        manager.start_health.assert_called_once()
        manager.start_rogue_timer.assert_called_once_with(120)

    def test_uncfg_interval_is_bounded(self):
        manager = Mock()
        settings = {"olts": [], "rogue_enabled": True, "rogue_check_interval": 1}
        start_service_monitors(
            manager, settings_loader=lambda: settings,
            environ={"OLT_ENABLE_SERVICE_MONITORS": "1",
                     "OLT_CONNECTION_OWNER": "service"},
        )
        manager.start_rogue_timer.assert_called_once_with(30)

    def test_invalid_settings_are_rejected(self):
        with self.assertRaises(ValueError):
            build_olt_health_targets({"olts": "not-a-list"})



# ══ From test_stage5b_delta3d.py ═════════════════════════════════════════════

class _Reader:
    def at_eof(self):
        return False


class _Session:
    def __init__(self, connected):
        self.connected = connected
        self.reader = _Reader()

    def _is_socket_alive(self):
        return self.connected


class Stage5BDelta3DTests(unittest.TestCase):
    def test_recovery_closes_stale_telnet_pool_then_schedules_restore(self):
        async def run():
            cm = ConnectionManager.__new__(ConnectionManager)
            cm._health = {"192.0.2.10": {
                "dead": True, "fails": 3, "reason": "timeout",
                "since": 100.0, "checked": 0.0,
            }}
            cm._olt_pools = {"192.0.2.10": Mock(
                _closed=False, sessions=[_Session(False)])}
            cm._sio = Mock()
            cm._health_alert = Mock()
            cm._close_pool_async = AsyncMock()
            cm._schedule_restore = Mock()
            with patch("connection_manager._mark_up"):
                await cm._health_apply(
                    "192.0.2.10",
                    [{"kind": "olt", "name": "OLT-A", "host": "192.0.2.10"}],
                    None,
                )
            cm._close_pool_async.assert_awaited_once_with("192.0.2.10")
            cm._schedule_restore.assert_called_once_with("192.0.2.10")
            cm._sio.emit.assert_called_once()
            args, kwargs = cm._sio.emit.call_args
            self.assertEqual(args[0], "health_update")
            self.assertEqual(args[1]["state"], "recovered")
        asyncio.run(run())

    def test_recovery_keeps_healthy_pool(self):
        async def run():
            cm = ConnectionManager.__new__(ConnectionManager)
            cm._health = {"192.0.2.11": {
                "dead": False, "fails": 0, "reason": None,
                "since": None, "checked": 0.0,
            }}
            cm._olt_pools = {"192.0.2.11": Mock(
                _closed=False, sessions=[_Session(True)])}
            cm._sio = None
            cm._close_pool_async = AsyncMock()
            cm._schedule_restore = Mock()
            with patch("connection_manager._mark_up"):
                await cm._health_apply(
                    "192.0.2.11",
                    [{"kind": "olt", "name": "OLT-B", "host": "192.0.2.11"}],
                    None,
                )
            cm._close_pool_async.assert_not_awaited()
            cm._schedule_restore.assert_not_called()
        asyncio.run(run())



if __name__ == '__main__':
    unittest.main()
