"""
Encryption for sensitive settings (OLT passwords, BRAS passwords, Zabbix token).

Key management:
  1. OLT_ENCRYPT_KEY env variable (base64 Fernet key) — production
  2. Auto-generated key stored in DB (app_settings key='_enc_key') — development fallback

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
_fernet_lock = __import__('threading').Lock()


def _get_fernet():
    global _fernet_cache
    if _fernet_cache is not None:
        return _fernet_cache
    with _fernet_lock:
        if _fernet_cache is None:
            _f = _get_fernet_uncached()
            if _f is not None:      # None не кэшируем: повторим попытку при следующем вызове
                _fernet_cache = _f
            return _f
        return _fernet_cache


def _get_fernet_uncached():
    """Get Fernet instance. Lazy-initialized."""
    try:
        from cryptography.fernet import Fernet
    except ImportError:
        log.warning('cryptography not installed — settings stored unencrypted')
        return None

    # 1. Try env variable
    key_b64 = os.environ.get('OLT_ENCRYPT_KEY', '').strip()
    if key_b64:
        try:
            return Fernet(key_b64.encode() if isinstance(key_b64, str) else key_b64)
        except Exception as e:
            # Без отката на ключ из БД: иначе секреты тихо зашифруются другим ключом
            # и перестанут расшифровываться после исправления OLT_ENCRYPT_KEY.
            log.error(f'OLT_ENCRYPT_KEY invalid ({e}); шифрование отключено до исправления ключа')
            return None

    # 2. Try key from DB
    try:
        from cluster_state import dist_lock
        from db import db_conn, fetchone, execute, upsert_sql
        # NOTE: must use db_conn() (which commits on success), not a raw
        # get_db() connection — a bare connection is never committed, so the
        # freshly generated key was silently discarded on every call and a
        # *new* key was minted (and lost) on every single encrypt/decrypt,
        # making previously-encrypted values permanently undecryptable.
        with dist_lock('enc_key_init', ttl_sec=15, wait_sec=10.0):
            with db_conn() as db:
                row = fetchone(db, "SELECT value FROM app_settings WHERE `key`='_enc_key'")
                if row:
                    return Fernet(row['value'].encode())
                # Generate new key and store it
                key = Fernet.generate_key()
                execute(db, upsert_sql('app_settings', ['key', 'value'], 'key'),
                        ('_enc_key', key.decode()))
            log.info('crypto: generated new encryption key stored in DB. '
                     'Set OLT_ENCRYPT_KEY env var for production security.')
            return Fernet(key)
    except Exception as e:
        log.warning(f'crypto: key from DB failed: {e}')

    return None


def encrypt_value(value: str) -> str:
    """Encrypt a string value. Returns 'enc:<base64>' or original if crypto unavailable."""
    if not value or value.startswith(_PREFIX):
        return value
    f = _get_fernet()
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
                'секреты не сохранены. Для разработки: OLT_ALLOW_PLAINTEXT_SECRETS=1')
    return out


def decrypt_settings(s: dict) -> dict:
    """Return a copy of settings with sensitive fields decrypted."""
    return _transform_settings(s, decrypt_value)
