import asyncio
import unittest
import sys
import types
from types import MethodType, SimpleNamespace

from olt_priority_queue import OltPriorityQueue, Priority


class ConnectionManagerQueueIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_internal_jobs_use_background_but_explicit_write_jumps_queue(self):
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


if __name__ == '__main__':
    unittest.main()
