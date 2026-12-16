import asyncio
import unittest
from olt_priority_queue import (OltPriorityQueue, Priority, QueueFull,
                                QueueClosed, QueueReset, QueueWaitTimeout)


class PriorityQueueTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.q = OltPriorityQueue(max_pending=2, aging_seconds=.02)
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
        await asyncio.sleep(.08)
        c = await self.enqueue(lambda: self.add('new'), priority=Priority.CRITICAL)
        self.gate.set()
        await asyncio.gather(a,b,c)
        self.assertEqual(self.order, ['old','new'])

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
