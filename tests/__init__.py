"""Automated tests for OLT Manager."""

import asyncio
import atexit
import importlib.machinery
import importlib.util
import os
import shutil
import sys
import tempfile
from unittest.mock import patch


if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

# Always isolate tests, even if the shell exports the deployment environment.
# Explicit test options (e.g. OLT_TEST_REDIS_URL) are independent of production.
_TMP = tempfile.mkdtemp(prefix='olt-man-tests-')
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
for _key in list(os.environ):
    if _key.startswith('OLT_') and not _key.startswith(('OLT_TEST_', 'OLT_TESTS_')):
        del os.environ[_key]
os.environ.update(
    OLT_SKIP_DOTENV='1', OLT_WARMUP='0', OLT_HEALTH='0',
    OLT_DB_TYPE='sqlite', OLT_DB_PATH=os.path.join(_TMP, 'test.db'),
    GUNICORN_WORKERS='1',
)

# Never import a local config.py or legacy JSON from the checkout.
if 'db' in sys.modules:
    raise RuntimeError('Import tests before db to isolate the test database')
_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     'config.py.example')
_loader = importlib.machinery.SourceFileLoader('config', _path)
_spec = importlib.util.spec_from_loader('config', _loader)
_mod = importlib.util.module_from_spec(_spec)
_loader.exec_module(_mod)
_mod.SETTINGS_FILE = os.path.join(_TMP, 'settings.json')
_mod.USERS_FILE = os.path.join(_TMP, 'users.json')
sys.modules['config'] = _mod


# Block non-loopback socket calls by default, including unconnected UDP.
import ipaddress as _ipaddress
import socket as _socket

NETWORK_ATTEMPTS: list = []


def _is_local(addr) -> bool:
    if not isinstance(addr, tuple) or not addr:       # AF_UNIX и прочее
        return True
    host = addr[0]
    if isinstance(host, bytes):
        host = host.decode('ascii', 'ignore')
    if host in ('', 'localhost'):
        return True
    try:
        ip = _ipaddress.ip_address(host.split('%', 1)[0])
    except (AttributeError, ValueError):
        return False                                    # имя хоста: не считаем локальным
    return ip.is_loopback or ip.is_unspecified


def _install_network_guard() -> None:
    if os.environ.get('OLT_TESTS_ALLOW_NETWORK') == '1':
        return
    real_connect, real_connect_ex = _socket.socket.connect, _socket.socket.connect_ex
    real_sendto = _socket.socket.sendto

    def _check(addr):
        if not _is_local(addr):
            NETWORK_ATTEMPTS.append(addr)
            raise OSError(f'network access blocked in tests: {addr!r}')

    def connect(self, addr):
        _check(addr)
        return real_connect(self, addr)

    def connect_ex(self, addr):
        _check(addr)
        return real_connect_ex(self, addr)

    def sendto(self, data, *args):
        if args:
            _check(args[-1])
        return real_sendto(self, data, *args)

    _socket.socket.sendto = sendto
    _socket.socket.connect = connect
    _socket.socket.connect_ex = connect_ex


_install_network_guard()


@atexit.register
def _report_network_attempts() -> None:
    if NETWORK_ATTEMPTS:
        print(f'NETWORK ATTEMPTS BLOCKED IN TESTS: {NETWORK_ATTEMPTS}', file=sys.stderr)


class AnyUser(dict):
    """Заглушка db.load_users для тестов, которые кладут session['user'] вручную."""

    def __bool__(self):
        return True

    def get(self, key, default=None):
        return {'password': '', 'role': 'admin', 'prefs': {}} if key else default


# Проверка сессии по БД (auth.refresh_session) в тестах без БД пропускает любого пользователя.
# Тесты, проверяющие отзыв доступа, подменяют auth.load_users сами.
_users_patch = patch('auth.load_users', side_effect=lambda **kwargs: AnyUser())
_users_patch.start()
atexit.register(_users_patch.stop)
