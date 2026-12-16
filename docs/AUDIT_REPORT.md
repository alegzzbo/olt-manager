# Аудит OLT Manager (оставшиеся задачи)

3 декабря 2026 года · исходный коммит аудита `cd837d1` · актуализировано по состоянию репозитория после исправлений безопасности и логики.

> Полностью исправленные пункты удалены из этого отчёта (`H01`, `H03`, `H05`, `H08`, `H09`, `H11`, `M01`, `M03`, `M04`, `M06`, `M07`, `M08`, `M09`, `M10`, `M11`, `M12`, `L01`, `L03`; пункт `M13` про SSH снят, так как на оборудовании используется только Telnet).
> Чеклист проверок перед выкладкой и перед реализацией оставшихся задач см. в [AUDIT_VERIFICATION.md](AUDIT_VERIFICATION.md).

## Итог по оставшимся пунктам

| Приоритет | Осталось | На что влияет |
|---|---:|---|
| Critical | 1 | Административный доступ к новой или пустой установке (`C01`) |
| High | 6 | Отзыв сессий по смене пароля, allowlist CLI, конкурентная бронь ONU ID, `409` в форме настроек, миграция в MariaDB, одностороннее хранение API-ключей |
| Medium | 3 | Точечная нормализация C620 вместо глобального обхода JSON, конкурентное редактирование пользователей, потоковая миграция в MariaDB |
| Low | 1 | Унификация генераторов предпросмотра и записи C320 |

## Critical

### C01 · Известный пароль первого администратора — безопасность

`db.py` (`migrate_db`, fallback `load_users`, `ensure_default_users`). При чистой установке создаётся пара `admin` / `admin`. Для совместимости со сценарием первичного запуска из [DEPLOY_README.md](../DEPLOY_README.md) и [PODMAN_MIGRATION.md](PODMAN_MIGRATION.md) поведение оставлено без изменений.

Чтобы закрыть без поломки развёртывания: убрать автосоздание `admin`/`admin` из чтения и миграций, добавить отдельную команду/переменную первичной инициализации (`OLT_BOOTSTRAP_PASSWORD`) в пустой таблице и обновить инструкции установки.

```python
# Конец load_users() после чтения таблицы. Импорт старого JSON — при миграции.
return {}

# В команде первичной настройки; секрет передаёт установщик.
password_hash = generate_password_hash(os.environ["OLT_BOOTSTRAP_PASSWORD"])
with db_conn() as conn:
    execute(conn, "INSERT INTO app_users (username,password,role) "
                  "SELECT ?,?,? WHERE NOT EXISTS (SELECT 1 FROM app_users)",
            ("admin", password_hash, "admin"))
```

## High

### H02 · Смена пароля не отзывает старые сессии (остаток) — безопасность

Удаление пользователя и смена роли уже действуют немедленно через `auth.refresh_session()` ([auth.py](../auth.py), [app.py](../app.py), [routes/api_v1.py](../routes/api_v1.py)). Однако отдельного счётчика поколения сессий (`session_epoch`) нет, поэтому при смене собственного пароля старые cookie продолжают действовать.

Добавить в схемы SQLite и MariaDB `session_epoch`, сохранять при входе и обновлять при смене пароля/роли, отклоняя старые cookie.

### H04 · Белый список грамматики CLI для свободных секций (остаток) — безопасность

В [cli_safe.py](../cli_safe.py), [validators.py](../validators.py), [routes/diag.py](../routes/diag.py) и [routes/oxidized.py](../routes/oxidized.py) все поля (`copy/write`, `reg/register`, `diag/apply_cfg`, `duplicates_delete`) уже проверяются на управляющие символы, формат имён и запрещённые команды (denylist). При этом произвольные строки секций `interface_lines`, `pon_mng_lines`, `vport_lines` по-прежнему не ограничены строгим белым списком (allowlist) грамматики модели.

При необходимости дальнейшего ужесточения собрать выборку реальных конфигов из Oxidized и заменить denylist на allowlist-шаблоны по каждой секции.

### H06 · Общая блокировка порта и выбор ONU ID внутри фоновой задачи (остаток) — логика

В [routes/copy_onu.py](../routes/copy_onu.py) уже есть `parse_onu_state(..., strict=True)`, блокировка `_active_ports` по `(host, slot)` и проверка `_verify_registered` после регистрации. Остаются два зазора:
- свободные ID назначаются до запуска фоновой задачи;
- блокировка порта в `/api/copy/write` не разделяется с обычной регистрацией (`/api/reg/register`, `/api/v1/onu/...`).

Перенести выбор ID внутрь фоновой задачи под общую блокировку порта между переносом и регистрацией.

### H07 · Контроль версии при сохранении формы настроек (остаток) — логика

