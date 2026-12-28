# Перенос OLT Manager на Podman

Инструкция для Linux-сервера с systemd, где OLT Manager уже работает как `olt-man.service`, а Podman ещё предстоит установить. Сначала соберите образ и проверьте его на пустой SQLite. Действующий сервис можно оставить включённым до раздела 5. Для первого переноса используйте ту же версию приложения, что уже работает на сервере: это упрощает откат и исключает одновременную смену схемы БД.

Примеры рассчитаны на системный Podman и обратный прокси на том же сервере. Команда `sudo podman` и системная служба используют общее хранилище образов. Сам Gunicorn будет работать под UID 10001 внутри контейнера. Сохраните **один контейнер приложения и один worker Gunicorn**: Telnet-сессии и блокировки переносов ONU принадлежат процессу. [Конфигурация Gunicorn](../gunicorn.conf.py) · [Руководство администратора](ADMIN_GUIDE.md)

## 1. Установить Podman

Определите дистрибутив и посмотрите, откуда запускается действующая служба.

```bash
cat /etc/os-release
systemctl show olt-man.service -p WorkingDirectory -p FragmentPath -p EnvironmentFiles
systemctl is-enabled olt-man.service
```

Запишите исходное состояние автозапуска для отката. Выполните **один** блок установки для своей ОС.

**Debian / Ubuntu**

```bash
sudo apt-get update
sudo apt-get install -y podman unzip curl
```

**Fedora / RHEL 9 и совместимые дистрибутивы**

```bash
sudo dnf install -y podman unzip curl
```

Проверьте установку и наличие Quadlet — генератора, который превращает описание контейнера в службу systemd.

```bash
sudo podman --version
sudo podman info --format '{{.Host.CgroupsVersion}}'
ls /usr/lib/systemd/system-generators/podman-system-generator
```

