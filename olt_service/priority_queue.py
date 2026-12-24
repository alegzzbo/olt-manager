"""Loop-local bounded admission queue. One instance per OLT/pool generation.
Running operations are never cancelled by queue reset or caller cancellation.
Callers must close admission and drain before destroying the underlying pool.
"""
import asyncio
from dataclasses import dataclass
from enum import IntEnum


class Priority(IntEnum):
    CRITICAL = 0
    WRITE = 1
    INTERACTIVE = 2
    BACKGROUND = 3


class QueueFull(RuntimeError): pass
class QueueClosed(RuntimeError): pass
class QueueReset(RuntimeError): pass
class QueueWaitTimeout(TimeoutError): pass


@dataclass(eq=False)
class _Job:
    priority: Priority
    submitted: float
    factory: object
    result: asyncio.Future
    timer: asyncio.TimerHandle | None = None
    started: bool = False


class OltPriorityQueue:
    def __init__(self, *, concurrency=1, max_pending=64, aging_seconds=5.0,
                 clock=None):
        if concurrency < 1 or max_pending < 1 or aging_seconds <= 0:
            raise ValueError('invalid queue limits')
        self._loop = asyncio.get_running_loop()
        # Injectable clock (tests): used for aging/ordering only; timeouts use the loop.
        self._now = clock or self._loop.time
        self._concurrency = concurrency
        self._max_pending = max_pending
        self._aging = aging_seconds
        self._pending = []
        self._active = set()
        self._closed = False
        self._idle = asyncio.Event()
        self._idle.set()
        self._stats = dict(submitted=0, started=0, completed=0, failed=0,
                           rejected=0, timed_out=0, cancelled=0, reset=0,
                           wait_seconds=0.0, run_seconds=0.0)

    def _check_loop(self):
        if asyncio.get_running_loop() is not self._loop:
            raise RuntimeError('queue belongs to another event loop')

    def stats(self):
        self._check_loop()
        return dict(self._stats, pending=len(self._pending), active=len(self._active), closed=self._closed)

    async def submit(self, factory, *, priority=Priority.INTERACTIVE, wait_timeout=30.0):
        self._check_loop()
        priority = Priority(priority)
        if wait_timeout <= 0:
            raise ValueError('wait_timeout must be positive')
        if self._closed or len(self._pending) >= self._max_pending:
            self._stats['rejected'] += 1
            if self._closed:
                raise QueueClosed('queue closed')
            raise QueueFull('queue full')
        job = _Job(priority, self._now(), factory, self._loop.create_future())
        self._stats['submitted'] += 1
        self._pending.append(job)
        self._idle.clear()
        job.timer = self._loop.call_later(wait_timeout, self._expire, job)
        self._dispatch()
        try:
            return await asyncio.shield(job.result)
        except asyncio.CancelledError:
            if not job.started and job in self._pending:
                self._pending.remove(job)
                job.timer.cancel()
                job.result.cancel()
                self._stats['cancelled'] += 1
                self._dispatch()
            else:
                # Retrieve eventual exception if caller has gone away.
                job.result.add_done_callback(self._consume)
            raise

    @staticmethod
    def _consume(future):
        if not future.cancelled():
            future.exception()

    def _expire(self, job):
        if job in self._pending:
            self._pending.remove(job)
            self._stats['timed_out'] += 1
            job.result.set_exception(QueueWaitTimeout('queue wait expired'))
            self._dispatch()

    def _dispatch(self):
        while not self._closed and self._pending and len(self._active) < self._concurrency:
            now = self._now()
            job = min(self._pending, key=lambda j: (max(0, int(j.priority) - int((now-j.submitted)/self._aging)), j.submitted))
            self._pending.remove(job)
            job.timer.cancel()
            job.started = True
            self._stats['started'] += 1
            self._stats['wait_seconds'] += now-job.submitted
            task = self._loop.create_task(self._run(job))
            self._active.add(task)
            task.add_done_callback(self._finished)
        if not self._pending and not self._active:
            self._idle.set()

    async def _run(self, job):
        start = self._loop.time()
        try:
            value = await job.factory()
        except asyncio.CancelledError:
            self._stats['failed'] += 1
            job.result.cancel()
            raise
        except Exception as exc:
            self._stats['failed'] += 1
            job.result.set_exception(exc)
        else:
            self._stats['completed'] += 1
            job.result.set_result(value)
        finally:
            self._stats['run_seconds'] += self._loop.time()-start

    def _finished(self, task):
        self._active.discard(task)
        self._consume(task)
        self._dispatch()

    def close(self):
        """Reject new work and invalidate pending work; active work drains."""
        self._check_loop()
        self._closed = True
        for job in self._pending:
            job.timer.cancel()
            job.result.set_exception(QueueReset('pool generation closed'))
            self._stats['reset'] += 1
        self._pending.clear()
        self._dispatch()

    async def drain(self):
        self._check_loop()
        await self._idle.wait()
