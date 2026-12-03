# OLT Manager — REST API v1

Base URL: `http://host:5000/api/v1`

## Аутентификация

Все endpoints (кроме `/health`) требуют заголовок:
```
X-API-Key: <ключ>
```

Ключи создаются в Настройках → API ключи (только admin через браузер).

## Имена интерфейсов

Везде принимаются оба формата, можно смешивать:

| Платформа | Порт OLT | ONU |
|-----------|----------|-----|
| ZTE C300/C320 | `gpon-olt_1/1/3` | `gpon-onu_1/1/3:5` |
| ZTE C620/C600 | `gpon_olt-1/1/3` | `gpon_onu-1/1/3:5` |

В ответах используется формат `gpon-olt_` / `gpon-onu_`. В URL двоеточие и слэши можно не кодировать
(`/onu/OLT1/gpon-onu_1/1/3:5`).

## Формат ответа

```json
{"ok": true, "data": {...}}
{"ok": false, "error": "сообщение"}
```

---

## Health

### `GET /health`
Проверка доступности. Авторизация не нужна.

**Ответ:**
```json
{
  "data": {
    "version": "1",
    "bras_connected": {"BRAS1": true},
    "time": "2026-05-22T12:00:00"
  }
}
```

---

## ONU — поиск

### `GET /onu/search?sn=ZTEGXXXXXXXX`
Поиск ONU по серийнику в кеше Oxidized. **Мгновенно, без телнета.**

| Параметр | Описание |
|----------|----------|
| `sn` | Серийный номер. Поддерживает `*` в конце: `ZTEG*` |

**Ответ:**
```json
{
  "data": {
    "sn": "ZTEGC101F94F",
    "count": 1,
    "found": [
      {"olt": "OLT_SNT_Michurinec", "onu_addr": "gpon-onu_1/1/3:116",
       "sn": "ZTEGC101F94F", "olt_ip": "10.21.123.4"}
    ]
  }
}
```

### `GET /onu/<olt>/search?sn=ZTEGXXXXXXXX`
Поиск ONU на конкретном OLT через телнет (актуально если Oxidized не синхронизирован).

---

## ONU — диагностика

> **Совет:** используй `/onu/info` вместо `/onu/<olt>/<onu>` — избегает проблем с URL-энкодингом слэшей.

### `GET /onu/info?olt=<olt>&onu=<onu_addr>`
Полная диагностика ONU: статус, сигналы, MAC, история.

| Параметр | Пример |
|----------|--------|
| `olt` | `OLT_SNT_Michurinec` |
| `onu` | `gpon-onu_1/1/3:116` |

**Ответ:**
```json
{
  "data": {
    "olt": "OLT_SNT_Michurinec",
    "onu": "gpon-onu_1/1/3:116",
    "info": {"Admin State": "enable", "Omcc State": "up", "Phase": "working", ...},
    "history": [...],
    "signals": {"onu_rx": -20.5, "olt_rx": -18.2, "olt_tx": 3.0, "onu_tx": 2.0},
    "macs": [{"mac": "44f7.709f.4b3c", "vlan": "1401", "vendor": "TP-Link"}]
  }
}
```

### `GET /onu/<olt>/gpon-onu_1%2F1%2F3:116`
То же самое, но через path (слэши нужно энкодить: `/` → `%2F`).

### `GET /onu/<olt>/gpon-onu_1%2F1%2F3:116/signal`
Только оптический сигнал (быстрее).

**Ответ:**
```json
{"data": {"signals": {"onu_rx": -20.5, "olt_rx": -18.2, ...}, "online": true}}
```

### `GET /onu/<olt>/gpon-onu_1%2F1%2F3:116/macs`
Только MAC-таблица.

### `GET /onu/<olt>/gpon-onu_1%2F1%2F3:116/eth`
Статус ETH-портов ONU.

---

## ONU — действия

### `GET /onu/<olt>/gpon-onu_1%2F1%2F3:116/action?action=<action>`
Выполнить действие над **одной ONU**, указанной в адресе (`gpon-onu_X/X/X:N`).

