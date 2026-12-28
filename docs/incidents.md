# Аварии (Incident Management)

## Alertmanager
```yaml
receivers:
  - name: oltman
    webhook_configs:
      - url: https://oltman.example/webhook/alertmanager
        send_resolved: false
        http_config: {authorization: {type: Bearer, credentials: <API-ключ из настроек OLTman>}}
```
Обработчик принимает webhook v4 и использует labels `service`, `instance`, `severity`, `timeout`,
`summary` и `description`. Для OLT-уровня `instance` имеет вид `{olt}`, для портового уровня —
`{olt}-{port}` или `{olt}-{gpon_port}`. Поддерживаются правила `RadiusMassDisconnects`,
`RadiusMassDisconnectsOlt`, `GponMassLosi`, `GponMassLosiOlt` и четыре соответствующих recovery-правила.
Алерты с `severity: warning` или `critical` открывают и обновляют инцидент. Алерт восстановления
с `severity: normal` закрывает соответствующую аварию независимо от настроек подключения к VictoriaLogs
и процента восстановления RADIUS. Должны совпасть объект, уровень (OLT или порт) и пара правил.

| Правило аварии | Правило восстановления |
|---|---|
| `RadiusMassDisconnects` | `RadiusRecovered` |
| `RadiusMassDisconnectsOlt` | `RadiusRecoveredOlt` |
| `GponMassLosi` | `GponMassLosiRecovered` |
| `GponMassLosiOlt` | `GponMassLosiOltRecovered` |

Метка `timeout` задаёт срок в секундах от последнего сигнала до предупреждения оператору.
Повторная доставка с тем же `fingerprint` обновляет время получения и не создаёт новую запись.

Для совместимости со старыми правилами также поддерживаются labels `olt`, `pon_port`, `switch`, `ifname`
и annotation `stops`. Start-алерты с `alertname`, совпадающим с `skip_alertname_re`, запускают прежнюю
сверку сессий через VictoriaLogs.

## LogsQL (генерируются в incident_vlogs.py)

По умолчанию используются структурированные поля VictoriaLogs (`incidents.py`, `DEFAULTS`):
```
# Radius Stop на порту (log_source:radius_accounting)
log_source:radius_accounting circuit_node:* "status":="Stop" "circuit_node":~"(?i)^(OLT1|olt1\\-a)$" "circuit_port":in("1/5/3","gpon-olt_1/5/3")
# Поля абонента: radius_user (логин), client_mac (MAC), circuit_llid (номер ONU -> gpon-onu_<port>:<llid>)
# Start для сверки — то же с "status":="Start"
# Syslog OLT/коммутатора
log_source:network_equipment "host":in("OLT1","10.1.1.1") _msg:~"(?i)link.?down|dying.?gasp|\\blos\\b|sfp|power|reboot"
```
Legacy-режим по `Agent-Circuit-Id` (`"Acct-Status-Type":="Stop" "Agent-Circuit-Id":~...`) включается автоматически, если в настройках аварий очистить поле `vl_f_node`. Нетронутые старые дефолты из прежних версий автоматически обновляются на новую схему при чтении настроек (`normalize_vl_settings`).

API: `POST /select/logsql/query` (`query`, `start`, `end`, `limit`, базовые учётные данные при заданных `vlogs_user`/`vlogs_password`).

## Список аварий и архив

В **Архиве** первыми идут последние закрытые и восстановленные аварии, даже если они начались давно. После ручного закрытия нажмите «Открыть в архиве» в уведомлении. Откроется карточка аварии, фильтры сбросятся, а архив вернётся к сортировке по дате закрытия.

Нажмите заголовок столбца для сортировки. Повторное нажатие меняет направление. «Активные» и «Архив» запоминают свой порядок до перезагрузки страницы. В архиве можно выбрать период по дате закрытия или начала.

Поиск работает на всех страницах выбранной вкладки. Для точного поиска по номеру введите, например, `#123`. На странице можно показывать 25, 50, 100 или 200 аварий. При смене фильтра, сортировки или размера страницы список возвращается в начало. Автообновление сохраняет текущую страницу, пока она существует.

### Параметры запроса `GET /api/incidents`

