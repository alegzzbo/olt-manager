# Руководство администратора

## 1. Установка

Нужны: Python 3.11+ (целевая версия — 3.14), MariaDB (или SQLite для пробного запуска), Redis (для выделенного сервиса соединений), сетевой доступ к OLT (Telnet и SNMP) и BRAS.

```bash
git clone <репозиторий> olt-man && cd olt-man
python3 -m venv venv && venv/bin/pip install -r requirements.txt gunicorn
cp config.py.example config.py
cp .env.example .env                                   # заполните секреты и параметры БД
cp deploy/olt-man.service.example olt-man.service      # поправьте пути и пользователя
```

Поддерживаются два режима работы:

1. **Один процесс (`OLT_CONNECTION_OWNER=flask`, по умолчанию):** всё работает внутри `olt-man.service`. В `gunicorn.conf.py` допускается **только один worker** (`workers = 1`), так как постоянные Telnet-пулы OLT, сессии BRAS и фоновые воркеры живут в памяти процесса.
   - Запуск вручную: `venv/bin/gunicorn -c gunicorn.conf.py 'app:create_app()'` (порт 5000).
   - Служба: `sudo cp olt-man.service /etc/systemd/system/ && sudo systemctl daemon-reload && sudo systemctl enable --now olt-man`.
2. **Выделенный сервис соединений (`OLT_CONNECTION_OWNER=service`, рекомендуемый для продакшена):**
   - [deploy/olt-connection.service.example](../deploy/olt-connection.service.example) (`olt_connection_service.py`, `OLT_CONNECTION_PROCESS=service`) — единственный владелец Telnet-пулов OLT, сессий BRAS, фонового TCP-мониторинга (`OLT_HEALTH`, `OLT_ENABLE_SERVICE_MONITORS=1`), опроса Unconfigured ONU, автосинхронизации Oxidized (`auto_sync`) и фонового воркера аварий; отвечает Flask по Unix-сокету RPC (`OLT_RPC_SOCKET`).
   - [deploy/olt-event-bridge.service.example](../deploy/olt-event-bridge.service.example) (`olt_event_bridge.py`) — переносит события аварий и Uncfg из Redis Streams в Socket.IO через Redis Pub/Sub.
   - [deploy/olt-man.service.example](../deploy/olt-man.service.example) (`OLT_CONNECTION_PROCESS=flask`) — обслуживает HTTP/UI и REST API, не открывая прямых Telnet/SNMP/BRAS-соединений (без локального fallback). При MariaDB и Redis можно задать `GUNICORN_WORKERS > 1`: кэши настроек/пользователей/ESB, rate limits, блокировки импорта Telegram и отзыв Socket.IO координируются через [cluster_state.py](../cluster_state.py). На обратном прокси (nginx) для `/socket.io/` при нескольких воркерах включите `ip_hash` (sticky sessions), чтобы HTTP long-polling до апгрейда на WebSocket не распадался между воркерами.
   - Порядок запуска: `redis-server` → `olt-connection` (дождаться создания `/run/olt-connection/rpc.sock`) → `olt-event-bridge` → `olt-man`.

### Ключ шифрования при установке и обновлении

