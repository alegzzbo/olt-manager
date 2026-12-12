# OLT Manager

Веб-программа для провайдера: помогает инженеру **найти абонента, проверить его ONU, подключить новую ONU и перенести ONU** без ручного набора команд на оборудовании. Работает с ZTE C300/C320, ZTE C620/C600 (а также Huawei, BDCOM).

## Куда смотреть

| Я хочу… | Документ |
|---|---|
| Продолжить разработку с Codex | [AGENTS.md](AGENTS.md) и [skills.md](skills.md) |
| Пользоваться программой (диагностика, регистрация, перенос) | [docs/USER_GUIDE.md](docs/USER_GUIDE.md) — пошаговая инструкция «для новичка» |
| Установить, настроить, обновить, обезопасить | [docs/ADMIN_GUIDE.md](docs/ADMIN_GUIDE.md) |
| Подключиться из своего скрипта (REST API) | [API.md](API.md) |
| Настроить аварии из Alertmanager | [docs/incidents.md](docs/incidents.md) |

## Что умеет

- **BRAS** — найти сессию абонента по MAC/логину/IP, сбросить её, перейти к диагностике.
- **Диагностика ONU** — состояние, уровни сигнала, MAC-адреса, ETH-порты; перезагрузка, отключение, удаление; поиск по SN и по MAC; ссылка «Поделиться».
- **Регистрация ONU** — выбрал серийник из списка, программа заполнила порт, тип, номер, VLAN; осталось нажать «Зарегистрировать».
- **Unconfigured ONU** — список ONU, которые подключили к сети, но ещё не зарегистрировали (по всем OLT).
- **Перенос ONU** с порта на порт, **журнал** всех регистраций и переносов.
- **Мобильная страница монтажника** (`/installer`) — упрощённая регистрация обнаруженных ONU и замер сигнала с телефона для роли `installer`.
- **Мониторинг соединений** (вкладка **«Статус OLT»**, `/monitor` перенаправляет на `/?module=mon`) — живой статус Telnet-пулов OLT и сессий BRAS, TCP/23 heartbeat и сброс пулов OLT.
- **Аварии** из Alertmanager, **Rogue ONU**, **Oxidized**, адресная книга.
- **REST API** для автоматизации и интеграций (например, с NetBox): поиск OLT по IP управления, список физических GPON-портов, состояния портов и ONU с меткой `X-Observed-At`, диагностика и регистрация одним полем (`sn`). Подробности — в [API.md](API.md).

## Быстрый старт (для администратора)

Для установки из ZIP выполните `python scripts/package_deploy.py` в корне репозитория и передайте на сервер `archives/olt-man-deploy.zip`. Порядок установки описан в [DEPLOY_README.md](DEPLOY_README.md).

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt gunicorn
cp config.py.example config.py        # пароли и ключи задайте через переменные окружения
venv/bin/gunicorn -c gunicorn.conf.py 'app:create_app()'
```

Откройте `http://<сервер>:5000`, войдите, затем **Настройки → OLT / Алиасы** и добавьте оборудование.
Подробности — в [ADMIN_GUIDE](docs/ADMIN_GUIDE.md).

## Структура проекта

```
app.py, auth.py, db.py, config.py(.example), gunicorn.conf.py
connection_manager.py   # постоянные Telnet-соединения с OLT, фоновые проверки
olt_driver.py           # команды для каждого вендора, перевод имён портов
snmp.py, snmp_first.py  # быстрый опрос OLT по SNMP (с Telnet fallback)
parsers.py, validators.py, olt_profiles.py
routes/                 # страницы и API (diag, reg, copy_onu, api_v1, bras, monitor, ...)
templates/, static/     # внешний вид (index.html, installer.html, login.html)
docs/                   # документация
```