| Параметр | Значение |
|---|---|
| `archive` | `1` для архива, по умолчанию активные аварии |
| `sort` | `id`, `title` (OLT и порт), `started_at`, `peak_stops`, `recovery_pct`, `pending`, `cause_tag`, `status`. Для архива также `closed_at` и `close_reason`. По умолчанию `id` для активных и `closed_at` для архива |
| `order` | `asc` или `desc` (по умолчанию) |
| `from`, `to`, `date_field` | Даты в формате `YYYY-MM-DD` включительно. API по умолчанию фильтрует по `started_at`. Интерфейс архива по умолчанию передаёт `date_field=closed_at` |
| `search` | Текст для поиска или точный номер вида `%23123` (знак `#` кодируется в URL) |
| `login` | Полный логин абонента из RADIUS без учёта регистра. Совместим с `search`, фильтром дат, сортировкой и пагинацией |
| `subscriber` | Частичный поиск по логину, ONU, порту или MAC без учёта регистра. Поддерживаются фрагменты MAC от двух шестнадцатеричных цифр с разделителями или без них. При наличии `login` используется точный поиск. Оба параметра работают и в карточке аварии. |
| `page`, `per_page` | Номер страницы с 1 и размер от 1 до 200. По умолчанию API возвращает до 200 записей, интерфейс запрашивает 50 |

Ответ содержит массив `incidents`, число подходящих записей `total`, фактическую страницу `page` и размер страницы `per_page`.

При поиске по `login` учитываются сохранённые сессии аварии и всех её дочерних аварий. В каждой строке появляется `login_recovered`. Значение `1` означает, что для всех найденных отключений этого логина зарегистрирован Start, а `0` — что хотя бы для одного подтверждения нет. Статус всей аварии передаётся отдельно в `status`.

Запрос `GET /api/incidents/<id>?login=abonent123` отбирает записи указанного абонента до ограничения размера списка `sessions` и возвращает фильтр в `session_login`. Общие счётчики аварии сохраняются. Поиск работает без подключения к BRAS и без повторного запроса к VictoriaLogs.

### Абоненты без подтверждения восстановления

В столбце **Без Start** нажмите число, чтобы открыть список абонентов без зарегистрированного `Start` после `Stop`. По логину или MAC можно перейти к проверке на BRAS. При блокировке по балансу или выключенном роутере ONU может работать без активной сессии. Прочерк означает отсутствие данных RADIUS. В объединённой аварии совпадающие ключи сессий учитываются один раз, с приоритетом неподтверждённого восстановления.

В API число таких абонентов передаётся в `pending` (`null` без данных). Запрос `GET /api/incidents/<id>?pending_page=1` возвращает карточку с отфильтрованным массивом `sessions` и полями `pending_page`, `pending_total`, `pending_per_page`. Размер страницы составляет 100 записей.

## Статусы, закрытие, уведомления и фоновый воркер
- `active` — активна, `partial` — восстановилась часть сессий, `recovered` — закрыта автоматически.
- Причины автозакрытия (`closed_by='auto'`):
  - `Восстановлено OLT Manager` — приложение подтвердило восстановление 100% известных сессий. Старый порог `recovery_full_pct` больше не применяется. Для коммутатора без RADIUS сохраняется проверка статуса `resolved` всех алертов.
  - `Восстановлено OLT Manager по RADIUS и состоянию ONU (SNMP)` — после последнего сигнала аварии прошло не менее пяти минут, хотя бы одна сессия восстановилась, а для всех остальных OLT подтвердила состояние ONU `working`. Проверка выполняется при сверке RADIUS на ZTE C320 и C620. Нужны привязки абонентов к ONU и доступ по SNMP. Если хотя бы одна ONU не определена, не отвечает или находится в другом состоянии, авария останется открытой до следующей сверки. Для группы приложение дожидается восстановления всех дочерних аварий.
  - `Восстановлено по алерту VictoriaLogs` — через Alertmanager пришёл подходящий алерт восстановления.