При новой установке сгенерируйте ключ командой `venv/bin/python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Сохраните его в `OLT_ENCRYPT_KEY` и сделайте защищённую резервную копию отдельно от БД.

Если ключ уже задан в окружении, сохраните его без изменений. Если приложение читало ключ из БД, выполните перенос до обновления.

1. Создайте защищённую резервную копию БД и настроек. Приостановите изменение настроек.
2. Через защищённый административный доступ перенесите значение строки `_enc_key` таблицы `app_settings` в `OLT_ENCRYPT_KEY` всех служб. Сохраните исходное значение целиком, включая завершающий знак `=`. Не записывайте его в журнал или историю команд.
3. Перезапустите службы и проверьте чтение прежних настроек и сохранение секретов. Если ключа нет ни в окружении, ни в БД, восстановите его из резервной копии. Новый ключ не расшифрует старые данные.
4. После проверки резервной копии ключа и всех процессов удалите устаревшую строку `_enc_key` из рабочей БД. Сохраните `_enc_key_sha256`, если он есть. До удаления строки копия БД содержит и ключ, и зашифрованные данные.

### Переменные окружения

Секреты (пароли, ключи) не храните в коде и в репозитории — задавайте через окружение (`EnvironmentFile=/opt/olt-man/.env` в службе и файл [.env.example](../.env.example) → `.env` с правами `640` для пользователя службы; при ручном запуске приложение читает `.env` автоматически, а переменные окружения процесса имеют приоритет).

| Переменная | Назначение |
|---|---|
| `OLT_SECRET` | ключ подписи сессий. Если он не задан, приложение пытается сохранить его в БД в зашифрованном виде. Без доступа к постоянному ключу подписи каждый процесс использует временный ключ |
| `OLT_ENCRYPT_KEY` | ключ Fernet (base64) для сохранения секретов. Без него прежний ключ из БД доступен только для чтения. Если значение задано, приложение использует только его |
| `OLT_ALLOW_PLAINTEXT_SECRETS=1` | только для разработки: разрешить хранить секреты открытым текстом, если шифрование недоступно (по умолчанию сохранение прерывается) |
| `OLT_TRUSTED_PROXIES` | число обратных прокси перед приложением (за nginx — `1`; по умолчанию `0`). Заголовок `X-Forwarded-For` учитывается только при значении > 0; иначе лимиты запросов и защита входа считают по адресу TCP-клиента. Без этой переменной за nginx все пользователи делят один лимит |
| `OLT_ESB_URL` | URL webhook ESB (содержит токен; в исходниках не хранится). Можно задать и в Настройки → ESB → URL |
| `OLT_DB_TYPE` | `mariadb` (по умолчанию) или `sqlite` |
| `OLT_DB_HOST`, `OLT_DB_PORT`, `OLT_DB_NAME`, `OLT_DB_USER`, `OLT_DB_PASSWORD` | подключение к MariaDB |
| `OLT_DB_PATH` | файл БД для SQLite |
| `OLT_OXIDIZED_URL` | адрес Oxidized |
| `OLT_OXIDIZED_MODEL` | модели Oxidized для импорта конфигов; по умолчанию `ZTEOLT, ZTEOLT620` |
| `OLT_LOG_LEVEL` | `DEBUG`/`INFO`/`WARNING`/`ERROR` |
| `OLT_HTTPS=1` | включить secure-cookie (если работаете за HTTPS) |
| `OLT_CORS_ORIGINS` | разрешённые источники для CORS (передаются и в Socket.IO) |
| `OLT_WARMUP=0` | не открывать Telnet-соединения заранее после запуска |
| `OLT_HEALTH=0` | отключить фоновый TCP/23 heartbeat для OLT/BRAS (по умолчанию `1`: проверка каждые 10 с, пометка `dead` после 2 неудач) |
| `OLT_INITIAL_ADMIN_PASSWORD` | начальный пароль `admin` при первом запуске с пустой таблицей пользователей (12–1024 символа; после входа удалите) |
| `OLT_DEBUG` | показывать подробности ошибок в ответах API (только для отладки) |
| `OLT_CONNECTION_OWNER` | `flask` (по умолчанию) или `service` — передача владения OLT/BRAS/Uncfg/авариями в `olt-connection.service` |
| `OLT_CONNECTION_PROCESS` | роль процесса (`flask` в `olt-man.service`, `service` в `olt-connection.service`) |
| `OLT_ENABLE_SERVICE_MONITORS=1` | разрешить запуск OLT/BRAS health-check и Uncfg-поллинга внутри `olt-connection.service` |
| `OLT_RPC_SOCKET`, `OLT_CONNECTION_LOCK`, `OLT_RPC_TOKEN` | Unix-сокет RPC (`/run/olt-connection/rpc.sock`), lock-файл и общий токен ≥ 32 символов |
| `OLT_REDIS_STREAM_URL`, `OLT_REDIS_EVENT_STREAM` | URL Redis и имя stream для событий (`redis://127.0.0.1:6379/2`, `olt:events:v1`) |
| `OLT_REDIS_STATE_URL` | опциональный отдельный Redis URL для межворкерного состояния (иначе используется `OLT_REDIS_STREAM_URL`) |
| `OLT_SOCKETIO_REDIS_URL`, `OLT_SOCKETIO_CHANNEL` | очередь Redis для Flask-SocketIO (`redis://127.0.0.1:6379/1`, `olt-manager`) |
| `GUNICORN_WORKERS` | число воркеров Gunicorn (по умолчанию `1`; значение `>1` разрешено только с `OLT_CONNECTION_OWNER=service`, MariaDB и Redis) |
| `OLT_DB_POOL_SIZE` | размер пула соединений БД на воркер (по умолчанию `16`, при `GUNICORN_WORKERS>1` масштабируется автоматически) |

