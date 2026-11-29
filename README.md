# OLT Manager — веб-интерфейс

Объединяет BRAS-сессии, диагностику ONU, регистрацию и перенос ONU, аварии (Alertmanager) и REST API.
Поддерживаемые OLT: ZTE C300/C320 (`zte`), ZTE C620/C600 (`zte_c620`), Huawei, BDCOM, custom.

## Установка

```bash
pip install -r requirements.txt
cp config.py.example config.py          # затем задать значения через окружение
```

## Запуск

Продакшн (gunicorn, 1 воркер — пулы Telnet живут в процессе):

```bash
gunicorn -c gunicorn.conf.py 'app:create_app()'
```

Разработка: `python app.py`, http://localhost:5000.

### Переменные окружения

| Переменная | Назначение |
|---|---|
| `OLT_SECRET` | ключ сессий (если не задан, генерируется и хранится в БД) |
| `OLT_DB_TYPE` / `OLT_DB_HOST` / `OLT_DB_PORT` / `OLT_DB_NAME` / `OLT_DB_USER` / `OLT_DB_PASSWORD` | БД (MariaDB по умолчанию; `sqlite` — `OLT_DB_PATH`) |
| `OLT_OXIDIZED_URL` / `OLT_OXIDIZED_MODEL` | Oxidized (кэш конфигов и профилей) |
| `OLT_LOG_LEVEL` | `DEBUG` / `INFO` / `WARNING` / `ERROR` |
| `OLT_HTTPS=1` | secure-cookie за HTTPS |
| `OLT_WARMUP=0` | отключить прогрев Telnet-пулов после старта |

Пароли и ключи в репозиторий не коммитятся: `config.py`, `olt-man.service`, `.env` — в `.gitignore`, примеры в `*.example`.

### Обновление без остановки сервиса

- Статика (`static/*`) и шаблоны (`templates/*`): достаточно заменить файлы, версия `?v=` считается по mtime, шаблоны перечитываются.
- Python-код: `systemctl reload olt-man` (`ExecReload` = `kill -HUP`, в `gunicorn.conf.py` нет `preload_app`). Воркер заменяется, Telnet-пулы пересоздаются и **прогреваются в фоне** (в журнале `OLT pools warmed up: N host(s)`). Не делайте reload во время массовых операций (`copy_onu`): запросы дольше `graceful_timeout` (30 с) прервутся.
- Скрипт `deploy.sh` копирует изменённые файлы в каталог установки.

## Первоначальная настройка

1. **Настройки → BRAS** — добавьте BRAS (host, логин, пароль).
2. **Настройки → OLT / Алиасы**:
   - единые учётные данные OLT (логин/пароль/SNMP community);
   - OLT с IP и **vendor** (`ZTE C320/C300` или `ZTE C620`);
   - **алиасы** через запятую — имена OLT из Circuit ID на BRAS (допускаются пробелы).
3. **Настройки → ONU маппинг** — соответствие модели ONU (подстрока, без учёта регистра) типу регистрации. У каждой записи есть выбор платформы: `C320/C300` или `C620`; записи C620 применяются только к C620 (встроенные дефолты C620: `F620G → 4ETH-bridge`, `POINT-ONU-XPON → 1ETH-bridge`).
4. Нажмите **Сохранить**.

## Функционал

### BRAS
- Поиск сессий по MAC / логину / IP на всех BRAS, трафик, сброс сессии.
- **Открыть диагностику ONU** — разбирает Circuit ID, находит OLT по алиасам.

### Диагностика ONU
- Выбор OLT поиском: стрелки ↑/↓ — выбор, Enter — первый/подсвеченный вариант, Esc — закрыть.
- Ввод ONU (`1/5/3:12`, `5/3:12`) или порта (`1/5/3`); имена `gpon-onu_` и C620-формат `gpon_onu-` принимаются одинаково.
- **Поиск по SN** и **поиск по MAC** (любой формат: `aa:bb:..`, `aabb.ccdd.eeff`, `aa-bb-..`; ищет по SNMP-таблице MAC выбранного OLT, только ZTE).
- Статус, сигналы (ONU RX/OLT RX/затухание), MAC, ETH-порты (порты без линка скрыты), история.
- Действия: shutdown/enable/reboot, flap ETH, delete, редактирование конфигурации.
- **🔗 Поделиться** — копирует ссылку на диагностику ONU/порта.
- **Проверить сессию BRAS** по MAC.

Ссылки вида:
```
/?module=diag&olt=<имя|алиас|IP>&onu=1/2/3:5
/?module=diag&olt=<..>&port=1/1/1&view=signals|state
/?module=diag&olt=<..>&check=olt|signals
```

### Регистрация ONU
- Список незарегистрированных ONU (SNMP, для C620 с моделью и версией из SNMP или Telnet fallback `show pon onu uncfg`), автоподбор типа по маппингу.
- Проверка занятого места, замена ONU (replace), сигнал после регистрации.
- При нажатии «Зарегистрировать» в буфер копируется:
  ```
  плата X порт Y ону N
  <ссылка на диагностику>
  ```
- Для C620: `interface gpon_olt-… / onu N type <тип> sn <SN>`, `bind-onu N profile line GPON|XGPON`, `bind-onu N profile service <тип>` (только если тип есть в C620-маппинге настроек или service-профиль найден в Oxidized; для `4ETH*` bind не выполняется), затем vport и при необходимости `pon-onu-mng`.

### Перенос ONU
- Чтение конфигурации порта, выбор ONU, запись на целевой порт, генерация команд, журнал в БД.
- Поддерживается миграция C620 (vport, `bind-onu`).

### Rogue ONU, журнал переносов, аварии
- Rogue: ручная и периодическая проверка, счётчик в меню.
- Журнал переносов: фильтры по SN/порту/оператору/датам.
- Аварии: webhook Alertmanager (`POST /webhook/alertmanager`, ключ из `api_keys` через `X-API-Key` или `Authorization: Bearer`), см. `docs/incidents.md`.

## ZTE C620 / C600

- Платформа определяется: явно по `vendor=zte_c620`; для `vendor=zte` — по SNMP (`sysObjectID` `.1082.*` **и** `sysDescr` C600/C620/C650/C680; результат кэшируется в памяти на 1 час, при ошибке 60 с).
- Внутри приложения имена канонические (`gpon-olt_1/1/1`, `gpon-onu_1/1/1:1`); на границе Telnet конвертируются в `gpon_olt-` / `gpon_onu-` и обратно.
- Статус работ и чек-лист приёмки: `docs/tz_c620.md`.

## API

REST API v1 — см. `API.md`. Аутентификация ключом из `settings.api_keys`.

## Структура

```
app.py, auth.py, db.py, config.py(.example), gunicorn.conf.py, wsgi.py
connection_manager.py   # пулы Telnet/SSH, keep-alive
olt_driver.py           # команды по вендорам, нормализация имён
snmp.py                 # SNMP-опрос (C300/C320/C620)
parsers.py, validators.py, olt_profiles.py
routes/                 # diag, reg, copy_onu, api_v1, bras, oxidized, incidents, ...
templates/, static/     # фронтенд
docs/                   # ТЗ и документация
```

## Алиасы OLT

Circuit ID на BRAS может содержать разные имена одного OLT:
```
OLT-CORE-1 gpon-onu_1/5/3:12 eth_0/1
CORE1 gpon-onu_1/5/3:12 eth_0/1
```
В настройках OLT укажите все варианты через запятую: `OLT-CORE-1, CORE1, olt core 1`.