Гонки при сохранении `tg_last_msg_id` ([routes/address.py](../routes/address.py)) и операций с API-ключами ([routes/api_v1.py](../routes/api_v1.py)) уже устранены. Остаётся сценарий одновременного редактирования всей формы настроек двумя администраторами в [routes/settings.py](../routes/settings.py) (`settings_post`): при конфликте версий желательно возвращать `409 Conflict` с обработкой на фронтенде.

### H10 · Перенос SQLite → MariaDB пропускает данные и скрывает частичное завершение — логика

[tools/migrate_to_mariadb.py](../tools/migrate_to_mariadb.py): в `TABLES` отсутствуют таблицы аварий (`incidents`) и карта имён Oxidized (`oxidized_node_names`), у `app_users` пропущено поле `prefs`. В режиме `--truncate` очистка выполняется до импорта и не откатывается, ошибка таблицы логируется с переходом к следующей и итогом `Done`, а `rowcount or 1` для `INSERT IGNORE` искажает статистику.

Сверить манифест со схемой, копировать в промежуточную БД с проверкой ключей и количества строк, падать с ошибкой при исключении любой таблицы:

```python
source = {row[0] for row in sqlite_conn.execute(
    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
missing = source - {name for name, _, _ in TABLES} - explicitly_excluded_tables
if missing:
    raise SystemExit(f"В манифесте отсутствуют таблицы: {sorted(missing)}")

# В цикле записи для стратегии INSERT IGNORE:
affected = cur.executemany(sql, batch)
inserted += affected
skipped += len(batch) - affected

# Вместо продолжения цикла после ошибки таблицы:
except Exception:
    if maria_conn is not None:
        maria_conn.rollback()
    raise
```

### H12 · Одностороннее хранение API-ключей (остаток) — безопасность

API-ключи теперь шифруются через Fernet в [crypto.py](../crypto.py), но при наличии ключа шифрования (`OLT_ENCRYPT_KEY` или `_enc_key`) остаются обратимыми. Для полной защиты дампа можно перейти на хранение SHA-256 и 8-символьного префикса (с однократной миграцией существующих ключей):

```python
token = secrets.token_hex(20)
record = {"digest": hashlib.sha256(token.encode()).hexdigest(),
          "prefix": token[:8], "name": name, "role": role, "enabled": True}
# Сохранить только record. Вернуть клиенту token отдельно.
candidate = hashlib.sha256(presented_token.encode()).hexdigest()
valid = record["enabled"] and hmac.compare_digest(record["digest"], candidate)
```

## Medium

### M02 · Глобальное преобразование имён интерфейсов затрагивает любые строки JSON — логика

[app.py](../app.py) (`_canon_iface_names`): защита от глубокой рекурсии (`depth > 64`) добавлена, но регулярное выражение всё ещё обходит все строки JSON, URL и query. Строки, не являющиеся интерфейсами (например, пароль с фрагментом вида `gpon_onu-1`), будут изменены.

Убрать глобальный обход запроса, оставив точечную нормализацию (`canon_iface` / `safe_olt_port` / `safe_onu_iface`) на целевых маршрутах.

### M05 · Изменение одного пользователя перезаписывает всю таблицу — логика

[auth.py](../auth.py), [db.py](../db.py) (`save_users`): операции добавления/смены роли/удаления пользователя всё ещё сохраняют весь словарь пользователей целиком с `DELETE ... NOT IN (...)`. При параллельном редактировании разными администраторами возможна потеря изменений.

Перевести операции управления пользователями на адресные `INSERT`/`UPDATE`/`DELETE` по `username` в одной транзакции (с возвратом `409` при конфликте создания).

### M14 · Миграция БД загружает всю таблицу и отправляет строки по одной — производительность

[tools/migrate_to_mariadb.py](../tools/migrate_to_mariadb.py): `fetchall()` загружает таблицу целиком в память, а вставка идёт построчно. В паре с **H10** перевести на `fetchmany(500)` и `executemany(sql, batch)`:

```python
positions = {name: index for index, name in enumerate(effective_cols)}
while source_rows := cur_sq.fetchmany(500):
    batch = [tuple(row[positions[c]] if c in positions else None for c in cols)
             for row in source_rows]
    affected = cur.executemany(sql, batch)
    inserted += affected
    skipped += len(batch) - affected
```

## Low

### L02 · Предпросмотр C320 и запись собираются разными генераторами — качество и сопровождение

[routes/copy_onu.py](../routes/copy_onu.py): для C620 предпросмотр (`/api/copy/generate`) переиспользует фазы записи (`_build_reg_phase`, `_build_iface_phase`, `_build_vport_phase`, `_build_mng_phase`), а для C320 в `generate()` остаётся отдельная ручная сборка (плюс неиспользуемые `_build_write_cmds` / `_build_write_cmds_per_onu`).

Вынести единый генератор фаз для C320 и C620 и удалить мёртвый код.