### Обратный прокси nginx (WebSocket и несколько воркеров)

Готовый шаблон конфигурации — [deploy/nginx-olt-man.conf.example](../deploy/nginx-olt-man.conf.example). При `GUNICORN_WORKERS > 1` в `upstream` **обязателен `ip_hash;`**, иначе HTTP long-polling пакеты Engine.IO (`/socket.io/?EIO=4&transport=polling&sid=...`) до перехода на WebSocket попадают на разные воркеры и обрываются с `400 Invalid session`:

```nginx
upstream olt_man_backend {
    ip_hash;
    server 127.0.0.1:5000;
    keepalive 32;
}

server {
    listen 443 ssl http2;
    server_name olt-man.example.com;

    location /socket.io/ {
        proxy_pass http://olt_man_backend;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $http_host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_buffering off;
        proxy_read_timeout 86400s;
        proxy_send_timeout 86400s;
    }

    location = /api/address/import {
        proxy_pass http://olt_man_backend;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $http_host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        client_max_body_size 256m;
        proxy_request_buffering off;
        proxy_read_timeout 600s;
    }

    location / {
        proxy_pass http://olt_man_backend;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $http_host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 600s;
        proxy_send_timeout 600s;
    }
}
```

Для работы за nginx в `.env` обязательно задайте `OLT_TRUSTED_PROXIES=1` (и `OLT_HTTPS=1` при TLS на прокси). При масштабировании воркеров учитывайте лимит `max_connections` в MariaDB (`workers * OLT_DB_POOL_SIZE` + пулы `olt-connection` и `olt-event-bridge`; при 4 воркерах суммарно расходуется около 60–70 соединений из стандартных 151).

## 2. Первая настройка (в браузере)

1. **Настройки → BRAS** — добавьте BRAS (адрес, логин, пароль).
2. **Настройки → OLT / Алиасы**:
   - общие логин и пароль OLT и SNMP community;
   - добавьте каждую OLT: имя, IP и **vendor**:
     - `ZTE C320/C300` — C300/C320;
     - `ZTE C620` — C620/C600;
   - **алиасы** — другие имена той же OLT, как они встречаются в Circuit ID на BRAS (через запятую, допускаются пробелы).
3. **Настройки → ONU маппинг** — таблица «модель ONU → тип регистрации».
   - Модель — любая подстрока (регистр неважен), например `F660V2`.
   - У каждой записи выбирается платформа: `C320/C300` или `C620`. Запись для C620 не влияет на C320 и наоборот (так одна и та же модель, например `POINT-ONU-XPON`, может иметь разные типы на разных платформах).
   - На C620 тип ещё и определяет команду `bind-onu N profile service <тип>`: она выдаётся при регистрации, если тип есть в записях C620. Для типов `4ETH*` её нет.
4. **Настройки → Unconfigured ONU** — как часто проверять OLT на незарегистрированные ONU (по умолчанию 300 секунд).
   Там же — **пауза регистрации через API** (`reg_auto_cooldown_min`, по умолчанию 5 минут, 0 — выкл.): защита от повторной регистрации того же SN вызовом `register-auto`.
