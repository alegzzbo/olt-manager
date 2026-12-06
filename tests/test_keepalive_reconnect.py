import tests  # noqa: F401  (герметичная среда: tests/__init__.py)
import asyncio
import os
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from connection_manager import ConnectionManager, OltSession


def _make_session():
    sess = OltSession('10.0.0.1', 'u', 'p', 'Username:', 'Password:', '#', 'terminal length 0', 0)
    sess.connected = True
    sess.writer = Mock()
    sess.writer.write = Mock()
    sess.writer.drain = AsyncMock()
    sess.writer.close = Mock()
    sess.writer.transport = None
    sess.reader = Mock()
    return sess


class KeepaliveReconnectTests(unittest.TestCase):
    def test_cleanup_connection_does_not_cancel_current_ka_task(self):
        async def run():
            sess = _make_session()

            async def inside_ka():
                await sess._cleanup_connection()
                return asyncio.current_task().cancelling()

            sess._ka_task = asyncio.create_task(inside_ka())
            cancelling = await sess._ka_task
            self.assertEqual(cancelling, 0)
            self.assertIsNotNone(sess._ka_task)
            self.assertFalse(sess.connected)
            self.assertIsNone(sess.writer)

        asyncio.run(run())

    def test_cleanup_connection_cancels_external_ka_task(self):
        async def run():
            sess = _make_session()

            async def sleeper():
                await asyncio.sleep(60)

            task = asyncio.create_task(sleeper())
            sess._ka_task = task
            await sess._cleanup_connection()
            self.assertTrue(task.cancelled())
            self.assertIsNone(sess._ka_task)

        asyncio.run(run())

    def test_ka_ping_retries_once_on_single_timeout(self):
        async def run():
            sess = _make_session()
            sess.reader.read = AsyncMock(side_effect=[
                asyncio.TimeoutError(),
                b'\r\nOLT#',
                asyncio.TimeoutError(),
            ])
            ok = await sess._ka_ping()
            self.assertTrue(ok)
            self.assertTrue(sess.connected)
            self.assertEqual(sess.writer.write.call_count, 2)

        asyncio.run(run())

    def test_ka_ping_double_timeout_reconnects_when_enabled(self):
        async def run():
            sess = _make_session()
            sess.reader.read = AsyncMock(side_effect=asyncio.TimeoutError())
            sess.reconnect = AsyncMock(return_value=True)

            with patch('connection_manager._keepalive_reconnect_enabled', return_value=True):
                ok = await sess._ka_ping()

            self.assertFalse(ok)
            self.assertFalse(sess.connected)
            self.assertTrue(sess._last_error)
            sess.reconnect.assert_awaited_once()

        asyncio.run(run())

    def test_ka_ping_double_timeout_closes_socket_when_disabled(self):
        async def run():
            sess = _make_session()
            sess.reader.read = AsyncMock(side_effect=asyncio.TimeoutError())
            sess.reconnect = AsyncMock()
            sess._cleanup_connection = AsyncMock()

            with patch('connection_manager._keepalive_reconnect_enabled', return_value=False):
                ok = await sess._ka_ping()

            self.assertFalse(ok)
            self.assertFalse(sess.connected)
            self.assertTrue(sess._last_error)
            sess.reconnect.assert_not_awaited()
            sess._cleanup_connection.assert_awaited_once()

        asyncio.run(run())

    def test_ensure_pool_serializes_concurrent_calls(self):
        async def run():
            cm = ConnectionManager.__new__(ConnectionManager)
            cm._olt_pools = {}
            cm._pool_locks = {}

            started = asyncio.Event()
            release = asyncio.Event()
            created = []

            class FakePool:
                def __init__(self, *args):
                    created.append(self)

                async def start(self):
                    started.set()
                    await release.wait()

                async def stop(self):
                    pass

            with patch('connection_manager.OltPool', FakePool), \
                 patch('connection_manager.host_is_down', return_value=None):
                t1 = asyncio.create_task(cm._ensure_pool('10.0.0.1', 'u', 'p', 'U:', 'P:', '#', 'term'))
                await started.wait()
                t2 = asyncio.create_task(cm._ensure_pool('10.0.0.1', 'u', 'p', 'U:', 'P:', '#', 'term'))
                await asyncio.sleep(0.02)
                self.assertFalse(t2.done())
                release.set()
                p1, p2 = await asyncio.gather(t1, t2)

            self.assertIs(p1, p2)
            self.assertEqual(len(created), 1)

        asyncio.run(run())


if __name__ == '__main__':
    unittest.main()
