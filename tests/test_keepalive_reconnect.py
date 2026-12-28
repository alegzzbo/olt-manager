import tests  # noqa: F401  (герметичная среда: tests/__init__.py)
import asyncio
import os
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from connection_manager import BrasClient, ConnectionManager, OltPool, OltSession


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


class BrasKeepaliveTests(unittest.IsolatedAsyncioTestCase):
    async def test_eof_and_io_error_replace_keepalive_without_self_cancellation(self):
        for failure in ('', OSError('closed')):
            with self.subTest(failure=failure):
                client = BrasClient('bras.test', 'u', 'p', 'BRAS')
                client.connected = True
                client.writer = old_writer = Mock()
                client.reader = Mock(read=AsyncMock(side_effect=[failure]))
                new_reader = Mock(read=AsyncMock(side_effect=['Username:', 'Password:', '#', '#']))
                new_writer = Mock()
                # Only the old task should enter reconnect. The new one waits.
                async def sleep(_seconds, original=client, writer=old_writer):
                    if original.writer is not writer:
                        await asyncio.Event().wait()

                with patch('connection_manager.asyncio.sleep', sleep), \
                     patch('connection_manager.telnetlib3.open_connection',
                           AsyncMock(return_value=(new_reader, new_writer))) as connect:
                    old_task = client._ka_task = asyncio.create_task(client._keepalive())
                    await asyncio.wait_for(old_task, 1)
                    new_task = client._ka_task
                    try:
                        self.assertTrue(client.connected)
                        self.assertIs(client.writer, new_writer)
                        old_writer.close.assert_called_once()
                        connect.assert_awaited_once()
                        self.assertIsNot(old_task, new_task)
                        self.assertFalse(new_task.done())
                    finally:
                        await client.disconnect()
                        if new_task:
                            await asyncio.gather(new_task, return_exceptions=True)