5. **Настройки → API ключи** — ключи для скриптов (см. [API.md](../API.md)).
6. В разделе **Настройки → Сеансы** выберите режим автоматического выхода и задайте время в минутах.
7. Нажмите **Сохранить**.

Записи ONU-маппинга без выбранной платформы считаются записями для C320/C300.

### Автоматический выход

Настройку меняет администратор. Она действует для всех ролей, включая монтажников. Допустимы целые значения от 1 до 43 200 минут (30 дней). По умолчанию выход происходит после 1440 минут бездействия.

| Режим | Как считается время |
|---|---|
| После бездействия | Действия пользователя в любой вкладке того же браузера начинают отсчёт заново. Фоновая загрузка данных и события Socket.IO сеанс не продлевают. |
| Через заданное время после входа | Отсчёт начинается при входе и продолжается независимо от активности. |

Настройка применяется к открытым сеансам без перезапуска. Если новый срок уже истёк, сервер потребует повторный вход при следующей проверке. После первого обновления с версии без настройки сеансов нужно войти заново, поскольку старые cookie не содержат времени входа.

В настройках приложения сохраняются `session_timeout_min` и `session_timeout_mode` (`idle` или `absolute`). На авторизацию интеграций по API-ключу эти параметры не влияют.

## 2a. Роли пользователей

| Роль | Что может |
|---|---|
| `admin` | всё, включая настройки и пользователей |
| `user` | диагностика, регистрация, перенос, поиск |
| `installer` (монтажник) | только страница `/installer` (мобильная): список незарегистрированных ONU, регистрация и замер сигнала |

Роль задаётся в **Пользователи** при создании. После входа монтажник попадает на `/installer`; все остальные страницы и
API-вызовы для него закрыты (на сервере, а не только в интерфейсе). Регистрация у монтажника всегда идёт через
`register-auto`: порт берётся из списка незарегистрированных ONU, а замена, свой ONU ID и произвольные CLI-строки
игнорируются. Смена роли и удаление пользователя применяются сразу на следующем запросе (без перелогина).

## 3. Как работает «Unconfigured ONU» (и почему список может быть неточным)

Фоновая задача каждые `rogue_check_interval` секунд по всем OLT:
1. читает список незарегистрированных ONU по SNMP; если SNMP недоступен (не задан community, вендор не ZTE или SNMP вернул ошибку), спрашивает OLT по Telnet (`show pon/gpon onu uncfg`);
2. **сверяет его с командой OLT** (`show pon onu uncfg` / `show gpon onu uncfg`) и убирает записи, которых в консоли уже нет: SNMP-таблицы ZTE хранят «мёртвые» записи (ONU зарегистрировали вручную или выключили);
3. если проверка не удалась (OLT недоступна), старый список **не** показывается: вместо него ошибка;
4. OLT, удалённые из настроек, из списка исчезают;
5. при регистрации через программу запись убирается сразу.

Если сверка по консоли невозможна (ответ OLT не распознан или форматы SN не совпали), остаётся результат SNMP (в журнале предупреждение `share no SN`). В этом случае в журнале (уровень DEBUG) будет сообщение `uncfg CLI verify`.

## 3a. Что читается по SNMP, а что по Telnet

Для ZTE с заданным SNMP community приложение сначала использует SNMP там, где операция его поддерживает. В таблице указано, когда запрос уходит по Telnet.

| Операция | SNMP | Telnet |
|---|---|---|
| Список физических GPON-портов OLT (`/api/v1/olt/<olt>/ports`) | да (`IF-MIB::ifDescr`) | нет |
| Сигнал ONU (диагностика, API, сигнал после регистрации) | да | запасной |
| MAC-таблица ONU | да | запасной (если FDB пуст) |
| Состояние ONU на порту и на всём OLT | да | запасной |
| Время последнего отключения по OLT | да | только для ONU, которых нет в SNMP |
| Время последнего отключения на порту | да | запасной |
| Поиск VLAN по номеру на C320 и C620 | нет | `show vlan <ID>` |
| TX-мощность портов OLT | да | запасной (`sh card` + `power olt-tx`) |
| Чтение состояния порта при переносе ONU | да | запасной |
| Поиск ONU по SN, `detail-info` (история авторизаций), статус ETH-портов, любая запись | нет | всегда Telnet |