Для системной службы ниже нужны cgroup `v2` и установленный генератор. Его путь может отличаться: проверьте состав пакета вашего дистрибутива. Если пакет старый и Quadlet в нём отсутствует, пробный контейнер из раздела 3 всё равно можно запустить. Обновите Podman до поддерживаемой дистрибутивом версии с Quadlet перед переключением службы. [Установка Podman](https://podman.io/docs/installation) · [Требования Quadlet](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html)

## 2. Собрать образ из архива

В примере используется архив релиза `59e2a1d`. Укажите фактический путь к архиву и тег своей версии. Команды сборки выполняйте в одном сеансе Bash. Для загрузки базового образа и зависимостей серверу нужен доступ к реестру образов, репозиторию Debian и PyPI либо к их внутренним зеркалам.

```bash
archive=/путь/к/olt-man-deploy.zip
build_dir=$(mktemp -d)
unzip -q "$archive" -d "$build_dir" && cd "$build_dir"
```

Убедитесь, что в новом каталоге есть `app.py`, `config.py.example`, `requirements-deploy.txt`, а также каталоги `routes/`, `olt_service/`, `olt_rpc/`, `templates/` и `static/`. Используйте чистую распаковку релиза: рабочие секреты и БД передаются отдельно. Создайте `Containerfile` в этом каталоге (для контейнера используется Python 3.14):

```bash
cat > Containerfile <<'EOF'
FROM docker.io/library/python:3.14-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/home/oltman \
    GUNICORN_BIND=0.0.0.0:5000 GUNICORN_WORKERS=1

RUN apt-get update && apt-get install -y --no-install-recommends iputils-ping \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 10001 oltman && useradd -u 10001 -g oltman -m oltman

COPY requirements.txt requirements-deploy.txt ./
RUN python -m pip install --no-cache-dir -r requirements-deploy.txt
COPY *.py ./
COPY config.py.example ./config.py
COPY routes/ ./routes/
COPY olt_service/ ./olt_service/
COPY olt_rpc/ ./olt_rpc/
COPY templates/ ./templates/
COPY static/ ./static/

USER 10001:10001
EXPOSE 5000
CMD ["gunicorn", "-c", "gunicorn.conf.py", "app:create_app()"]
EOF

sudo podman build -t localhost/olt-man:59e2a1d .
```

## 3. Проверить образ до переноса данных

Пробный экземпляр создаёт временную SQLite внутри контейнера, без списка рабочих OLT. Порт 15000 доступен с самого сервера. Для чистой установки задайте начальный пароль администратора через `OLT_INITIAL_ADMIN_PASSWORD` (12–1024 символа, не `admin`), а сам пробный экземпляр оставьте на loopback.

```bash
sudo podman run -d --name olt-man-smoke \
  -p 127.0.0.1:15000:5000 \
  -e OLT_DB_TYPE=sqlite -e OLT_DB_PATH=/tmp/olt-smoke/olt_manager.db \
  -e OLT_INITIAL_ADMIN_PASSWORD='change-this-smoke-password' \
  -e OLT_WARMUP=0 -e OLT_HEALTH=0 \
  -e GUNICORN_BIND=0.0.0.0:5000 -e GUNICORN_WORKERS=1 \
  localhost/olt-man:59e2a1d

curl --retry 10 --retry-connrefused --retry-delay 1 -fsS http://127.0.0.1:15000/api/version
curl -fsS -o /dev/null -w 'login HTTP %{http_code}\n' http://127.0.0.1:15000/login
sudo podman logs --tail 50 olt-man-smoke
```

Ожидаются JSON с версиями файлов, HTTP 200 для страницы входа и успешный запуск Gunicorn. Если проверка прошла, удалите только пробный экземпляр с его временной БД.

```bash
sudo podman stop olt-man-smoke && sudo podman rm olt-man-smoke
```

## 4. Подготовить рабочие настройки и службу

**Ключи и конфигурация.** Сохраните защищённые копии действующих `config.py`, env-файла и unit-файла с его переопределениями. В образе `config.py` создан из [примера конфигурации](../config.py.example). Если на сервере в нём были собственные значения, перенесите их в соответствующие `OLT_*` переменные либо подключите адаптированную копию файла только для чтения в `/app/config.py`. В последнем случае пользователь контейнера должен иметь право её читать.

Подготовьте отдельный файл `/etc/olt-man-podman.env` с правами `0600` и владельцем `root`. Если действующая служба читает `/etc/olt-man.env`, при **первом** переносе удобно начать с его копии:

```bash
sudo install -m 600 -o root -g root /etc/olt-man.env /etc/olt-man-podman.env
sudoedit /etc/olt-man-podman.env
```

Если исходного env-файла нет, создайте новый через `sudo install -m 600 /dev/null /etc/olt-man-podman.env` и перенесите фактические настройки службы. Формат — одна строка `ИМЯ=значение`. Сохраните прежние `OLT_ENCRYPT_KEY`, `OLT_SECRET` и параметры HTTPS. Если приложение брало ключ Fernet из рабочей БД, перенесите его в `OLT_ENCRYPT_KEY` по [инструкции администратора](ADMIN_GUIDE.md#ключ-шифрования-при-установке-и-обновлении). Новый ключ Fernet не сможет расшифровать ранее сохранённые пароли.

| Действующая БД | Что указать в рабочем env-файле | Что подключить к контейнеру |
|---|---|---|
| SQLite | `OLT_DB_TYPE=sqlite` и `OLT_DB_PATH=/data/olt_manager.db` | Каталог с согласованной копией БД из раздела 5 |
| MariaDB | `OLT_DB_TYPE=mariadb` и действующие `OLT_DB_HOST`, `OLT_DB_PORT`, `OLT_DB_NAME`, `OLT_DB_USER`, `OLT_DB_PASSWORD` | Существующую БД по сети. Для обычной контейнерной сети укажите доступный из контейнера адрес сервера БД |

**Системная служба.** Подготовьте следующий файл в каталоге сборки. Его установка в systemd выполняется только при переключении. Пример сохраняет адрес upstream `127.0.0.1:5000` для обратного прокси.

```bash
cat > olt-man-podman.container <<'EOF'
[Unit]
Description=OLT Manager (Podman)
Wants=network-online.target
After=network-online.target

[Container]
Image=localhost/olt-man:59e2a1d
ContainerName=olt-man
EnvironmentFile=/etc/olt-man-podman.env
PublishPort=127.0.0.1:5000:5000
Environment=GUNICORN_BIND=0.0.0.0:5000
Environment=GUNICORN_WORKERS=1

[Service]
Restart=on-failure
TimeoutStopSec=60

[Install]
WantedBy=multi-user.target
EOF
```

Перед установкой отредактируйте секцию `[Container]` под свою схему:

- **SQLite.** Добавьте `Volume=/var/lib/olt-man-podman:/data:Z`. Это отдельный каталог для контейнера. На SELinux `:Z` присвоит ему частную контейнерную метку.
- **MariaDB слушает только `127.0.0.1` этого Linux-сервера.** Вместо `PublishPort` укажите две строки из блока ниже. Контейнер получит доступ к локальной БД, а Gunicorn будет слушать только loopback хоста. Этот же вариант подходит, если сетевые правила оборудования требуют напрямую использовать маршруты управляющего сервера.
- **Пользователи сейчас заходят прямо на IP сервера без прокси.** Сначала решите, какой адрес и порт должны быть доступны клиентам. Пример с `127.0.0.1` предназначен для локального прокси. При прямой публикации привяжите порт к нужному адресу управляющей сети и сохраните действующие ограничения доступа.

```ini
Network=host
Environment=GUNICORN_BIND=127.0.0.1:5000
Exec=gunicorn -c gunicorn.conf.py --bind 127.0.0.1:5000 app:create_app()
```

В сети bridge Gunicorn должен слушать `0.0.0.0:5000` внутри контейнера: `127.0.0.1` относится к самому контейнеру, и опубликованный порт был бы недоступен (даже при `OLT_TRUSTED_PROXIES=1`). Внешний доступ ограничивает `PublishPort=127.0.0.1:5000:5000`. При `Network=host` оставьте `127.0.0.1:5000`. Явно заданный `GUNICORN_BIND` приоритетнее значения по умолчанию.

Для интерфейса браузера нужен HTTP-порт приложения. Для опроса оборудования нужны **исходящие** соединения к OLT/BRAS, в частности TCP/23 и UDP/161 для SNMP. Проверьте маршруты и ACL с учётом выбранной сети. [Параметры контейнера Quadlet](https://docs.podman.io/en/latest/markdown/podman-container.unit.5.html)

## 5. Переключить действующий сервис

1. Назначьте окно обслуживания, закройте пользовательскую запись и дождитесь завершения переносов и регистраций ONU. Сверьте, где лежат рабочая БД и резервная копия. Для MariaDB подготовьте штатный проверяемый бэкап, например `mariadb-dump --single-transaction` для таблиц InnoDB. Для SQLite окончательную копию сделайте после остановки приложения, как показано ниже.
2. Остановите старую службу и отключите её автозапуск, если он был включён. Сохраните старую установку для отката.

```bash
sudo systemctl stop olt-man.service
sudo systemctl disable olt-man.service
```

3. **Только для SQLite.** Подставьте реальный `db_src`. Пример использует утилиту `sqlite3` (в Debian/Ubuntu пакет `sqlite3`, в Fedora/RHEL — `sqlite`). Исходная БД открывается для чтения. Онлайн-резервирование SQLite учитывает подтверждённые записи из WAL. Проверьте результат `quick_check`: ожидается ровно `ok`.

```bash
db_src=/opt/olt-man/db/olt_manager.db
sudo mkdir -p /var/backups
backup_dir=$(sudo mktemp -d /var/backups/olt-man.XXXXXXXX)
sudo test -s "$db_src" &&
  sudo sqlite3 -readonly "$db_src" ".backup '$backup_dir/olt_manager.db'" &&
  sudo sqlite3 -readonly "$backup_dir/olt_manager.db" 'PRAGMA quick_check;'
```

Установите проверенную копию в отдельный каталог. Каталог и файл должны быть доступны UID 10001 для создания SQLite WAL и SHM. Если целевой файл уже есть, сначала выясните, содержит ли он изменения предыдущего запуска.

```bash
sudo install -d -m 700 -o 10001 -g 10001 /var/lib/olt-man-podman
sudo test ! -e /var/lib/olt-man-podman/olt_manager.db &&
  sudo install -m 600 -o 10001 -g 10001 "$backup_dir/olt_manager.db" \
    /var/lib/olt-man-podman/olt_manager.db
```

4. Из каталога сборки установите подготовленный Quadlet и запустите службу. Секция `[Install]` в файле `.container` задаёт автозапуск при загрузке. [Автозапуск Quadlet](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html#enabling-unit-files)

```bash
sudo install -d /etc/containers/systemd
sudo install -m 644 olt-man-podman.container /etc/containers/systemd/
sudo systemctl daemon-reload
sudo systemctl start olt-man-podman.service
sudo systemctl status olt-man-podman.service --no-pager
sudo journalctl -u olt-man-podman.service -n 60 --no-pager
curl -fsS http://127.0.0.1:5000/api/version
```

5. Войдите через обычный адрес интерфейса **существующей учётной записью**. Сверьте список OLT, недавнюю историю переносов и настройки. Откройте `/monitor`, запросите состояние известного порта в режиме чтения и проверьте обновления Socket.IO через прокси. Если видите пустую установку, проверьте выбор БД, путь и монтирование. Возвращайте доступ операторам после сверки.

## 6. Откат

Сначала остановите контейнер и уберите его Quadlet из каталога генератора, чтобы при следующей загрузке стартовал один экземпляр.

```bash
sudo systemctl stop olt-man-podman.service
sudo mv /etc/containers/systemd/olt-man-podman.container \
        /etc/containers/systemd/olt-man-podman.container.disabled
sudo systemctl daemon-reload
```

**SQLite.** Если проверка закончилась до возобновления записи и новые данные можно отбросить, старая служба готова работать со своим исходным файлом. Если уже появились операции или события, сохраните согласованную копию *контейнерной* БД тем же способом `.backup`. Укажите её в конфигурации старой службы и восстановите права на файл и каталог для её пользователя до запуска. Старая копия не содержит эти события.

**MariaDB.** При одинаковой версии приложения старая служба может продолжить работу с той же БД и прежними ключами. Если одновременно обновлялась схема, сначала проверьте совместимость со старой версией. Восстановление из бэкапа требует учёта записей, появившихся после его создания.

```bash
sudo systemctl start olt-man.service
sudo systemctl status olt-man.service --no-pager
curl -fsS http://127.0.0.1:5000/api/version
```

Если до переноса служба имела статус `enabled`, верните автозапуск командой `sudo systemctl enable olt-man.service`. Сверьте вход, историю и диагностику известного порта по тому же списку, что и при переключении.

## 7. Подхватывать правки Python внутри работающего контейнера

Для разработки на Linux-сервере есть готовое [дополнение к Quadlet](../podman/olt-man-podman.container.d/20-watch-python.conf). Оно монтирует каталог хоста `/srv/olt-man-src` в `/app` и включает встроенный наблюдатель Gunicorn. Когда меняется загруженный Python-модуль, Gunicorn запускает новый рабочий процесс. ID контейнера и образ остаются прежними. Во время замены процесса обрываются его фоновые задачи и пересоздаются Telnet-сессии, поэтому выполняйте правки между переносами и регистрациями ONU. [Настройки reload в Gunicorn](https://gunicorn.org/reference/settings/#reload)

**Включить один раз.** Команды рассчитаны на запущенный контейнер `olt-man` из раздела 5, системный Podman и исходный каталог, который ещё не создан. Выполняйте их из корня репозитория либо скопируйте на сервер один файл `20-watch-python.conf` и укажите его путь в команде `install`. Сначала убедитесь, что рабочие данные уже вынесены в MariaDB или в SQLite на отдельном томе `/data`. Каталог с кодом будет доступен контейнеру только для чтения.

```bash
sudo test ! -e /srv/olt-man-src &&
  sudo install -d -m 750 -o root -g 10001 /srv/olt-man-src &&
  sudo podman cp olt-man:/app/. /srv/olt-man-src/
sudo test -f /srv/olt-man-src/config.py && sudo test -f /srv/olt-man-src/routes/copy_onu.py
```

Копирование сохраняет фактический `config.py` из контейнера. Если каталог уже есть, сверьте его версию и конфигурацию перед подключением. Пользователю контейнера (UID 10001) нужны права чтения файлов и прохода по каталогам. Если вы уже задаёте `GUNICORN_CMD_ARGS`, объедините существующие параметры с двумя опциями из дополнения. Для этого режима требуется запуск без `--preload`, как в штатной конфигурации проекта.

```bash
sudo install -D -m 644 podman/olt-man-podman.container.d/20-watch-python.conf \
  /etc/containers/systemd/olt-man-podman.container.d/20-watch-python.conf
sudo systemctl daemon-reload
sudo systemctl restart olt-man-podman.service
sudo podman exec olt-man sh -c 'test -r /app/config.py && printenv GUNICORN_CMD_ARGS'
```

Ожидаемый вывод — `--reload --reload-engine poll`. Этот первый перезапуск нужен для подключения каталога. Далее редактируйте файлы **на хосте в `/srv/olt-man-src`**, например `routes/copy_onu.py`. При сохранении больше не нужно запускать команды Podman. Если версия Quadlet на сервере не подхватила дополнение, перенесите его две строки в секцию `[Container]` основного `.container` и повторите разовую перезагрузку службы.

**Проверить без изменения логики приложения.** В первом терминале откройте журнал. Во втором запомните ID контейнера и обновите время изменения загруженного модуля:

```bash
sudo journalctl -fu olt-man-podman.service
```

```bash
container_id=$(sudo podman inspect -f '{{.Id}}' olt-man)
sudo touch /srv/olt-man-src/routes/copy_onu.py
```

Дождитесь в журнале сообщений Gunicorn о перезагрузке рабочего процесса и запуске worker с новым PID. Затем проверьте HTTP-ответ и ID контейнера.

```bash
curl -fsS http://127.0.0.1:5000/api/version
test "$container_id" = "$(sudo podman inspect -f '{{.Id}}' olt-man)" && echo 'ID контейнера сохранён'
```

**Отключить.** Сохраните нужные правки из `/srv/olt-man-src` в Git. После отключения дополнения служба снова загрузит код из образа. Если параметры добавлялись прямо в основной Quadlet, уберите их оттуда.

```bash
sudo mv /etc/containers/systemd/olt-man-podman.container.d/20-watch-python.conf \
        /etc/containers/systemd/olt-man-podman.container.d/20-watch-python.conf.disabled
sudo systemctl daemon-reload
sudo systemctl restart olt-man-podman.service
```
