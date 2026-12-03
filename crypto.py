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

# Fields in settings that should be encrypted
SENSITIVE_FIELDS = {
    # OLT credentials
    ('olt_credentials', 'password'),
    # BRAS connections: settings['bras'] is a list of dicts
    # handled separately in encrypt/decrypt_settings
    # Zabbix
    ('zabbix', 'token'),
    ('zabbix', 'api_token'),
    # Oxidized
    ('oxidized', 'token'),
    ('incidents', 'telegram_token'),
    ('incidents', 'vlogs_password'),
}

# Per-OLT password: settings['olts'][N]['password']
# Per-BRAS password: settings['bras'][N]['password']

_PREFIX = 'enc:'  # prefix to identify encrypted values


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
            log.error(f'OLT_ENCRYPT_KEY invalid: {e}')

    # 2. Try key from DB
    try:
        from db import db_conn, fetchone, execute, upsert_sql
        # NOTE: must use db_conn() (which commits on success), not a raw
        # get_db() connection — a bare connection is never committed, so the
        # freshly generated key was silently discarded on every call and a
        # *new* key was minted (and lost) on every single encrypt/decrypt,
        # making previously-encrypted values permanently undecryptable.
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


def encrypt_settings(s: dict) -> dict:
    """Return a copy of settings with sensitive fields encrypted."""
    import copy
    s = copy.deepcopy(s)

    # olt_credentials.password
    if s.get('olt_credentials', {}).get('password'):
        s['olt_credentials']['password'] = encrypt_value(s['olt_credentials']['password'])

    # Per-OLT passwords
    for olt in s.get('olts', []):
        if olt.get('password'):
            olt['password'] = encrypt_value(olt['password'])

    # Per-BRAS passwords
    for bras in s.get('bras', []):
        if bras.get('password'):
            bras['password'] = encrypt_value(bras['password'])

    # Zabbix token
    if s.get('zabbix', {}).get('token'):
        s['zabbix']['token'] = encrypt_value(s['zabbix']['token'])
    if s.get('zabbix', {}).get('api_token'):
        s['zabbix']['api_token'] = encrypt_value(s['zabbix']['api_token'])

    # Oxidized token
    if s.get('oxidized', {}).get('token'):
        s['oxidized']['token'] = encrypt_value(s['oxidized']['token'])

    for k in ('telegram_token', 'vlogs_password'):
        if s.get('incidents', {}).get(k):
            s['incidents'][k] = encrypt_value(s['incidents'][k])

    return s


def decrypt_settings(s: dict) -> dict:
    """Return a copy of settings with sensitive fields decrypted."""
    import copy
    s = copy.deepcopy(s)

    if s.get('olt_credentials', {}).get('password'):
        s['olt_credentials']['password'] = decrypt_value(s['olt_credentials']['password'])

    for olt in s.get('olts', []):
        if olt.get('password'):
            olt['password'] = decrypt_value(olt['password'])

    for bras in s.get('bras', []):
        if bras.get('password'):
            bras['password'] = decrypt_value(bras['password'])

    if s.get('zabbix', {}).get('token'):
        s['zabbix']['token'] = decrypt_value(s['zabbix']['token'])
    if s.get('zabbix', {}).get('api_token'):
        s['zabbix']['api_token'] = decrypt_value(s['zabbix']['api_token'])

    if s.get('oxidized', {}).get('token'):
        s['oxidized']['token'] = decrypt_value(s['oxidized']['token'])

    for k in ('telegram_token', 'vlogs_password'):
        if s.get('incidents', {}).get(k):
            s['incidents'][k] = decrypt_value(s['incidents'][k])

    return s
