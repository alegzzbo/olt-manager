# Сценарии работы с OLT Manager

Этот файл помогает продолжить работу с проектом в Codex. Правила для агента собраны в [AGENTS.md](AGENTS.md), команды эксплуатации — в [руководстве администратора](docs/ADMIN_GUIDE.md).

## Быстро найти нужный код

| Задача | Где искать |
| --- | --- |
| Создание приложения, ограничения запросов, регистрация маршрутов | [app.py](app.py) |
| Сессии, роли и вход | [auth.py](auth.py), [routes/api_v1.py](routes/api_v1.py) |
| Команды OLT, формат интерфейсов, Telnet и фоновые задачи | [olt_driver.py](olt_driver.py), [connection_manager.py](connection_manager.py) |
| Выделенный сервис соединений, RPC, права владения и мост Redis → Socket.IO | [olt_connection_service.py](olt_connection_service.py), [olt_rpc/adapter.py](olt_rpc/adapter.py), [olt_service/ownership.py](olt_service/ownership.py), [olt_event_bridge.py](olt_event_bridge.py), [olt_service/monitors.py](olt_service/monitors.py) |
| Аварии, VictoriaLogs и RCA | [incidents.py](incidents.py), [incident_vlogs.py](incident_vlogs.py), [incident_rca.py](incident_rca.py), [routes/incidents.py](routes/incidents.py) |
| Опрос и разбор ответа оборудования | [snmp.py](snmp.py), [snmp_first.py](snmp_first.py), [parsers.py](parsers.py) |
| Диагностика, регистрация и перенос ONU | [routes/diag.py](routes/diag.py), [routes/reg.py](routes/reg.py), [routes/copy_onu.py](routes/copy_onu.py) |
| BRAS, мониторинг, Oxidized, Telegram и адресная книга | [routes/bras.py](routes/bras.py), [routes/monitor.py](routes/monitor.py), [routes/oxidized.py](routes/oxidized.py), [routes/address.py](routes/address.py), [telegram_parser.py](telegram_parser.py) |
| Настройки и схемы SQLite/MariaDB | [db.py](db.py), [config.py.example](config.py.example), [.env.example](.env.example) |
| Журнал изменений (changelog) | [docs/CHANGELOG.md](docs/CHANGELOG.md) |
| Веб-интерфейс и ресурсы | [templates/index.html](templates/index.html), [static/js/main.js](static/js/main.js), [static/css/style.css](static/css/style.css) |

## Локальная проверка

Используйте Python 3.11–3.14 (продакшен/контейнер на Linux использует 3.14). Для модульных тестов в PowerShell достаточно зависимостей из примера; полный набор зависимостей для Linux указан в [requirements.txt](requirements.txt) (включая `redis` для `olt_connection_service.py` и `olt_event_bridge.py`). SNMP в автоматических сценариях подменяется заглушками.

```bash
# Linux (в рабочем venv):
sh scripts/check_olt_transport_policy.sh
venv/bin/python -B -m unittest discover -s tests -v
node --check static/js/main.js
node --test tests/test_diag_ui.js tests/test_state_time.js
git diff --check
```

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install flask flask-socketio telnetlib3 cryptography requests
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
node --check static/js/main.js
node --test tests/test_diag_ui.js tests/test_state_time.js
git diff --check
```

Автоматические тесты загружают пример конфигурации и используют временную БД. `tests/test_mac_snmp.py` — отдельная ручная проверка с сетевым доступом к OLT. Автоматические тесты можно запускать без доступа к устройствам.

При правках переноса проверьте команды для C320 и C620, включая режим `untagged` и секцию `vport`. При правках импорта проверьте загрузку с UTF-8 BOM, сохранение номера дома и повтор после ошибки. API проверяйте через Flask test client и заглушки опроса. При правках маршрутов, транспорта или RPC обязательно прогоняйте [scripts/check_olt_transport_policy.sh](scripts/check_olt_transport_policy.sh).

При обновлении Telnet кода проверяйте, что чтение промпта не сломалось: ожидаемый промпт должен быть в конце ответа. Нельзя считать команду завершённой по промежуточному совпадению, иначе вывод может обрезаться или смешаться со следующей командой.

## Деплой на Linux

1. Перед упаковкой актуализируйте [docs/CHANGELOG.md](docs/CHANGELOG.md): при выпуске пакета перенесите записи из `[В разработке]` в раздел с текущей датой `YYYY-MM-DD`. Из корня репозитория выполните `python scripts/package_deploy.py`. Передайте на сервер `archives/olt-man-deploy.zip`. Сборщик берёт рабочие версии отслеживаемых файлов (`deploy/olt-man.service.example` кладётся как `olt-man.service` в корень архива) и исключает каталог `archives/` целиком. Инструкция установки находится в [DEPLOY_README.md](DEPLOY_README.md) внутри архива.
2. При обновлении сохраните существующие `config.py`, `.env`, ключ шифрования и резервную копию БД. Настройки оборудования и пользователи хранятся в БД.
3. Дождитесь окончания операций переноса и регистрации. При `OLT_CONNECTION_OWNER=flask` работает один сервис `olt-man.service` с одним Gunicorn worker; при `OLT_CONNECTION_OWNER=service` работают `olt-connection.service`, `olt-event-bridge.service`, `redis-server` и `olt-man.service`. Сначала останавливайте/обновляйте `olt-connection.service`, затем `olt-event-bridge.service` и `olt-man.service`. Полный порядок приведён в [руководстве администратора](docs/ADMIN_GUIDE.md).
4. После выкладки проверьте вход, `/monitor`, диагностику известного OLT в режиме чтения и `/api/bras/status`. Запись конфигурации проверяйте на стенде.