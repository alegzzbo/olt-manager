#!/usr/bin/env python3
"""
Миграция: шифрование всех секретов настроек в существующей БД.

Запуск:
    cd /opt/olt-man
    python3 tools/migrate_encrypt.py

Что делает:
    1. Читает сырые строки app_settings из БД (без предварительной расшифровки)
    2. Проверяет все секретные поля из crypto._secret_fields()
    3. Если есть незашифрованные значения — шифрует и сохраняет обратно в БД

Безопасно запускать повторно — уже зашифрованные поля (enc:...) не трогает.
"""
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _load_raw_settings() -> dict:
    from db import db_conn, fetchall
    raw = {}
    with db_conn() as conn:
        rows = fetchall(conn, "SELECT `key`, `value` FROM app_settings")
    keys = {r['key'] for r in rows} - {'_enc_key', '_enc_key_sha256', '_secret_key'}
    if keys == {'main'}:
        blob_row = next(r for r in rows if r['key'] == 'main')
        return json.loads(blob_row['value'] or '{}')
    for r in rows:
        if r['key'] in ('main', '_enc_key', '_enc_key_sha256'):
            continue
        try:
            raw[r['key']] = json.loads(r['value'] or '{}')
        except Exception:
            raw[r['key']] = r['value'] or ''
    return raw


def _plaintext_secret_fields(raw_settings: dict) -> list[str]:
    from crypto import _PREFIX, _secret_fields
    plain = []
    for container, field in _secret_fields(raw_settings):
        val = container.get(field)
        if isinstance(val, str) and val and not val.startswith(_PREFIX):
            label = container.get('name') if isinstance(container, dict) else ''
            plain.append(f'{label}.{field}' if label else field)
    return plain


def main():
    print('=== Миграция: шифрование секретов в БД ===\n')

    # 1. Init DB
    try:
        from db import init_db, load_settings, save_settings
        init_db()
    except Exception as e:
        print(f'❌ Ошибка инициализации БД: {e}')
        sys.exit(1)

    # 2. Check crypto module
    try:
        from crypto import encrypt_value
        print('✓ crypto.py загружен')
    except ImportError as e:
        print(f'❌ Не найден crypto.py: {e}')
        sys.exit(1)

    # 3. Test encryption key
    test = encrypt_value('test_password_123')
    if not test.startswith('enc:'):
        print('❌ Шифрование не работает — проверьте OLT_ENCRYPT_KEY или ключ в БД')
        sys.exit(1)
    print(f'✓ Шифрование работает (ключ {"из env" if os.environ.get("OLT_ENCRYPT_KEY") else "из БД"})')

    # 4. Inspect RAW DB values so already-encrypted DB is truly a no-op
    raw_before = _load_raw_settings()
    to_encrypt = _plaintext_secret_fields(raw_before)

    if not to_encrypt:
        print('\n✅ Все секреты уже зашифрованы — ничего не нужно делать')
        return

    print(f'\nБудут зашифрованы ({len(to_encrypt)} полей):')
    for f in to_encrypt:
        print(f'  • {f}')

    print('\nСохраняем...')
    # load_settings() decrypts existing encrypted values; save_settings() re-encrypts all via strict=True
    s = load_settings()
    save_settings(s)
    print('✓ Сохранено')

    # 5. Verify raw DB rows without ever printing plaintext secret prefixes
    remaining = _plaintext_secret_fields(_load_raw_settings())
    print()
    if not remaining:
        print('✅ Все секреты успешно зашифрованы в БД!')
    else:
        for f in remaining:
            print(f'  ⚠️  {f} NOT encrypted')
        print('❌ Некоторые секреты не зашифрованы — проверьте ошибки выше')
        sys.exit(1)


if __name__ == '__main__':
    main()
