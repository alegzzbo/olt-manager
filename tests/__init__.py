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

# Герметичность: тесты не должны ходить в MariaDB из config.py(.example).
# Переменные задаются до первого импорта config; уже заданные пользователем сохраняются.
_TMP = tempfile.mkdtemp(prefix='olt-man-tests-')
atexit.register(shutil.rmtree, _TMP, ignore_errors=True)
os.environ.setdefault('OLT_SKIP_DOTENV', '1')
os.environ.setdefault('OLT_DB_TYPE', 'sqlite')
os.environ.setdefault('OLT_DB_PATH', os.path.join(_TMP, 'test.db'))

if 'config' not in sys.modules:
    try:
        import config  # noqa: F401
    except ModuleNotFoundError:           # чистый checkout: берём пример конфигурации
        _path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                             'config.py.example')
        _loader = importlib.machinery.SourceFileLoader('config', _path)
        _spec = importlib.util.spec_from_loader('config', _loader)
        _mod = importlib.util.module_from_spec(_spec)
        _loader.exec_module(_mod)
        sys.modules['config'] = _mod


class AnyUser(dict):
    """Заглушка db.load_users для тестов, которые кладут session['user'] вручную."""

    def __bool__(self):
        return True

    def get(self, key, default=None):
        return {'password': '', 'role': 'admin', 'prefs': {}} if key else default


# Проверка сессии по БД (auth.refresh_session) в тестах без БД пропускает любого пользователя.
# Тесты, проверяющие отзыв доступа, подменяют auth.load_users сами.
_users_patch = patch('auth.load_users', side_effect=lambda: AnyUser())
_users_patch.start()
atexit.register(_users_patch.stop)
