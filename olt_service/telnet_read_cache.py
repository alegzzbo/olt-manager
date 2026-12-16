"""Bounded, process-local cache for explicitly recognized optical reads."""
from collections import OrderedDict, Counter
from concurrent.futures import Future
from contextlib import contextmanager
from threading import Lock
from time import monotonic
import re

_SIGNAL = re.compile(r'(?:sh|show) pon power attenuation gpon[-_]onu[-_]\d+/\d+/\d+:\d+', re.I)


def optical_read(commands, prompt, checked):
    if checked or len(commands) != 1:
        return False
    item = commands[0]
    if isinstance(item, tuple):
        if len(item) != 2 or item[1] != prompt:
            return False
        item = item[0]
    return isinstance(item, str) and _SIGNAL.fullmatch(item) is not None


class TelnetReadCache:
    def __init__(self, ttl=2, limit=256):
        self.ttl, self.limit = ttl, limit
        self.lock = Lock()
        self.cache = OrderedDict()
        self.pending = {}
        self.active = Counter()
        self.stats = Counter()

    def _invalidate(self, host):
        for key in list(self.cache):
            if key[0] == host:
                del self.cache[key]
        for key in list(self.pending):
            if key[0] == host:
                del self.pending[key]

    def invalidate(self, host):
        with self.lock:
            self._invalidate(host)

    @contextmanager
    def barrier(self, host):
        with self.lock:
            self.active[host] += 1
            self._invalidate(host)
        try:
            yield
        finally:
            with self.lock:
                self._invalidate(host)
                self.active[host] -= 1
                if not self.active[host]:
                    del self.active[host]

    def snapshot(self):
        with self.lock:
            return dict(self.stats)

    def read(self, key, operation, valid, available=lambda: True):
        host = key[0]
        with self.lock:
            self.stats['requests'] += 1
            now = monotonic()
            for k, (expires, _) in list(self.cache.items()):
                if expires <= now:
                    del self.cache[k]
            bypass = bool(self.active[host]) or not available()
            if bypass:
                self.stats['bypass'] += 1
                self._invalidate(host)
            elif key in self.cache:
                self.stats['hits'] += 1
                return list(self.cache[key][1])
            if not bypass:
                future = self.pending.get(key)
                leader = future is None
                if leader:
                    future = self.pending[key] = Future()
                    self.stats['executed'] += 1
                else:
                    self.stats['joined'] += 1
        if bypass:
            return operation()
        if not leader:
            return list(future.result())
        try:
            result = operation()
            with self.lock:
                if self.pending.get(key) is not future or not available():
                    raise ConnectionError('OLT read invalidated; retry diagnostics')
                if valid(result):
                    self.cache[key] = (monotonic() + self.ttl, tuple(result))
                    self.cache.move_to_end(key)
                    while len(self.cache) > self.limit:
                        self.cache.popitem(last=False)
                future.set_result(tuple(result))
            return result
        except BaseException as exc:
            with self.lock:
                self.stats['errors'] += 1
                future.set_exception(exc)
            raise
        finally:
            with self.lock:
                if self.pending.get(key) is future:
                    del self.pending[key]