- Счётчики RADIUS учитывают только реальные `Start`. Если из 204 сессий вернулись 182, после закрытия по ONU или алерту в архиве останутся 22 абонента без подтверждения. Ещё 30 минут фоновая сверка учитывает запоздавшие `Start`, сохраняя исходные время и причину закрытия.
- После истечения `timeout` авария без подтверждения полного восстановления остаётся в активных с отметкой **Требует внимания** (`needs_attention=1`). Фоновая сверка продолжается. Если данных RADIUS нет, таймаут также не закрывает аварию. При обновлении приложения поле добавляется автоматически, ранее закрытые аварии остаются в архиве.
- `closed` — ручное закрытие с обязательной причиной (`POST /api/incidents/<id>/close`, поле `reason`). Причина и автор сохраняются в `close_reason` и `closed_by`.
- `merged` — авария внутри группы. Алерт по одному порту закрывает только его аварию. Сводная группа RCA закрывается после восстановления всех её дочерних аварий. Алерт на всю OLT закрывает также подчинённые ей аварии портов. При ручном закрытии группы оставшиеся невосстановленные аварии получают причину оператора.
- Теги причины: `olt_unreachable`, `mass_dying_gasp`, `mass_los`, `power_outage`, `switch_down`, `uplink_down`, `olt_ports`. Смешанная потеря оптики (`LOS` + `LOSi` в сумме ≥ порога) также распознаётся как `mass_los`. Если тега массовой PON-причины нет (неизвестная OLT, смешанные/Unknown причины SNMP ниже порога, сброс сессий без офлайна ONU на GPON), в таблице показывается поясняющий статус.
- В карточке аварии поддерживаются фильтр абонентов (по логину, MAC, ONU и порту) и переход в **BRAS** по клику на логин/MAC.
- Уведомления на странице (`incident_new` / `incident_update`) содержат OLT/порт/объект, число Stop и прогресс восстановления; клик по уведомлению открывает вкладку **Аварии** и нужную карточку.
- Фоновый цикл сверки (`start_background()` в `incidents.py`) запускается только в процессе-владельце соединений (`olt-connection.service` при `OLT_CONNECTION_OWNER=service`). Записи в `incident_sessions`/`incident_logs`/`incidents` защищены от гонок `INSERT IGNORE`/`INSERT OR IGNORE` (с детерминированной сортировкой) и повтором транзакции при MariaDB deadlock `1213`.

![Активные аварии](screenshots/incidents.webp)

![Архив аварий и карточка RCA с восстановленными сессиями](screenshots/incidents-archive.webp)

## Аварии коммутаторов (их нет в OLTman)
Алерт с label `switch` (или `device`) вместо `olt`; интерфейс — `ifname`/`interface`; IP — `ip`/`instance`
(или `topology.switches.<имя>.ip`). Имена labels: `label_switch`, `label_iface` в settings.incidents.
Проверка доступности (TCP/ping) + syslog из VictoriaLogs; resolved всех алертов → авто-`recovered`.
Если коммутатор есть в топологии, аварии нижестоящих OLT/коммутаторов группируются под его аварию.

## FTTH (абоненты на коммутаторах)
Stop/Start-алерты по коммутатору/интерфейсу: labels `switch`, `ifname`, annotation `stops`; Start-алерт — `alertname` с `start`/`recover`.
Сессии ищутся по Circuit-ID: `"Agent-Circuit-Id":~"(?i)(SW5|алиас).*Gi0/3"` (имя и `aliases` из topology.switches).
В Circuit-ID должны быть имя (или алиас) коммутатора и имя интерфейса в том виде, как в label `ifname`.
Дальше как у OLT: список упавших, Acct-Terminate-Cause, сверка по Start, partial/recovered.
≥ rca_port_min интерфейсов одного коммутатора → мастер-авария (`switch_ports`).

## Примеры правил (vmalert/Prometheus) — подставьте свою метрику
```yaml
groups:
- name: oltman-radius
  rules:
  # GPON: порт OLT
  - alert: RadiusStopPort
    expr: sum by (olt, pon_port) (increase(radius_acct_stop_total[2m])) > 15
    labels: {severity: crit}
    annotations: {stops: "{{ $value }}"}
  # GPON: вся OLT
  - alert: RadiusStopOlt
    expr: sum by (olt) (increase(radius_acct_stop_total[2m])) > 60
    labels: {severity: crit}
    annotations: {stops: "{{ $value }}"}
  # FTTH: интерфейс коммутатора
  - alert: RadiusStopSwitchPort
    expr: sum by (switch, ifname) (increase(radius_acct_stop_total[2m])) > 5
    labels: {severity: crit}
    annotations: {stops: "{{ $value }}"}
  # Восстановление (alertname содержит "start")
  - alert: RadiusStartOlt
    expr: sum by (olt) (increase(radius_acct_start_total[2m])) > 30
    annotations: {stops: "{{ $value }}"}
```