> ⚠️ Все действия здесь затрагивают **только эту ONU** и никогда не трогают
> весь PON-порт. Операции над всем портом (`shutdown`/`enable`/`reset` порта) —
> в разделе [Порт → `GET /port/<olt>/action`](#порт).

| action | Команда OLT (на `gpon-onu_X/X/X:N`) | Описание |
|--------|-------------------------------------|----------|
| `reboot` | `reboot` в `pon-onu-mng` | Перезагрузить ONU |
| `disable_onu` | `disable` на интерфейсе ONU | Отключить ONU (disable) |
| `enable_onu` | `enable` на интерфейсе ONU | Включить ONU (enable) |
| `shutdown_onu` | `shutdown` на интерфейсе ONU | Административно выключить ONU |
| `no_shutdown_onu` | `no shutdown` на интерфейсе ONU | Снять выключение ONU |
| `delete` | `no onu N` на порту | Удалить регистрацию этой ONU |
| `save` | `write` | Сохранить конфиг OLT |
| `flap` | `eth_0/N state lock/unlock` | Flap ETH-портов ONU (обязательный параметр `ports=1,2`) |

**Параметры:**

| Параметр | Описание |
|----------|----------|
| `action` | Одно из значений выше |
| `ports` | Только для `flap`: список ETH-портов ONU через запятую, напр. `1,2` |

**Примеры:**
```bash
# Перезагрузить ONU
curl "http://host:5000/api/v1/onu/OLT_Name/gpon-onu_1%2F1%2F3:116/action?action=reboot" -H "X-API-Key: ..."
# Отключить / включить эту ONU
curl "http://host:5000/api/v1/onu/OLT_Name/gpon-onu_1%2F1%2F3:116/action?action=disable_onu" -H "X-API-Key: ..."
curl "http://host:5000/api/v1/onu/OLT_Name/gpon-onu_1%2F1%2F3:116/action?action=enable_onu"  -H "X-API-Key: ..."
# Flap ETH-портов 1 и 2 этой ONU
curl "http://host:5000/api/v1/onu/OLT_Name/gpon-onu_1%2F1%2F3:116/action?action=flap&ports=1,2" -H "X-API-Key: ..."
```

> **Нужно выключить/сбросить весь PON-порт?** Используй
> `GET /port/<olt>/action?port=gpon-olt_1/1/3&action=shutdown|enable|reset`.

---

## ONU — регистрация

### `POST /onu/<olt>/register-auto` — простая регистрация

Обязательное поле одно — `sn`. Остальное заполняется так же, как в веб-интерфейсе после выбора серийника:

| Поле | Если не указано |
|------|-----------------|
| `olt_port` | порт, где ONU найдена в списке незарегистрированных (если SN там нет — `404`) |
| `type` | по модели ONU из Настроек → ONU маппинг (платформа учитывается), иначе тип по умолчанию |
| `lead` | первый свободный ID на порту (SNMP, при неудаче Telnet) |
| `line_profile`, `service_profile` | определяются по SN и профилям OLT |
| `vlan` | берётся из сервисного профиля; если определить нельзя — `422`, передайте `vlan` сами |

Любое поле можно передать и тем самым переопределить. Дополнительно: `replace` (заменить ONU с этим ID),
`description`, `eth_vlans`, `gem_services`, `pon_mng_extra`, `interface_extra`.
`dry_run: true` — ничего не отправлять на OLT, только показать, что было бы зарегистрировано.

```bash
# минимум
curl -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"sn":"GPON506D28ED"}' http://host:5000/api/v1/onu/OLT_Manushino/register-auto

# сначала посмотреть план
curl -X POST ... -d '{"sn":"GPON506D28ED","dry_run":true}' .../register-auto
```

Ответ (`dry_run: true`):
```json
{"ok": true, "data": {"dry_run": true, "plan": {
  "olt_port": "gpon-olt_1/1/9", "sn": "GPON506D28ED", "lead": 10, "lead_source": "snmp",
  "type": "1ETH-bridge", "line_profile": "GPON", "service_profile": "", "vlan": "1229"}}}
```
Ответ при регистрации: `onu_iface`, `olt_port`, `lead`, `vlan`, `type`, `service_profile`, `line_profile`,
`result` (вывод OLT), `plan` и `diag_url` (ссылка на диагностику этой ONU).

| Код | Когда |
|-----|-------|
| 400 | неверный SN или поле |
| 404 | SN нет среди незарегистрированных и не передан `olt_port` |
| 409 | ONU уже на этом порту, либо нет свободных ID |
| 422 | VLAN не определён — передайте `vlan` |
| 429 | тот же SN уже регистрировался через `register-auto` менее N минут назад (заголовок `Retry-After`, секунд) |
| 503 | OLT недоступна |

**Пауза против двойной регистрации.** После успешного вызова серийник блокируется на заданное время
(Настройки → Unconfigured ONU → «Регистрация через API», по умолчанию 5 минут, `0` — выключить).
Неудачный вызов паузу не включает. Обойти паузу: `"force": true`. `dry_run` паузу не затрагивает.
Пауза хранится в памяти процесса и сбрасывается при перезапуске.

### `POST /onu/<olt>/register` — полная регистрация

Все параметры задаёт клиент. Обязательны `olt_port`, `sn`, `vlan`; остальное необязательно
(`lead` по умолчанию 1, `type`, `line_profile`, `service_profile`, `eth_vlans`, `gem_services`,
`replace`, `description`, `pon_mng_extra`, `interface_extra`). Поле `bridge` больше не используется:
тип ONU определяет схему регистрации.

```json
{"olt_port": "gpon-olt_1/1/3", "sn": "ZTEGC1007AB2", "vlan": "1401", "lead": 5, "type": "ZTE-F660"}
```

---

## OLT

### `GET /olt/unconfigured` — незарегистрированные ONU на всех OLT

По умолчанию отдаёт данные фонового мониторинга (мгновенно; обновляются раз в `rogue_check_interval`
секунд, время проверки — `checked_at`). `?live=1` — опросить все OLT прямо сейчас (параллельно, медленнее).

```json
{"ok": true, "live": false, "data": {"total": 2, "olts": {
  "OLT_Manushino": {"count": 1, "source": "snmp", "checked_at": "2026-11-30T10:00:00",
    "onus": [{"sn": "GPON506D28ED", "port": "gpon-olt_1/1/9", "model": "POINT-ONU-XPON",
              "version": "V3.3.8", "suggested_type": "1ETH-bridge"}]},
  "OLT_Gubernsky": {"count": 0, "onus": [], "error": "timeout"}}}}
```
Если у OLT есть `error`, список для неё пуст: данные не хранятся, пока проверка не проходит.

### `GET /olt/<olt>/unconfigured`
Незарегистрированные ONU одной OLT (в реальном времени: SNMP, при неудаче Telnet). Те же поля, что выше.

### `GET /olt/<olt>/profiles`
Типы ONU / сервисные профили: из кэша Oxidized, иначе с OLT (для C620 — `show onu-type`).

---

## BRAS

### `GET /bras/sessions?q=<mac|username>`
Поиск сессий BRAS.

| Параметр | Пример |
|----------|--------|
| `q` | MAC: `44:f7:70:9f:4b:3c` или логин: `15510134` |

**Ответ:**
```json
{
  "data": [
    {
      "username": "15510134",
      "cpe": "44f7.709f.4b3c",
      "ip": "10.x.x.x",
      "bras": "BRAS1",
      "interface": "epon0/2:1:58d9d5cc9749",
      "port": "gpon-onu_1/1/3:116"
    }
  ],
  "count": 1
}
```

> Для сброса сессии бери поле `interface` (оно передаётся в URL) и поле `bras`
> (в какой BRAS отправлять команду) именно из этого ответа.

### `DELETE /bras/sessions/<interface>`
Сбросить сессию BRAS.

Нужно указать, **на каком именно BRAS** сбрасывать сессию — один и тот же
`interface` может существовать на нескольких BRAS. Значения `interface` и `bras`
берутся напрямую из соответствующих полей ответа `/bras/sessions`.

`bras` можно передать двумя способами (тело DELETE-запроса вырезается многими
HTTP-клиентами, поэтому query-параметр надёжнее):

| Способ | Пример |
|--------|--------|
| Query-параметр (рекомендуется) | `?bras=BRAS1` |
| JSON-тело | `{"bras": "BRAS1"}` |

**Примеры:**
```bash
# 1. Найти сессию — берём поля bras и interface из результата
curl "http://host:5000/api/v1/bras/sessions?q=15510134" -H "X-API-Key: ..."

# 2. Сбросить (interface из результата, обычно нужно URL-энкодить слэши)
curl -X DELETE "http://host:5000/api/v1/bras/sessions/epon0%2F2:1:58d9d5cc9749?bras=BRAS1" \
     -H "X-API-Key: ..."
```

**Ответ:**
```json
{"ok": true, "result": "...", "bras": "BRAS1", "interface": "epon0/2:1:58d9d5cc9749"}
```

**Ошибки:**
- `400` — не передан `bras`
- `404` — указанный `bras` не сконфигурирован (в ответе список известных BRAS)

### `GET /bras/traffic?bras=BRAS1&interface=<iface>`
Счётчики трафика по интерфейсу.

---

## История миграций

### `GET /migrations`
| Параметр | Описание |
|----------|----------|
| `page` | Страница (default: 1) |
| `per_page` | Записей на страницу (default: 50) |
| `search` | Поиск по SN/порту/оператору |
| `source_olt` | Фильтр по источнику |
| `target_olt` | Фильтр по назначению |

---

## Пример на Python

```python
import urllib.request, urllib.parse, json

API = 'http://10.21.250.22:5000'
KEY = 'ВАШ_КЛЮЧ'

def api_get(path):
    req = urllib.request.Request(f'{API}/api/v1{path}',
                                  headers={'X-API-Key': KEY})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())['data']

# 1. Найти ONU по серийнику
result = api_get(f'/onu/search?{urllib.parse.urlencode({"sn": "ZTEGC101F94F"})}')
item = result['found'][0]
olt, onu = item['olt'], item['onu_addr']

# 2. Получить диагностику
params = urllib.parse.urlencode({'olt': olt, 'onu': onu})
info = api_get(f'/onu/info?{params}')
print(info['signals'])
print(info['macs'])

# 3. Перезагрузить
onu_enc = onu.replace('/', '%2F')
req = urllib.request.Request(
    f'{API}/api/v1/onu/{olt}/{onu_enc}/action?action=reboot',
    headers={'X-API-Key': KEY}
)
with urllib.request.urlopen(req) as r:
    print(json.loads(r.read()))
```

---

## Коды ошибок

| Код | Причина |
|-----|---------|
| 400 | Неверные параметры |
| 409 | Конфликт (ONU уже зарегистрирована, нет свободных ID) |
| 422 | Не удалось определить значение автоматически — передайте его |
| 503 | OLT недоступна |
| 401 | Нет или неверный API ключ |
| 403 | Недостаточно прав |
| 404 | OLT/ONU не найден |
| 500 | Внутренняя ошибка (смотри `journalctl -u olt-man`) |

---

## Порт

### `GET /port/<olt>/signals?port=gpon-olt_1/1/1`
Сигналы всех ONU на порту через SNMP.

**Ответ:**
```json
{
  "data": {
    "olt": "OLT_Name", "port": "gpon-olt_1/1/1", "count": 54,
    "entries": [
      {"onu_addr": "gpon-onu_1/1/1:1", "onu_rx": -21.5, "onu_tx": 2.0,
       "olt_rx": -20.1, "olt_tx": 3.0, "atten_dn": 24.5, "atten_up": 23.1}
    ]
  }
}
```

### `GET /port/<olt>/state?port=gpon-olt_1/1/1[&phase=working]`
Состояния ONU на порту. Опциональный фильтр `phase`: working, LOS, OffLine и т.д.

**Ответ:**
```json
{
  "data": {
    "olt": "OLT_Name", "port": "gpon-olt_1/1/1", "count": 54,
    "states": [
      {"onu_addr": "gpon-onu_1/1/1:1", "sn": "ZTEGC1007AB2",
       "phase": "working", "admin": "enable", "type": "ZTE-F660"}
    ]
  }
}
```

### `GET /port/<olt>/action?port=gpon-olt_1/1/1&action=<action>`
Действие над портом.

| action | Описание |
|--------|----------|
| `shutdown` | Административно отключить порт |
| `enable` | Включить порт |
| `reset` | Сброс порта |
| `save` | Write all |

**Примеры:**
```bash
curl "http://host:5000/api/v1/port/OLT_Name/state?port=gpon-olt_1/1/1" -H "X-API-Key: ..."
curl "http://host:5000/api/v1/port/OLT_Name/signals?port=gpon-olt_1/1/1" -H "X-API-Key: ..."
curl "http://host:5000/api/v1/port/OLT_Name/action?port=gpon-olt_1/1/1&action=shutdown" -H "X-API-Key: ..."
```

---

## OLT — состояние всех ONU

### `GET /olt/<olt>/state[?phase=working]`
Состояния всех ONU на OLT (все порты). Опциональный фильтр по фазе.

**Ответ:**
```json
{
  "data": {
    "olt": "OLT_Name",
    "count": 128,
    "summary": {"working": 120, "LOS": 5, "OffLine": 3},
    "states": [
      {"onu_addr": "gpon-onu_1/1/1:1", "sn": "ZTEGC1007AB2",
       "phase": "working", "admin": "enable", "type": "ZTE-F660"}
    ]
  }
}
```

**Примеры:**
```bash
# Все ONU
curl "http://host:5000/api/v1/olt/OLT_Name/state" -H "X-API-Key: ..."

# Только офлайн
curl "http://host:5000/api/v1/olt/OLT_Name/state?phase=LOS" -H "X-API-Key: ..."
```

---

## Адресная книга

### `GET /address/by_sn?sn=ZTEGC1007AB2`
Получить запись из адресной книги по серийному номеру ONU.
Поддерживает wildcard: `sn=ZTEG*`

**Ответ (один):**
```json
{"data": {"sn": "ZTEGC1007AB2", "login": "15510134", "address": "ул. Ленина 1", "updated_at": "..."}}
```

**Ответ (wildcard — несколько):**
```json
{"data": [...], "count": 5}
```

**404** если не найден.

## Физические GPON-порты и время опроса

`GET /api/v1/olt/<olt>/ports` опрашивает IF-MIB::ifDescr по SNMP с community из настроек OLT. Возвращает физические GPON-порты ZTE, включая порты без ONU, в порядке полка/слот/порт. Успешный опрос без совпадений возвращает пустой массив. Пример тела ответа:

```json
{"ok":true,"data":{"olt":"OLT_Name","count":1,"ports":[{"id":"gpon-olt_1/2/9","name":"gpon-olt_1/2/9","ifindex":268503040}]}}
```

Ответы HTTP 200 для `/olt/<olt>/ports`, `/port/<olt>/state` и деталей ONU (обе формы URL) содержат `X-Observed-At` — время завершения опроса по часам сервера в UTC, например `2026-11-30T20:05:33Z`.

В деталях поле `data.last_offline_at` содержит последнее отключение с явным смещением UTC, например `2026-11-30T23:04:51+03:00`. Нулевые даты пропускаются. Если история пуста, содержит некорректную дату или время отключения без смещения, значение равно `null`. Исходные время и причина доступны в `data.history`. На ZTE с обычными локальными CLI-метками ожидается `null`.
