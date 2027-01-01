# Установка OLT Manager на Linux

Архив содержит исходники и документацию. Он не включает Git-историю, конфигурацию с секретами, локальную БД или виртуальное окружение.

## Установка

1. Распакуйте архив в `/opt/olt-man` и установите Python 3.11+ (основная целевая версия — 3.14), `python3-venv`, `unzip`, MariaDB (если используете MariaDB) и `redis-server` (если включаете выделенный сервис соединений).
2. Создайте системного пользователя и установите приложение:

```bash
sudo useradd --system --home /opt/olt-man --shell /usr/sbin/nologin olt-man
sudo install -d -o olt-man -g olt-man /opt/olt-man
sudo unzip olt-man-deploy.zip -d /opt/olt-man
sudo chown -R olt-man:olt-man /opt/olt-man
sudo -u olt-man python3 -m venv /opt/olt-man/venv
sudo -u olt-man /opt/olt-man/venv/bin/pip install -r /opt/olt-man/requirements-deploy.txt
sudo install -o olt-man -g olt-man -m 640 /opt/olt-man/config.py.example /opt/olt-man/config.py
```

3. При обновлении сохраните прежние секреты. Если ключ Fernet хранился в БД, [перенесите его в окружение](docs/ADMIN_GUIDE.md#ключ-шифрования-при-установке-и-обновлении). При новой установке скопируйте `/opt/olt-man/.env.example` в `/opt/olt-man/.env` и заполните параметры БД и секреты. Минимальный пример для SQLite:

```ini
OLT_DB_TYPE=sqlite
OLT_SECRET=СЛУЧАЙНЫЙ_СЕКРЕТ_ДЛЯ_СЕССИЙ
OLT_ENCRYPT_KEY=КЛЮЧ_FERNET
# За nginx/другим обратным прокси: число прокси, иначе лимиты запросов и входа общие для всех
#OLT_TRUSTED_PROXIES=1
```

Для MariaDB задайте `OLT_DB_TYPE=mariadb`, `OLT_DB_HOST`, `OLT_DB_PORT`, `OLT_DB_NAME`, `OLT_DB_USER` и `OLT_DB_PASSWORD`. Сгенерируйте значения секретов после установки зависимостей:

```bash
openssl rand -hex 32
/opt/olt-man/venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Защитите файл окружения: `sudo chown olt-man:olt-man /opt/olt-man/.env && sudo chmod 640 /opt/olt-man/.env`.

4. Проверьте `/opt/olt-man/olt-man.service`: он запускает один Gunicorn worker и загружает переменные из `/opt/olt-man/.env`. Для базовой установки (`OLT_CONNECTION_OWNER` не задан или `flask`) установите и запустите одну службу:

```bash
sudo install -m 644 /opt/olt-man/olt-man.service /etc/systemd/system/olt-man.service
sudo systemctl daemon-reload
sudo systemctl enable --now olt-man
sudo journalctl -u olt-man -f
```

### Режим с выделенным Connection Service (`OLT_CONNECTION_OWNER=service`)

Если все Telnet/SNMP/BRAS-сессии, TCP health-пробы и фоновые воркеры выносятся в отдельный процесс:

1. Установите и запустите `redis-server`.
2. В `/opt/olt-man/.env` задайте `OLT_CONNECTION_OWNER=service`, `OLT_ENABLE_SERVICE_MONITORS=1`, `OLT_RPC_SOCKET=/run/olt-connection/rpc.sock`, `OLT_CONNECTION_LOCK=/run/olt-connection/owner.lock`, случайный `OLT_RPC_TOKEN` (от 32 символов), `OLT_REDIS_STREAM_URL`, `OLT_SOCKETIO_REDIS_URL` (см. `.env.example`).
3. Скопируйте и адаптируйте под путь/пользователя юниты из `deploy/olt-connection.service.example`, `deploy/olt-event-bridge.service.example` и `deploy/olt-man.service.example`. Запускайте в порядке: `olt-connection` (дождаться создания `/run/olt-connection/rpc.sock`) → `olt-event-bridge` → `olt-man`. Каталог `/run/olt-connection` создаётся `RuntimeDirectory=` юнита `olt-connection`; `olt-man` лишь подключается к сокету и запись в этот каталог ему не нужна, поэтому в `ReadWritePaths` он не указан (в режиме `flask` каталога нет, иначе `ProtectSystem=strict` дал бы 226/NAMESPACE).

Перед открытием доступа проверьте настройки сети, БД и пароли оборудования. На чистой установке задайте `OLT_INITIAL_ADMIN_PASSWORD` (12–1024 символа) в защищённом окружении сервиса. После первого запуска и входа удалите переменную и смените пароль. Существующие пользователи не изменяются.

Дополнительные инструкции находятся в `docs/ADMIN_GUIDE.md`. `deploy.sh` намеренно не включён: в исходном проекте он копирует только часть файлов в жёстко заданный каталог.

## Проверка ротации ключей перед запуском systemd

Дополнение [10-key-rotation-guard.conf](deploy/10-key-rotation-guard.conf) для `olt-man.service` вызывает команду `guard` из [tools/rotate_olt_secrets.py](tools/rotate_olt_secrets.py). Путь в `ExecStartPre` указывает на установленную копию. Дополнение включается отдельно и не меняет запуск контейнера Podman.

Выполните команды из корня проверенного дистрибутива, в который у пользователя приложения нет доступа на запись. Проверка запускается от root. При первой установке создайте каталог восстановления, если он ещё не существует.

```bash
sudo install -d -o root -g root -m 0700 /etc/olt-man/recovery
sudo install -d -o root -g root -m 0755 /usr/local/libexec/olt-man
sudo install -o root -g root -m 0755 tools/rotate_olt_secrets.py /usr/local/libexec/olt-man/rotate_olt_secrets.py
sudo /usr/bin/python3 -I /usr/local/libexec/olt-man/rotate_olt_secrets.py guard --recovery-dir /etc/olt-man/recovery
```

После успешной проверки установите дополнение. Оно сработает при следующем запуске службы.

```bash
sudo install -D -o root -g root -m 0644 deploy/10-key-rotation-guard.conf /etc/systemd/system/olt-man.service.d/10-key-rotation-guard.conf
sudo systemctl daemon-reload
```

Команда проверяет каталог восстановления (владелец root, режим `0700`) и файлы `rotation-*.json` (владелец root, режим `0600`). Пустой каталог допустим. Каждый журнал должен содержать статус `committed_verified` (ротация проверена) или `recovered` (восстановление завершено). При ошибке служба не запускается. Проверка не меняет ключи, БД или журналы. Перед повторным запуском выясните причину по `sudo journalctl -u olt-man.service` и при необходимости завершите восстановление.
