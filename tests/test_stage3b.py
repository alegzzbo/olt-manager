import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch
from telnet_read_cache import TelnetReadCache, optical_read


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
        with patch('telnet_read_cache.monotonic', return_value=10):
            cache.read(('a',), lambda: ['a'], bool)
            cache.read(('b',), lambda: ['b'], bool)
            self.assertEqual(len(cache.cache), 1)
        with patch('telnet_read_cache.monotonic', return_value=13):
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
