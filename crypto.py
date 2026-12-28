"""
Encryption for sensitive settings (OLT passwords, BRAS passwords, Zabbix token).

Key management:
  1. OLT_ENCRYPT_KEY env variable (base64 Fernet key) — production
  2. Existing app_settings._enc_key — legacy decryption only

Generate a key for production:
    python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
Then set: export OLT_ENCRYPT_KEY=<generated_key>
"""

import os
import logging

log = logging.getLogger(__name__)

_PREFIX = 'enc:'  # prefix to identify encrypted values


class CryptoUnavailable(RuntimeError):
    """Секреты нельзя сохранить в открытом виде, а шифрование недоступно."""


def _allow_plaintext() -> bool:
    """Только для разработки: OLT_ALLOW_PLAINTEXT_SECRETS=1 разрешает хранить секреты как есть."""
    return os.environ.get('OLT_ALLOW_PLAINTEXT_SECRETS', '') == '1'


_fernet_cache = None
_fernet_source = None
_fernet_lock = __import__('threading').Lock()


def _get_fernet(*, for_write=False):
    global _fernet_cache, _fernet_source
    source = os.environ.get('OLT_ENCRYPT_KEY', '').strip()
    if for_write and not source:
        return None  # never encrypt new values with the legacy DB key
    with _fernet_lock:
        if _fernet_cache is None or _fernet_source != source:
            _fernet_cache = _get_fernet_uncached(source)
            _fernet_source = source
        return _fernet_cache


def _get_fernet_uncached(key_b64=None):
    """Get Fernet instance. Lazy-initialized."""
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        log.warning('cryptography not installed — settings encryption unavailable')
        return None

    # 1. Try env variable
    if key_b64 is None:
        key_b64 = os.environ.get('OLT_ENCRYPT_KEY', '').strip()
    if key_b64:
        try:
            return Fernet(key_b64.encode() if isinstance(key_b64, str) else key_b64)
        except Exception as e:
            # Без отката на ключ из БД: иначе секреты тихо зашифруются другим ключом
            # и перестанут расшифровываться после исправления OLT_ENCRYPT_KEY.
            log.error(f'OLT_ENCRYPT_KEY invalid ({e}); шифрование отключено до исправления ключа')
            return None

    # 2. Read legacy data until the administrator moves the key out of the DB.
    try:
        from cluster_state import dist_lock
        from db import db_conn, fetchone
        with dist_lock('enc_key_init', ttl_sec=15, wait_sec=10.0):
            with db_conn() as db:
                row = fetchone(db, "SELECT value FROM app_settings WHERE `key`='_enc_key'")
                if row:
                    log.warning('Используется старый ключ БД только для чтения. '
                                'Перенесите его в OLT_ENCRYPT_KEY.')
                    return Fernet(row['value'].encode())
    except Exception as e:
        log.warning(f'crypto: key from DB failed: {e}')

    return None


def encrypt_value(value: str) -> str:
    """Encrypt a string value. Returns 'enc:<base64>' or original if crypto unavailable."""
    if not value or value.startswith(_PREFIX):
        return value
    f = _get_fernet(for_write=True)
    if not f:
        return value
    try:
        encrypted = f.encrypt(value.encode()).decode()
        return _PREFIX + encrypted
    except Exception as e:
        log.warning(f'encrypt_value failed: {e}')
        return value


def decrypt_value(value: str) -> str:
    """Decrypt a value. Returns plaintext or original if not encrypted."""
    if not value or not value.startswith(_PREFIX):
        return value
    f = _get_fernet()
    if not f:
        return value
    try:
        return f.decrypt(value[len(_PREFIX):].encode()).decode()
    except Exception as e:
        log.warning(f'decrypt_value failed: {e}')
        return value


def _secret_fields(s: dict):
    """(контейнер, поле) для каждого секрета в настройках (s — уже копия)."""
    def fields(container, names):
        if isinstance(container, dict):
            for name in names:
                if container.get(name):
                    yield container, name

    yield from fields(s.get('olt_credentials'), ('password',))
    for collection in ('olts', 'bras', 'api_keys'):
        items = s.get(collection)
        if isinstance(items, list):
            for item in items:
                yield from fields(item, ('key',) if collection == 'api_keys' else ('password',))
    yield from fields(s.get('zabbix'), ('token', 'api_token'))
    yield from fields(s.get('oxidized'), ('token',))
    yield from fields(s.get('esb'), ('token', 'url'))
    yield from fields(s.get('incidents'), ('telegram_token', 'vlogs_password'))
    yield from fields(s, ('_secret_key',))


def _transform_settings(s: dict, transform) -> dict:
    """Copy settings and transform all supported secret fields consistently."""
    import copy
    s = copy.deepcopy(s)
    for container, field in list(_secret_fields(s)):
        container[field] = transform(container[field])
    return s


def encrypt_settings(s: dict, strict: bool = False) -> dict:
    """Return a copy of settings with sensitive fields encrypted.

    strict=True: если хотя бы один секрет остался открытым (нет ключа/библиотеки),
    CryptoUnavailable — вместо тихой записи пароля в БД открытым текстом."""
    out = _transform_settings(s, encrypt_value)
    if strict and not _allow_plaintext():
        bad = [f for c, f in _secret_fields(out) if not str(c[f]).startswith(_PREFIX)]
        if bad:
            raise CryptoUnavailable(
                'Шифрование недоступно (проверьте OLT_ENCRYPT_KEY и пакет cryptography): '
                'секреты не сохранены.')
    return out


def decrypt_settings(s: dict) -> dict:
    """Return a copy of settings with sensitive fields decrypted."""
    return _transform_settings(s, decrypt_value)
