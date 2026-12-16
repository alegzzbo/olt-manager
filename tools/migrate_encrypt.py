#!/usr/bin/env python3
"""
Миграция: шифрование паролей OLT/BRAS/Zabbix в существующей БД.

Запуск:
    cd /home/alegzz/olt-man
    python3 tools/migrate_encrypt.py

Что делает:
    1. Загружает настройки из БД (пароли в plaintext)
    2. Шифрует все чувствительные поля через crypto.py
    3. Сохраняет обратно в БД

Безопасно запускать повторно — уже зашифрованные поля (enc:...) не трогает.
"""
import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

def main():
    print('=== Миграция: шифрование паролей в БД ===\n')

    # 1. Init DB
    try:
        from db import init_db, load_settings, save_settings
        init_db()
    except Exception as e:
        print(f'❌ Ошибка инициализации БД: {e}')
        sys.exit(1)

    # 2. Check crypto module
    try:
        from crypto import encrypt_value, decrypt_value, encrypt_settings, decrypt_settings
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

    # 4. Load current settings (decrypt_settings called inside load_settings → plaintext)
    s = load_settings()

    # 5. Collect what will be encrypted
    to_encrypt = []

    pw = s.get('olt_credentials', {}).get('password', '')
    if pw and not pw.startswith('enc:'):
        to_encrypt.append('olt_credentials.password')

    for olt in s.get('olts', []):
        if olt.get('password') and not olt['password'].startswith('enc:'):
            to_encrypt.append(f'olts[{olt.get("name","?")}].password')

    for bras in s.get('bras', []):
        if bras.get('password') and not bras['password'].startswith('enc:'):
            to_encrypt.append(f'bras[{bras.get("name","?")}].password')

    if s.get('zabbix', {}).get('token') and not s['zabbix']['token'].startswith('enc:'):
        to_encrypt.append('zabbix.token')

    if s.get('oxidized', {}).get('token') and not s['oxidized']['token'].startswith('enc:'):
        to_encrypt.append('oxidized.token')

    if not to_encrypt:
        print('\n✅ Все пароли уже зашифрованы — ничего не нужно делать')
        return

    print(f'\nБудут зашифрованы ({len(to_encrypt)} полей):')
    for f in to_encrypt:
        print(f'  • {f}')

    print('\nСохраняем...')
    # save_settings calls encrypt_settings internally
    save_settings(s)
    print('✓ Сохранено')

    # 6. Verify — reload and check enc: prefix in raw DB
    from db import db_conn, fetchall
    with db_conn() as conn:
        rows = fetchall(conn, "SELECT `key`, `value` FROM app_settings WHERE `key` IN ('olts','bras','olt_credentials','zabbix','oxidized')")

    import json
    all_encrypted = True
    for row in rows:
        try:
            val = json.loads(row['value'])
        except Exception:
            continue
        key = row['key']

        if key == 'olt_credentials':
            pw = val.get('password', '')
            if pw and not pw.startswith('enc:'):
                print(f'  ⚠️  {key}.password NOT encrypted: {pw[:10]}...')
                all_encrypted = False
            elif pw:
                print(f'  ✓ {key}.password encrypted')

        elif key == 'olts':
            for olt in val:
                pw = olt.get('password', '')
                if pw and not pw.startswith('enc:'):
                    print(f'  ⚠️  olts[{olt.get("name")}].password NOT encrypted')
                    all_encrypted = False
                elif pw:
                    print(f'  ✓ olts[{olt.get("name")}].password encrypted')

        elif key == 'bras':
            for b in val:
                pw = b.get('password', '')
                if pw and not pw.startswith('enc:'):
                    print(f'  ⚠️  bras[{b.get("name")}].password NOT encrypted')
                    all_encrypted = False
                elif pw:
                    print(f'  ✓ bras[{b.get("name")}].password encrypted')

        elif key in ('zabbix', 'oxidized'):
            tok = val.get('token', '')
            if tok and not tok.startswith('enc:'):
                print(f'  ⚠️  {key}.token NOT encrypted')
                all_encrypted = False
            elif tok:
                print(f'  ✓ {key}.token encrypted')

    print()
    if all_encrypted:
        print('✅ Все пароли успешно зашифрованы в БД!')
    else:
        print('❌ Некоторые пароли не зашифрованы — проверьте ошибки выше')

if __name__ == '__main__':
    main()
