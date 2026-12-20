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
Алерты с `severity: warning` или `critical` открывают и обновляют инцидент. Алерты с `severity: normal`
закрывают активный инцидент того же уровня и `instance`. Label `timeout` задаёт TTL аварии в секундах.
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
| `sort` | `id`, `title` (OLT и порт), `started_at`, `peak_stops`, `recovery_pct`, `cause_tag`, `status`. Для архива также `closed_at` и `close_reason`. По умолчанию `id` для активных и `closed_at` для архива |
| `order` | `asc` или `desc` (по умолчанию) |
| `from`, `to`, `date_field` | Даты в формате `YYYY-MM-DD` включительно. API по умолчанию фильтрует по `started_at`. Интерфейс архива по умолчанию передаёт `date_field=closed_at` |
| `search` | Текст для поиска или точный номер вида `%23123` (знак `#` кодируется в URL) |
| `page`, `per_page` | Номер страницы с 1 и размер от 1 до 200. По умолчанию API возвращает до 200 записей, интерфейс запрашивает 50 |

Ответ содержит массив `incidents`, число подходящих записей `total`, фактическую страницу `page` и размер страницы `per_page`.

## Статусы, закрытие, уведомления и фоновый воркер
- `active` → `partial` (часть сессий поднялась) → `recovered`.
- Причины автозакрытия (`closed_by='auto'`):
  - `Восстановлено (auto)` — внутренняя сверка с VictoriaLogs (`check_recovery`) увидела восстановление `Start`-сессий у `≥ recovery_full_pct` (по умолчанию 100%) отключившихся абонентов.
  - `Alertmanager recovery (auto)` — Alertmanager прислал вебхук с `severity: normal` (`RadiusRecovered`, `RadiusRecoveredOlt`, `GponMassLosiRecovered`, `GponMassLosiOltRecovered`), независимо от того, успели ли все RADIUS `Start` прийти в VictoriaLogs.
  - `Истёк timeout Alertmanager (auto)` — время жизни алерта (`timeout`) истекло без новых сигналов и без восстановления.
- `closed` — вручную через UI (`POST /api/incidents/<id>/close` с необязательным `reason`; причина и автор сохраняются в `close_reason`/`closed_by` и показываются в карточке и в таблице **Архив**) либо автоматически по истечении `timeout` Alertmanager.
- `merged` — авария внутри мастера (RCA), закрывается вместе с ним.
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
