import unittest
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch
import read_singleflight as sf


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