Отличия SNMP-ответа от Telnet: в состояниях ONU поля `omcc` и `channel` пустые (в SNMP их нет); в `/api/v1/port/<olt>/state` и `/api/v1/olt/<olt>/state` возвращаются и `onu_addr`, и `idx`; поле `type` на `/olt/<olt>/state` берётся из кэша Oxidized, если он есть. Для ZTE (C320 и C620) пустой, но успешный SNMP-ответ о незарегистрированных ONU считается достоверным: Telnet не открывается (если же SNMP нашёл ONU, список сверяется с консолью OLT от устаревших записей).

В **Диагностика → PORT** загрузите «Состояние ONU» и нажмите «Время». Для отображаемых offline ONU появится время последнего отключения. Кнопка «раньше» открывает час самого свежего отключения. Для просмотра по дням нажмите «Сегодня». Если за текущие сутки по времени браузера отключений нет, кнопка «По дням» откроет последний день с отключениями. Стрелки пропускают пустые часы или дни с учётом выбранного состояния ONU. Кнопка «✕» сбрасывает фильтр времени.

В **Диагностика → OLT** выберите устройство, введите VLAN ID от 1 до 4094 и нажмите «Найти VLAN» или Enter. В карточке появятся параметры VLAN и списки портов `untagged` и `tagged`. Диапазоны ONU и vport сохраняются в записи ZTE. Полный ответ можно скопировать из панели «Вывод».

## 3b. Мониторинг соединений («Статус OLT» / `/monitor`) и heartbeat

Вкладка **Статус OLT** (доступна пользователям с ролями `admin` и `user`; адрес `/monitor` перенаправляет на `/?module=mon`, а `installer` перенаправляется на `/installer`) показывает состояние постоянных Telnet-соединений с OLT и BRAS (в режиме `OLT_CONNECTION_OWNER=service` снимок и пробы приходят по RPC от `olt-connection.service`):

- **Статус и ошибки:** `OK`, `Частично N/M`, `Нет соединения`, `TCP недоступен`, `DEAD` (устройство не отвечает на TCP/23 heartbeat), `Не проверялись` / `Не инициализирован` (пул не запускался), а также простой и время последнего успешного входа.
- **Фильтрация и автообновление:** поиск по имени/IP, включённый по умолчанию фильтр **«только проблемные»**, автообновление раз в 15 секунд, опция **TCP/23 проверка** (`GET /api/monitor/connections?probe=1`) и браузерные уведомления.
- **Сброс пула OLT:** кнопка **Сброс** (`POST /api/monitor/reset-olt`, только `admin`) пересоздаёт Telnet-пул выбранной OLT без перезапуска сервиса.
- **Heartbeat (`OLT_HEALTH`):** каждые 10 секунд проверяет TCP/23 до OLT и BRAS и после 2 последовательных сбоев помечает узел как `dead`, чтобы запросы сразу завершались с `503` вместо ожидания Telnet-таймаута.
- **Кэш чтения диагностики (`diag_cache_ttl`):** настраивается в **Настройки → Соединения** (секунды, `0..300`; по умолчанию `olt=15`, `port=10`, `onu=5`, `bras=0` — отключено). Работает в процессе владельца соединений ([olt_service/diag_cache.py](../olt_service/diag_cache.py)): параллельные одинаковые запросы объединяются даже при `TTL=0`, диагностика порта переиспользует свежий кэш уровня OLT (состояние ONU, время/причины отключения, `ifAdminStatus`), а операции записи и сброс пула инвалидируют кэш затронутого хоста. На страницах BRAS, ONU, PORT, OLT и SNMP при `TTL > 0` отображается галка «Не использовать кэш» (`no_cache=true`) для принудительного живого опроса с обновлением кэша. Счётчики попаданий доступны в снимке `manager.status` (`diag_read_cache`).

