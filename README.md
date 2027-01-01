# OLT Manager

Веб-программа для провайдера: помогает инженеру **найти абонента, проверить его ONU, подключить новую ONU и перенести ONU** без ручного набора команд на оборудовании. Работает с ZTE C300/C320, ZTE C620/C600 (а также Huawei, BDCOM).

## Куда смотреть

| Я хочу… | Документ |
|---|---|
| Продолжить разработку с Codex | [AGENTS.md](AGENTS.md) и [skills.md](skills.md) |
| Пользоваться программой (диагностика, регистрация, перенос) | [docs/USER_GUIDE.md](docs/USER_GUIDE.md) — пошаговая инструкция «для новичка» |
| Установить, настроить, обновить, обезопасить | [docs/ADMIN_GUIDE.md](docs/ADMIN_GUIDE.md) |
| Подключиться из своего скрипта (REST API) | [docs/API.md](docs/API.md) |
| Настроить аварии из Alertmanager | [docs/incidents.md](docs/incidents.md) |
| Посмотреть историю изменений | [docs/CHANGELOG.md](docs/CHANGELOG.md) |

## Что умеет

- **BRAS** — найти сессию абонента по MAC/логину/IP, проверить трафик, сбросить сессию, перейти к диагностике (включая кликабельные ссылки из аварий и адресной книги).
- **Диагностика ONU** — состояние, уровни сигнала, MAC-адреса, ETH-порты; перезагрузка, отключение, удаление; поиск по SN и по MAC; ссылка «Поделиться».
- **Регистрация ONU** — выбрал серийник из списка, программа заполнила порт, тип, номер, VLAN; осталось нажать «Зарегистрировать».
- **Unconfigured ONU** — список ONU, которые подключили к сети, но ещё не зарегистрировали (по всем OLT).
- **Перенос ONU** с порта на порт, **журнал** всех регистраций и переносов.
- **Мобильная страница монтажника** (`/installer`) — упрощённая регистрация обнаруженных ONU и замер сигнала с телефона для роли `installer`.
- **Мониторинг соединений** (вкладка **«Статус OLT»**, `/monitor` перенаправляет на `/?module=mon`) — живой статус Telnet-пулов OLT и сессий BRAS, TCP/23 heartbeat и сброс пулов OLT.
- **Аварии** (Alertmanager + обогащение из VictoriaLogs/SNMP + RCA-группировка, фильтр абонентов и причина закрытия), **Rogue ONU**, **Oxidized** (поиск по SN и очистка дубликатов), адресная книга.
- **REST API** для автоматизации и интеграций с NetBox и другими системами. Поддерживает поиск OLT по IP управления, список физических GPON-портов, состояния портов и ONU с меткой `X-Observed-At`, диагностику, регистрацию по `sn`, историю сигналов и проверку аварий по логину. Подробности — в [docs/API.md](docs/API.md).
- **Выделенный сервис соединений (`OLT_CONNECTION_OWNER=service`)** — при необходимости все Telnet/SNMP/BRAS-сессии, фоновые пробы и воркеры аварий выносятся в `olt_connection_service.py` + `olt_event_bridge.py` + Redis, а Gunicorn/Flask работает через Unix-сокет RPC.

## Быстрый старт (для администратора)

Для установки из ZIP выполните `python scripts/package_deploy.py` в корне репозитория и передайте на сервер `archives/olt-man-deploy.zip`. Порядок установки описан в [DEPLOY_README.md](DEPLOY_README.md).

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt gunicorn
cp config.py.example config.py        # пароли и ключи задайте через переменные окружения
cp .env.example .env                  # параметры БД, секреты и режим Connection Service
venv/bin/gunicorn -c gunicorn.conf.py 'app:create_app()'
```

Откройте `http://<сервер>:5000`, войдите, затем **Настройки → OLT / Алиасы** и добавьте оборудование.
Подробности — в [ADMIN_GUIDE](docs/ADMIN_GUIDE.md).

## Структура проекта

```
app.py, auth.py, db.py, config.py(.example), .env.example, gunicorn.conf.py
connection_manager.py      # постоянные Telnet-соединения с OLT/BRAS, фоновые проверки
olt_connection_service.py  # выделенный процесс-владелец соединений (Unix-socket RPC)
olt_event_bridge.py        # мост Redis Streams -> Flask-SocketIO (при OLT_CONNECTION_OWNER=service)
olt_service/               # политика владения (ownership), очереди, кэши и мониторы
olt_rpc/                   # RPC-клиент, сервер и адаптеры для OLT/BRAS/диагностики/переноса
tools/                     # аудит политики транспорта, ротация ключей и утилиты миграции (migrate_*, zbx_*)
olt_driver.py              # команды для каждого вендора, перевод имён портов
snmp.py, snmp_first.py     # быстрый опрос OLT по SNMP (с Telnet fallback)
incidents.py, incident_vlogs.py, incident_rca.py  # аварии, VictoriaLogs и RCA
parsers.py, validators.py, olt_profiles.py
routes/                    # страницы и API (diag, reg, copy_onu, api_v1, bras, monitor, ...)
templates/, static/        # внешний вид (index.html, installer.html, login.html)
deploy/                    # примеры systemd-юнитов (olt-man, olt-connection, olt-event-bridge)
docs/                      # документация и скриншоты интерфейса (docs/screenshots/)
```

## Интерфейс (скриншоты)

![Диагностика ONU](docs/screenshots/diagonu.webp)

<details>
<summary>Остальные экраны: BRAS, порт, регистрация, Unconfigured ONU, поиск и аварии</summary>

- **BRAS — Сессии:**  
  ![BRAS — Сессии](docs/screenshots/bras.webp)
- **Диагностика PON-порта (`PORT`):**  
  ![Диагностика PON-порта](docs/screenshots/diagport.webp)
- **Регистрация и замена ONU:**  
  ![Регистрация ONU](docs/screenshots/reg.webp)
- **Unconfigured ONU:**  
  ![Unconfigured ONU](docs/screenshots/uncfg.webp)
- **Поиск абонента (ESB):**  
  ![Поиск абонента (ESB)](docs/screenshots/esb.webp)
- **Аварии (активные):**  
  ![Аварии — активные](docs/screenshots/incidents.webp)
- **Аварии (архив и карточка RCA):**  
  ![Аварии — архив](docs/screenshots/incidents-archive.webp)

</details>