class KeepaliveReconnectTests(unittest.TestCase):
    def test_warm_batch_drains_input_once_and_waits_for_each_prompt_without_pauses(self):
        async def run():
            with patch('connection_manager._get_olt_pool_size', return_value=1):
                pool = OltPool('olt.test', 'u', 'p', 'Username:', 'Password:', '#', '')
            sess = pool.sessions[0]
            sess.connected = True
            sess.writer = Mock(drain=AsyncMock())
            sess.reader = Mock()
            sess.reader.at_eof.return_value = False
            sess.reconnect = AsyncMock()
            commands = ['show clock', 'show saved-config', 'show version']
            chunks = [b'stale\r\n', asyncio.TimeoutError(),
                      b'one\r\n', b'OLT#', b'two\r\nOLT#', b'three\r\nOLT#']
            sess.reader.read = AsyncMock(side_effect=chunks)
            # Each send must follow the preceding prompt, with no extra input drain.
            reads_at_send = []
            sess.writer.write.side_effect = lambda _: reads_at_send.append(sess.reader.read.await_count)
            with patch.object(sess, '_is_socket_alive', return_value=True), \
                 patch('connection_manager.asyncio.sleep', new_callable=AsyncMock) as sleep:
                results = await pool.run_commands(commands, '#')
            self.assertEqual(results, ['one', 'two', 'three'])
            self.assertEqual(reads_at_send, [2, 4, 5])
            self.assertEqual(sess.writer.drain.await_count, len(commands))
            sess.reconnect.assert_not_awaited()
            sleep.assert_not_awaited()

        asyncio.run(run())

    def test_send_error_and_slow_command_do_not_log_payload(self):
        async def run():
            sess = _make_session()
            sess.reader.at_eof.return_value = False
            sess._read_until = AsyncMock(side_effect=OSError('private-value'))
            with patch.object(sess, '_is_socket_alive', return_value=True):
                with self.assertRaises(ConnectionError):
                    await sess.send('description private-value', '#', 1, checked=True, drain=False)
            pool = OltPool.__new__(OltPool)
            pool.host = 'olt.test'
            fake = Mock(connected=True, send=AsyncMock(return_value=''))
            with patch('connection_manager._monotime') as clock:
                clock.monotonic.side_effect = [0, 3]
                await pool._run_batch(fake, ['description private-value'], '#', 1, False)

        with self.assertLogs('connection_manager', 'INFO') as logs:
            asyncio.run(run())
        text = '\n'.join(logs.output)
        self.assertIn('OSError', text)
        self.assertIn('slow command', text)
        self.assertNotIn('private-value', text)

    def test_prompt_timeout_does_not_log_response_tail(self):
        sess = _make_session()

        async def delayed_read(size):
            if sess.reader.read.await_count == 1:
                return b'private-value'
            await asyncio.sleep(1)

        sess.reader.read = AsyncMock(side_effect=delayed_read)
        with self.assertLogs('connection_manager', 'WARNING') as logs:
            with self.assertRaises(TimeoutError):
                asyncio.run(sess._read_until('#', 0.05))
        self.assertIn('13 bytes', logs.output[0])
        self.assertNotIn('private-value', logs.output[0])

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

    def test_ka_ping_sends_crlf_and_detects_eof_on_drain(self):
        async def run():
            sess = _make_session()
            writer = sess.writer
            sess.reader.read = AsyncMock(side_effect=[b'\r\nOLT#', b''])
            sess.reconnect = AsyncMock()
            with patch('connection_manager._keepalive_reconnect_enabled', return_value=False):
                ok = await sess._ka_ping()
            self.assertFalse(ok)
            writer.write.assert_called_once_with(b'\r\n')

        asyncio.run(run())

    def test_cleanup_connection_logs_out_live_socket_before_closing_transport(self):
        async def run():
            sess = _make_session()
            writer = sess.writer
            transport = Mock()
            transport.abort = Mock()
            transport.close = Mock()
            transport.get_extra_info = Mock(return_value=None)
            writer.transport = transport
            sess.reader.read = AsyncMock(side_effect=[b'\r\n', b''])

            with patch.object(sess, '_is_socket_alive', return_value=True), \
                 patch('connection_manager.host_is_down', return_value=None):
                await sess._cleanup_connection()

            writer.write.assert_called_once_with(b'\r\nend\r\nexit\r\n')
            transport.close.assert_called_once()
            transport.abort.assert_not_called()
            self.assertIsNone(sess.writer)

            sess_buf = _make_session()
            transport_buf = Mock()
            transport_buf.abort = Mock()
            transport_buf.close = Mock()
            transport_buf.get_write_buffer_size = Mock(return_value=12)
            sess_buf.writer.transport = transport_buf
            with patch.object(sess_buf, '_is_socket_alive', return_value=False):
                await sess_buf._cleanup_connection(logout=False)
            transport_buf.abort.assert_called_once()
            transport_buf.close.assert_not_called()

            sess_hw = OltSession('10.0.0.2', 'u', 'p', 'Username:', 'Password:', '>', 'scroll 512', 0)
            sess_hw.connected = True
            writer_hw = Mock()
            writer_hw.write = Mock()
            writer_hw.drain = AsyncMock()
            writer_hw.close = Mock()
            transport_hw = Mock()
            transport_hw.abort = Mock()
            transport_hw.close = Mock()
            writer_hw.transport = transport_hw
            sess_hw.writer = writer_hw
            sess_hw.reader = Mock()
            sess_hw.reader.read = AsyncMock(side_effect=[
                b'Are you sure to log out? (y/n)[n]:',
                b'',
            ])
            with patch.object(sess_hw, '_is_socket_alive', return_value=True), \
                 patch('connection_manager.host_is_down', return_value=None):
                await sess_hw._cleanup_connection()
            self.assertEqual(
                [c.args[0] for c in writer_hw.write.call_args_list],
                [b'\r\nreturn\r\nquit\r\n', b'y\r\n'],
            )
            transport_hw.close.assert_called_once()
            transport_hw.abort.assert_not_called()

        asyncio.run(run())

    def test_connect_inner_cleans_up_socket_on_login_timeout(self):
        async def run():
            sess = OltSession('10.0.0.3', 'u', 'p', 'Username:', 'Password:', '#', 'terminal length 0', 0)
            fake_reader = Mock()
            fake_writer = Mock()
            fake_writer.write = Mock()
            fake_writer.drain = AsyncMock()
            fake_writer.close = Mock()
            fake_transport = Mock()
            fake_transport.abort = Mock()
            fake_transport.close = Mock()
            fake_transport.get_extra_info = Mock(return_value=None)
            fake_writer.transport = fake_transport

            with patch('connection_manager.telnetlib3.open_connection', AsyncMock(return_value=(fake_reader, fake_writer))), \
                 patch.object(sess, '_read_until', AsyncMock(side_effect=[b'Username:', b'Password:', asyncio.TimeoutError()])), \
                 patch.object(sess, '_is_socket_alive', return_value=True), \
                 patch('connection_manager.host_is_down', return_value=None):
                ok = await sess._connect_inner()

            self.assertFalse(ok)
            self.assertFalse(sess.connected)
            self.assertIsNone(sess.writer)
            fake_transport.close.assert_called_once()
            fake_transport.abort.assert_not_called()

        asyncio.run(run())

    def test_set_socket_options_uses_graceful_fin_without_so_linger(self):
        import socket
        sess = _make_session()
        sock = Mock()
        sess._set_socket_options(sock)
        calls = [c.args for c in sock.setsockopt.call_args_list]
        self.assertIn((socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1), calls)
        self.assertFalse(any(opt == socket.SO_LINGER for _, opt, _ in calls))
        if hasattr(socket, 'TCP_USER_TIMEOUT'):
            self.assertIn((socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, 60000), calls)

    def test_reconnect_logs_out_and_closes_gracefully_even_when_host_is_down(self):
        async def run():
            sess = _make_session()
            sess.connected = False
            writer = sess.writer
            reader = sess.reader
            transport = Mock()
            transport.abort = Mock()
            transport.close = Mock()
            writer.transport = transport
            reader.read = AsyncMock()

            with patch.object(sess, '_is_socket_alive', return_value=True), \
                 patch('connection_manager.host_is_down', return_value='dead'):
                ok = await sess.reconnect()

            self.assertFalse(ok)
            writer.write.assert_called_once_with(b'\r\nend\r\nexit\r\n')
            reader.read.assert_not_awaited()
            transport.close.assert_called_once()
            transport.abort.assert_not_called()
            self.assertIsNone(sess.writer)

        asyncio.run(run())

    def test_send_timeout_logs_out_and_closes_gracefully(self):
        async def run():
            sess = _make_session()
            writer = sess.writer
            transport = Mock()
            transport.abort = Mock()
            transport.close = Mock()
            writer.transport = transport
            sess.reader.at_eof = Mock(return_value=False)
            sess.reader.read = AsyncMock(side_effect=asyncio.TimeoutError())

            with patch.object(sess, '_is_socket_alive', return_value=True), \
                 patch.object(sess, '_read_until', AsyncMock(side_effect=asyncio.TimeoutError())), \
                 patch('connection_manager.host_is_down', return_value=None):
                out = await sess.send('show clock', '#', 5, checked=False)

            self.assertEqual(out, '')
            self.assertEqual(
                [c.args[0] for c in writer.write.call_args_list],
                [b'show clock\r\n', b'\r\nend\r\nexit\r\n'],
            )
            transport.close.assert_called_once()
            transport.abort.assert_not_called()
            self.assertIsNone(sess.writer)

        asyncio.run(run())

    def test_health_apply_keeps_pool_while_session_reconnecting(self):
        async def run():
            cm = ConnectionManager.__new__(ConnectionManager)
            cm._health = {'192.0.2.20': {
                'dead': True, 'fails': 2, 'reason': 'timeout',
                'since': 100.0, 'checked': 0.0,
            }}
            reconnecting = Mock(connected=False)
            reconnecting._reconnect_lock = Mock()
            reconnecting._reconnect_lock.locked = Mock(return_value=True)
            cm._olt_pools = {'192.0.2.20': Mock(_closed=False, sessions=[reconnecting])}
            cm._sio = None
            cm._health_alert = Mock()
            cm._close_pool_async = AsyncMock()
            cm._schedule_restore = Mock()

            with patch('connection_manager._mark_up'):
                await cm._health_apply(
                    '192.0.2.20',
                    [{'kind': 'olt', 'name': 'OLT-R', 'host': '192.0.2.20'}],
                    None,
                )

            cm._close_pool_async.assert_not_awaited()
            cm._schedule_restore.assert_not_called()

        asyncio.run(run())

    def test_ka_ping_timeout_increments_backoff_counter(self):
        async def run():
            sess = _make_session()
            sess.reader.read = AsyncMock(side_effect=asyncio.TimeoutError())
            sess.reconnect = AsyncMock(return_value=True)
            with patch('connection_manager._keepalive_reconnect_enabled', return_value=True):
                await sess._ka_ping()
                await sess._ka_ping()
            self.assertEqual(sess._ka_ping_fails, 2)

        asyncio.run(run())


if __name__ == '__main__':
    unittest.main()