## 4. Обновление

- **Статика и шаблоны** (`static/*`, `templates/*`): замените файлы и обновите страницу. Версия статики вычисляется по содержимому файла.
- **Python-код в однопроцессном режиме (`OLT_CONNECTION_OWNER=flask`)**: `sudo systemctl reload olt-man` (посылает gunicorn сигнал HUP, воркер заменяется без остановки). Telnet-соединения пересоздаются и заранее открываются заново (в журнале `OLT pools warmed up`). Не делайте reload во время массовых операций, например переноса ONU (запросы дольше 30 секунд прервутся).
- **Python-код с выделенным сервисом соединений (`OLT_CONNECTION_OWNER=service`)**: `reload olt-man` перезагружает только веб-приложение; при правках в `connection_manager.py`, `olt_connection_service.py`, `incidents.py`, `olt_rpc/*.py` или `olt_service/*.py` перезапускайте службы в безопасном окне командой `sudo systemctl restart olt-connection olt-event-bridge olt-man` (в юните `olt-connection.service` должен быть задан `TimeoutStopSec=210`, чтобы все пулы успели корректно закрыться без `SIGKILL`).
- Для обновления из ZIP распакуйте архив в отдельный каталог. Перенесите исходники, шаблоны и статику в каталог приложения. Сохраните конфигурацию, `.env` и базу данных. Если изменились зависимости, установите их из `requirements-deploy.txt` в окружение приложения.

### Остановка веб-службы

При `restart` и `reload` уходящий воркер закрывает свои соединения Socket.IO, чтобы открытые вкладки могли переподключиться. После завершения HTTP-запросов он ожидает локальные переносы ONU и останавливает фоновые задачи.

При `OLT_CONNECTION_OWNER=service` уже принятые менеджером регистрация и перенос продолжаются при перезапуске одного `olt-man`. Интерфейс может пропустить ответ или событие о завершении. Перед повторной записью проверьте состояние ONU на оборудовании. Если перезапускаете сам `olt-connection`, сначала дождитесь окончания операций. В режиме `OLT_CONNECTION_OWNER=flask` у HTTP-запросов и локальных переносов общий лимит в 30 секунд при остановке. Более длительные операции могут прерваться.

Обновляйте [gunicorn.conf.py](../gunicorn.conf.py) вместе с [web_shutdown.py](../web_shutdown.py) и остальными исходниками. В [шаблоне службы](../deploy/olt-man.service.example) для systemd предусмотрен запас в 10 секунд сверх лимита Gunicorn. Для существующей установки с `TimeoutStopSec=30` сохраните локальные пути, пользователя и дополнительные проверки запуска. Через `sudo systemctl edit olt-man` добавьте настройку времени остановки.

```ini
[Service]
TimeoutStopSec=40
```

После обновления исходников выполните `sudo systemctl daemon-reload` и в безопасное окно `sudo systemctl restart olt-man`. При первом перезапуске прежний воркер ещё может ждать 30 секунд. При следующем перезапуске проверьте `journalctl -u olt-man -o short-precise -n 100`. Строки `Web shutdown: closing` и `Web shutdown: worker cleanup finished` отмечают начало закрытия соединений и окончание очистки. При длительных операциях дождитесь их завершения до перезапуска.

### Остановка менеджера соединений

При остановке `olt-connection` сервис прекращает приём RPC и ждёт окончания принятых запросов, фоновых переносов и записей в журнал операций. Затем он закрывает до восьми пулов OLT одновременно. Каждая Telnet-сессия сохраняет штатную процедуру выхода. Оставьте `TimeoutStopSec=210` в [юните менеджера](../deploy/olt-connection.service.example). Если операция займёт больше отведённого времени, systemd может завершить процесс принудительно. Планируйте перезапуск после окончания массовых операций.

