import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from connection_manager import ConnectionManager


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
