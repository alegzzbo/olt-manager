"""Загрузка переменных окружения из .env (без перезаписи уже заданных в env)."""
import os

_BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def load_dotenv(path: str | None = None) -> None:
    """Прочитать .env и заполнить отсутствующие в os.environ переменные."""
    if os.environ.get('OLT_SKIP_DOTENV') == '1':
        return
    env_path = path or os.environ.get('OLT_ENV_FILE') or os.path.join(_BASE_DIR, '.env')
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, encoding='utf-8-sig') as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith('#'):
                    continue
                if line.startswith('export '):
                    line = line[7:].lstrip()
                if '=' not in line:
                    continue
                key, val = line.split('=', 1)
                key = key.strip()
                if not key:
                    continue
                val = val.strip()
                if len(val) >= 2 and val[0] == val[-1] and val[0] in ('"', "'"):
                    val = val[1:-1]
                if val == '':
                    continue
                os.environ.setdefault(key, val)
    except OSError:
        pass