В `journalctl -u olt-connection -o short-precise -n 120` при уровне `INFO` строки `Connection shutdown` показывают ожидание RPC, завершение операций ONU и закрытие пулов. Строка `Connection startup: RPC listening` означает, что запущен RPC-сервер. Прогрев BRAS и опрос Uncfg могут продолжаться.

## 5. ZTE C620/C600

- Платформа определяется двумя способами: явно (`vendor = ZTE C620` в настройках) или автоматически для `ZTE C320/C300` по SNMP (`sysObjectID` из ветки `.1082.` **и** `sysDescr` с C600/C620/C650/C680). Результат кэшируется на час.
- Внутри программы имена канонические (`gpon-olt_1/1/1`), а на Telnet они переводятся в формат C620 (`gpon_olt-`) и обратно. В API и в диагностике принимаются оба.
- Выбранный формат имён регистрируется один раз для каждого хоста на уровне `INFO`. Если у C320 пошли команды в формате C620, проверьте `journalctl -u olt-connection -u olt-man | grep "interface naming"` и `snmpget … 1.3.6.1.2.1.1.2.0`.

## 6. Безопасность и публикация кода

- В репозиторий **нельзя** класть: `config.py`, `olt-man.service` с реальными путями/паролями, `.env`, `*.pem`/`*.key`, дампы БД, `*.bak`. Все они должны быть в `.gitignore`; в репозитории лежат только `*.example`.
- `.gitignore` не удаляет файлы, которые уже были закоммичены. Проверьте историю: `git log --all -- config.py`; при находках смените пароли и очистите историю (`git filter-repo`) или создайте новый репозиторий.
- Перед публикацией: `git status`, `git diff --cached --stat`, `gitleaks detect` (или `trufflehog`); репозиторий сначала сделайте приватным.
- В примерах не оставляйте реальные адреса сети и доменов.
- API-ключи хранятся в настройках; выдавайте отдельный ключ каждому скрипту, отзывайте ненужные. Невалидный `X-API-Key` не обходит rate limiting и CSRF-проверку.
- При ошибке чтения БД пользователей (`load_users()`) вход закрывается (`fail-closed`, временный `admin/admin` не подставляется).
- Очистка кэша ESB (`DELETE /api/esb/cache...`) и сброс пулов OLT (`/api/monitor/reset-olt`) ограничены ролью `admin`.

## 7. Если что-то не работает

| Симптом | Где смотреть |
|---|---|
| Любая ошибка | `journalctl -u olt-man -u olt-connection -u olt-event-bridge -n 200` |
| `OLT Connection Service is unavailable` (`503`) | Проверить статус `olt-connection.service`, наличие `/run/olt-connection/rpc.sock` и совпадение `OLT_RPC_TOKEN` в `.env` |
| OLT/BRAS зависает или отваливается по Telnet | `/monitor` — проверить состояние пула, ошибки и при необходимости сбросить пул OLT (`admin`) или переподключить BRAS (**BRAS → Переподключить**) |
| Webhook Alertmanager отвечает 403 | 403 даёт не приложение, а nginx/WAF перед ним. Приложение без ключа отвечает 401. Проверьте `allow/deny`, basic auth и правила WAF для `/webhook/` |
| Импорт Telegram: 413 | Лимит даёт nginx (по умолчанию 1 МБ), не приложение (там 256 МБ). В `server`/`location /api/address/import` задайте `client_max_body_size 256m;` и `proxy_read_timeout 600s;`, затем `nginx -s reload` |
| Команда на C320 «Invalid input» | см. раздел 5 |
| В Unconfigured «висит» уже исчезнувшая ONU | раздел 3; в настройках уменьшите интервал, нажмите **🔍 Проверить** |
| После обновления «старый» интерфейс | Ctrl+F5; для Python-кода — `systemctl reload olt-man` |
| Нет ответа по SNMP | `snmpwalk -v2c -c <community> <ip> 1.3.6.1.2.1.1` с сервера программы |
