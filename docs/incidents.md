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
```
# Radius Stop на порту (circuit содержит алиас OLT и gpon-onu_1/5/3:N)
"Acct-Status-Type":="Stop" "Agent-Circuit-Id":~"(?i)(OLT1|olt1\\-a).*gpon-onu_1/5/3:"
# Причины разрыва
... | stats by ("Acct-Terminate-Cause") count()
# Start для сверки — то же с "Start"
# Syslog OLT/коммутатора
"hostname":in("OLT1","10.1.1.1") _msg:~"(?i)link.?down|dying.?gasp|\\blos\\b|sfp|power|reboot"
```
API: `POST /select/logsql/query` (`query`, `start`, `end`, `limit`).

## Статусы
active → partial (часть сессий поднялась) → recovered (≥ recovery_full_pct, авто).
closed — вручную. merged — авария внутри мастера (RCA), закрывается вместе с ним.
Теги причины: olt_unreachable, mass_dying_gasp, mass_los, power_outage, switch_down, uplink_down, olt_ports.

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
