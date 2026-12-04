# Сценарии работы с OLT Manager

Этот файл помогает продолжить работу с проектом в Codex. Правила для агента собраны в [AGENTS.md](AGENTS.md), команды эксплуатации — в [руководстве администратора](docs/ADMIN_GUIDE.md).

## Быстро найти нужный код

| Задача | Где искать |
| --- | --- |
| Создание приложения, ограничения запросов, регистрация маршрутов | [app.py](app.py) |
| Сессии, роли и вход | [auth.py](auth.py), [routes/api_v1.py](routes/api_v1.py) |
| Команды OLT, формат интерфейсов, Telnet и фоновые задачи | [olt_driver.py](olt_driver.py), [connection_manager.py](connection_manager.py) |
| Опрос и разбор ответа оборудования | [snmp.py](snmp.py), [snmp_first.py](snmp_first.py), [parsers.py](parsers.py) |
| Диагностика, регистрация и перенос ONU | [routes/diag.py](routes/diag.py), [routes/reg.py](routes/reg.py), [routes/copy_onu.py](routes/copy_onu.py) |
| Импорт Telegram и адресная книга | [routes/address.py](routes/address.py), [telegram_parser.py](telegram_parser.py) |
| Настройки и схемы SQLite/MariaDB | [db.py](db.py), [config.py.example](config.py.example) |
| Веб-интерфейс и ресурсы | [templates/index.html](templates/index.html), [static/js/main.js](static/js/main.js), [static/css/style.css](static/css/style.css) |

## Локальная проверка

Используйте Python 3.11 или 3.12. Для модульных тестов в PowerShell достаточно зависимостей из примера. SNMP в автоматических сценариях подменяется заглушками. Полный набор зависимостей для Linux указан в [requirements.txt](requirements.txt).

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install flask flask-socketio telnetlib3 cryptography requests
.\.venv\Scripts\python.exe -B -m unittest discover -s tests -v
node --check static/js/main.js
git diff --check
```

При отсутствии `config.py` тесты загружают пример конфигурации. `tests/test_mac_snmp.py` — отдельная ручная проверка с сетевым доступом к OLT. Автоматические тесты можно запускать без доступа к устройствам.

При правках переноса проверьте команды для C320 и C620, включая режим `untagged` и секцию `vport`. При правках импорта проверьте загрузку с UTF-8 BOM, сохранение номера дома и повтор после ошибки. API проверяйте через Flask test client и заглушки опроса.

При обновлении Telnet кода проверяйте, что чтение промпта не сломалось: ожидаемый промпт должен быть в конце ответа. Нельзя считать команду завершённой по промежуточному совпадению, иначе вывод может обрезаться или смешаться со следующей командой.

## Деплой на Linux

1. Из корня репозитория выполните `python scripts/package_deploy.py`. Передайте на сервер `archives/olt-man-deploy.zip`. Сборщик берёт рабочие версии отслеживаемых файлов и исключает каталог `archives/` целиком. Инструкция установки находится в `DEPLOY_README.md` внутри архива.
2. При обновлении сохраните существующие `config.py`, env-файл службы, ключ шифрования и резервную копию БД. Настройки оборудования и пользователи хранятся в БД.
3. Дождитесь окончания операций переноса и регистрации. Запуск приложения выполняет systemd с одним Gunicorn worker. Полный порядок обновления и проверки журнала приведён в [руководстве администратора](docs/ADMIN_GUIDE.md).
4. После выкладки проверьте вход, `/monitor` и диагностику известного OLT в режиме чтения. Запись конфигурации проверяйте на стенде.
