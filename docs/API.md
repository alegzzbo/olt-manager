# OLT Manager — REST API v1

Base URL: `http://host:5000/api/v1`

---

## Содержание

- [Аутентификация, роли и безопасность](#аутентификация-роли-и-безопасность)
- [Имена OLT и интерфейсов](#имена-olt-и-интерфейсов)
- [Источник данных (SNMP-first) и заголовок `X-Observed-At`](#источник-данных-snmp-first-и-заголовок-x-observed-at)
- [Формат ответа](#формат-ответа)
- [Health](#health)
- [Управление API-ключами](#управление-api-ключами)
- [OLT — поиск по IP, порты, профили, состояния](#olt--поиск-по-ip-порты-профили-состояния)
- [Порт — сигналы, состояния ONU, действия](#порт--сигналы-состояния-onu-действия)
- [ONU — поиск](#onu--поиск)
- [ONU — диагностика](#onu--диагностика)
- [ONU — действия](#onu--действия)
- [ONU — регистрация](#onu--регистрация)
- [BRAS](#bras)
- [История сигналов ONU](#история-сигналов-onu)
- [Проверка аварий по логину](#проверка-аварий-по-логину)
- [История миграций](#история-миграций)
- [Адресная книга](#адресная-книга)
- [Пример интеграции на Python](#пример-интеграции-на-python)
- [Коды ошибок HTTP](#коды-ошибок-http)

---

## Аутентификация, роли и безопасность

Все эндпоинты, кроме `GET /health`, требуют авторизации одним из двух способов:

1. **API-ключ (рекомендуется для интеграций и скриптов):**
   ```http
   X-API-Key: <40-символьный hex-ключ>
   ```
   Ключи создаются в веб-интерфейсе (**Настройки → API ключи**) или через `/api/v1/keys` под сессией администратора. Запросы с валидным `X-API-Key` освобождены от CSRF-проверки; для `/api/*` действует rate limiting (до 300 запросов в минуту для `X-API-Key`, до 240 для авторизованной браузерной сессии, до 60 без авторизации).
2. **Сессионная cookie браузера:**
   * Для `POST`/`PUT`/`DELETE`/`PATCH` требуется заголовок `X-Requested-With: XMLHttpRequest` (защита от CSRF).
   * На изменяющих маршрутах `/onu/.../action` и `/port/.../action` вызов через `GET` по cookie-сессии запрещён (`405`) — используйте `POST` или `X-API-Key`.

### Роли

| Роль | Доступные операции в `/api/v1` |
|------|-------------------------------|
| `admin` | Все эндпоинты; при наличии админ-сессии также `/keys` |
| `user` | Все эндпоинты чтения, диагностики, регистрации, BRAS и действий |
| `installer` | **Только** `GET /olt/unconfigured`, `POST /onu/<olt>/register-auto` (ограниченный набор полей) и `GET /onu/<olt>/<onu>/signal`. На остальные запросы возвращается `403` |

---

## Имена OLT и интерфейсов

* **Имя OLT (`<olt>`):** поддерживаются основное имя из настроек, алиасы и варианты написания без учёта регистра, `_`/`-`/пробелов (например, `OLT_Gubernsky_MKD` и `olt-gubernsky-mkd`). На обновлённых эндпоинтах при неизвестной OLT возвращается `404`.
* **Имена интерфейсов:** принимаются оба формата (C300/C320 и C620/C600), можно смешивать в URL, query-параметрах и JSON-теле — сервер нормализует их автоматически:

| Платформа | Порт OLT | ONU |
|-----------|----------|-----|
| ZTE C300/C320 | `gpon-olt_1/1/3` | `gpon-onu_1/1/3:5` |
| ZTE C620/C600 | `gpon_olt-1/1/3` | `gpon_onu-1/1/3:5` |

В ответах всегда возвращается канонический вид `gpon-olt_` / `gpon-onu_`. В URL слэши и двоеточие в пути при желании можно не кодировать (`/onu/OLT1/gpon-onu_1/1/3:5`), либо передавать параметры через query (`/onu/info?olt=...&onu=...`).

---

## Источник данных (SNMP-first) и заголовок `X-Observed-At`

Для ZTE с настроенным SNMP `community` эндпоинты чтения (`/olt/<olt>/ports`, `/port/<olt>/signals`, `/port/<olt>/state`, `/olt/<olt>/state`, `/onu/.../signal`, `/onu/.../macs`, полная диагностика ONU) сначала опрашивают устройство по **SNMP**. Если `community` не задан, вендор не ZTE или SNMP недоступен/вернул пустой результат (кроме `/olt/<olt>/ports` и `/port/<olt>/signals`, работающих только по SNMP), используется **Telnet** как запасной вариант.

Отличия SNMP-ответа от Telnet:
* в состояниях ONU (`/port/<olt>/state`, `/olt/<olt>/state`) поля `omcc` и `channel` при чтении по SNMP пустые (`""`);
* на `/olt/<olt>/state` поле `type` дополнительно подтягивается из кэша Oxidized (если он заполнен).

### Заголовок `X-Observed-At`

Успешные ответы (`HTTP 200`) эндпоинтов наблюдения содержат заголовок:

```http
X-Observed-At: 2026-12-03T07:10:34Z
```

Это время завершения опроса по часам сервера в UTC (формат ISO-8601 с точностью до секунд и суффиксом `Z`). В ответах с ошибками (`4xx`/`5xx`) заголовок `X-Observed-At` не передаётся.

Заголовок возвращается для:
* `GET /olt/<olt>/ports`
* `GET /port/<olt>/state`
* `GET /olt/<olt>/state`
* `GET /onu/info`
* `GET /onu/<olt>/<onu>`

---

## Формат ответа

Успех:
```json
{"ok": true, "data": {...}}
```
*(Некоторые эндпоинты также добавляют служебные поля верхнего уровня, например `count`, `live`, `source`, `result`, `total`, `page`, `per_page`.)*

Ошибка:
```json
{"ok": false, "error": "сообщение"}
```
При ошибках валидации регистрации (`400`) дополнительно передаётся объект `errors` с полями.

---

## Health

### `GET /health`
Проверка доступности сервиса и состояния подключений к BRAS (в режиме `OLT_CONNECTION_OWNER=service` статус BRAS читается из выделенного сервиса соединений по RPC; при недоступности сервиса соединений возвращается `503`). Авторизация не требуется.

**Ответ (`200`):**
```json
{
  "ok": true,
  "data": {
    "version": "1",
    "bras_connected": {"BRAS1": true},
    "time": "2026-12-03T10:30:00.123456"
  }
}
```

---

## Управление API-ключами

Доступно **только по сессионной cookie администратора** (использование `X-API-Key` здесь не допускается).

### `GET /keys`
Список всех ключей (значение `key` замаскировано до первых 8 символов + `…`).

### `POST /keys`
Создать новый API-ключ. Возвращает полный ключ **один раз при создании**.

**Тело запроса (JSON):**
```json
{"name": "netbox-sync", "role": "user"}
```
* `name` (обязательно) — понятное имя интеграции.
* `role` (по умолчанию `"user"`) — `"user"` или `"admin"`.

### `DELETE /keys/<key_prefix>`
Отключить, включить или удалить ключ по его имени (`name`) или префиксу ключа (например, первые 8 символов).

**Тело запроса (JSON, опционально):**
```json
{"action": "disable"}
```
* `action`: `"disable"` (по умолчанию), `"enable"` или `"delete"`.
* **404**, если ключ не найден.

---

## OLT — поиск по IP, порты, профили, состояния

### `GET /olt/lookup?ip=<ip>`
Найти настроенную OLT по её IP-адресу управления (поле `host` в настройках). Работает по конфигурации без обращения к оборудованию.

| Параметр | Обязательный | Описание |
|----------|--------------|----------|
| `ip` | Да (ровно 1 раз) | IPv4 или IPv6 адрес без маски (CIDR и DNS-имена отклоняются). Эквивалентные записи IPv6 нормализуются |

**Пример:**
```bash
curl "http://host:5000/api/v1/olt/lookup?ip=192.0.2.10" -H "X-API-Key: $KEY"
```

**Ответ (`200`):**
```json
{
  "ok": true,
  "data": {
    "olt": "OLT_Manushino",
    "ip": "192.0.2.10"
  }
}
```
Используйте `data.olt` как `<olt>` в последующих запросах API.

**Ошибки:**
* **400** — параметр `ip` отсутствует, передан несколько раз, пустой, содержит маску/DNS-имя или некорректный адрес.
* **404** — OLT с таким `host` не найдена (записи с DNS-именем в `host` пропускаются).
* **409** — найдено несколько OLT с одинаковым IP управления.

---

### `GET /olt/<olt>/ports`
Получить список физических GPON-портов ZTE через `IF-MIB::ifDescr` по SNMP (включая пустые порты без зарегистрированных ONU). Требует настроенного SNMP `community` на OLT.

Порты возвращаются с каноническими именами (`gpon-olt_X/X/X`), отсортированными по координатам `полка / слот / порт`. Ответ содержит заголовок `X-Observed-At`.

**Пример:**
```bash
curl -i "http://host:5000/api/v1/olt/OLT_Name/ports" -H "X-API-Key: $KEY"
```

**Ответ (`200`, с заголовком `X-Observed-At`):**
```json
{
  "ok": true,
  "data": {
    "olt": "OLT_Name",
    "count": 2,
    "ports": [
      {"id": "gpon-olt_1/2/9", "name": "gpon-olt_1/2/9", "ifindex": 268503040},
      {"id": "gpon-olt_1/2/10", "name": "gpon-olt_1/2/10", "ifindex": 268503296}
    ]
  }
}
```
При успешном опросе OLT без совпадающих GPON-интерфейсов возвращается `200` с `ports: []`, `count: 0`.

**Ошибки:**
* **400** — для OLT не настроен SNMP `community`.
* **404** — неизвестная OLT.
* **504** — таймаут SNMP-опроса OLT.

---

### `GET /olt/unconfigured`
Незарегистрированные (обнаруженные) ONU на **всех** OLT.

| Параметр | Описание |
|----------|----------|
| `live` | По умолчанию (`0`/не указан) отдаёт кэш фонового опроса (`rogue_check_interval`, поле `checked_at`). `live=1` (`1`/`true`/`yes`) запускает параллельный живой опрос всех OLT |

**Ответ (`200`):**
```json
{
  "ok": true,
  "live": false,
  "data": {
    "total": 2,
    "olts": {
      "OLT_Manushino": {
        "count": 1,
        "source": "snmp",
        "checked_at": "2026-11-30T10:00:00",
        "onus": [
          {
            "sn": "GPON506D28ED",
            "port": "gpon-olt_1/1/9",
            "model": "POINT-ONU-XPON",
            "version": "V3.3.8",
            "suggested_type": "1ETH-bridge"
          }
        ]
      },
      "OLT_Gubernsky": {
        "count": 0,
        "onus": [],
        "error": "timeout"
      }
    }
  }
}
```
Если у OLT есть `error`, массив `onus` пуст — устаревшие данные при сбое не отдаются.

---

### `GET /olt/<olt>/unconfigured`
Незарегистрированные ONU одной OLT в реальном времени (SNMP, при неудаче Telnet).

**Ответ (`200`):**
```json
{
  "ok": true,
  "source": "snmp",
  "data": [
    {
      "sn": "GPON506D28ED",
      "port": "gpon-olt_1/1/9",
      "model": "POINT-ONU-XPON",
      "version": "V3.3.8",
      "suggested_type": "1ETH-bridge"
    }
  ]
}
```

---

### `GET /olt/<olt>/profiles`
Список типов ONU / сервисных профилей OLT (сначала из кэша Oxidized, иначе через Telnet — для C620 `show onu-type`).

**Ответ (`200`):**
```json
{
  "ok": true,
  "source": "oxidized",
  "data": ["1ETH-bridge", "4ETH-bridge", "ZTE-F660"]
}
```

---

### `GET /olt/<olt>/state[?phase=<phase>]`
Состояния всех ONU на всей OLT (все порты). При наличии SNMP сначала читает таблицы phase/admin/SN по SNMP, иначе использует Telnet `sh gpon onu state`, затем дополняет `type` и недостающие `sn` из кэша Oxidized / SNMP.

| Параметр | Описание |
|----------|----------|
| `phase` | Опциональный фильтр фазы без учёта регистра (например, `working`, `LOS`, `OffLine`, `DyingGasp`) |

**Ответ (`200`, с заголовком `X-Observed-At`):**
```json
{
  "ok": true,
  "data": {
    "olt": "OLT_Name",
    "count": 128,
    "summary": {"working": 120, "LOS": 5, "OffLine": 3},
    "states": [
      {
        "onu_addr": "gpon-onu_1/1/1:1",
        "idx": "1/1/1:1",
        "sn": "ZTEGC1007AB2",
        "phase": "working",
        "admin": "enable",
        "omcc": "",
        "channel": "",
        "type": "ZTE-F660"
      }
    ]
  }
}
```
**Ошибки:** `404` (неизвестная OLT), `503` (OLT недоступна).

---

## Порт — сигналы, состояния ONU, действия

### `GET /port/<olt>/signals?port=gpon-olt_1/1/1`
Оптические сигналы всех ONU на одном GPON-порту через SNMP (требуется `community`).

| Параметр | Обязательный | Описание |
|----------|--------------|----------|
| `port` | Да | Координаты PON-порта (`gpon-olt_X/X/X` или `gpon_olt-X/X/X`) |

**Ответ (`200`):**
```json
{
  "ok": true,
  "data": {
    "olt": "OLT_Name",
    "port": "gpon-olt_1/1/1",
    "count": 54,
    "entries": [
      {
        "onu_addr": "gpon-onu_1/1/1:1",
        "onu_rx": -21.5,
        "onu_tx": 2.0,
        "olt_rx": -20.1,
        "olt_tx": 3.0,
        "atten_dn": 24.5,
        "atten_up": 23.1
      }
    ]
  }
}
```

---

### `GET /port/<olt>/state?port=gpon-olt_1/1/1[&phase=working]`
Состояния всех ONU на одном GPON-порту (SNMP-first, при ошибке/пустом SNMP — Telnet `sh gpon onu state` с обогащением серийных номеров через SNMP или `show gpon onu baseinfo`).

| Параметр | Обязательный | Описание |
|----------|--------------|----------|
| `port` | Да | Координаты PON-порта (`gpon-olt_X/X/X` или `gpon_olt-X/X/X`) |
| `phase` | Нет | Фильтр по фазе без учёта регистра (`working`, `LOS`, `OffLine`, `DyingGasp` и т.д.). Если не указан, пуст или `all` — возвращаются все ONU, включая оффлайн |

**Пример:**
```bash
curl -i "http://host:5000/api/v1/port/OLT_Name/state?port=gpon-olt_1/2/9" -H "X-API-Key: $KEY"
```

**Ответ для занятого порта (`200`, с заголовком `X-Observed-At`):**
```json
{
  "ok": true,
  "data": {
    "olt": "OLT_Name",
    "port": "gpon-olt_1/2/9",
    "count": 2,
    "states": [
      {
        "onu_addr": "gpon-onu_1/2/9:1",
        "idx": "1/2/9:1",
        "sn": "ZTEGC1007AB2",
        "phase": "working",
        "admin": "enable",
        "omcc": "enable",
        "channel": "1(GPON)"
      },
      {
        "onu_addr": "gpon-onu_1/2/9:2",
        "idx": "1/2/9:2",
        "sn": "ZTEGC1007AB3",
        "phase": "OffLine",
        "admin": "enable",
        "omcc": "disable",
        "channel": "1(GPON)"
      }
    ]
  }
}
```
* `onu_addr` — канонический адрес ONU (`gpon-onu_X/X/X:N`), `idx` — индекс без префикса (`X/X/X:N`).
* `sn` — серийный номер (или `""`, если не удалось получить).
* При чтении через SNMP поля `omcc` и `channel` имеют значение `""`.
* При успешном опросе **пустого порта** возвращается `HTTP 200` с `count: 0`, `states: []` и заголовком `X-Observed-At`.

**Ошибки (без заголовка `X-Observed-At`):**
* **400** — некорректный или отсутствующий параметр `port`.
* **404** — неизвестная OLT.
* **502** — ошибка CLI OLT (`%Error ...`, `Invalid input`), пустой ответ или неожиданный нераспознанный формат вывода (в `error` возвращается диагностическое сообщение).
* **503** — OLT недоступна.

---

### `GET` / `POST /port/<olt>/action`
Выполнить действие над **всем PON-портом**. По cookie-сессии разрешён только `POST`, по `X-API-Key` — `GET` и `POST`.

| Параметр | Обязательный | Описание |
|----------|--------------|----------|
| `port` | Да | Координаты PON-порта (`gpon-olt_X/X/X`) |
| `action` | Да | Одно из: `shutdown`, `enable`, `reset`, `save` |

| `action` | Описание |
|----------|----------|
| `shutdown` | Административно отключить порт |
| `enable` | Включить порт (`no shutdown`) |
| `reset` | Сброс порта |
| `save` | Сохранить конфигурацию OLT (`write` / `save`) |

**Примеры:**
```bash
curl -X POST "http://host:5000/api/v1/port/OLT_Name/action" \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"port":"gpon-olt_1/1/1","action":"shutdown"}'

# Совместимый GET-вариант с X-API-Key
curl "http://host:5000/api/v1/port/OLT_Name/action?port=gpon-olt_1/1/1&action=enable" -H "X-API-Key: $KEY"
```

**Ответ (`200`):**
```json
{"ok": true, "result": "..."}
```

---

## ONU — поиск

### `GET /onu/search?sn=ZTEGXXXXXXXX`
Глобальный поиск ONU по серийнику в кэше Oxidized (БД `oxidized_cache`). **Мгновенно, без Telnet.**

| Параметр | Описание |
|----------|----------|
| `sn` | Серийный номер (регистр неважен). Поддерживает `*` в конце: `ZTEG*` |

**Ответ (`200`):**
```json
{
  "ok": true,
  "data": {
    "sn": "ZTEGC101F94F",
    "count": 1,
    "found": [
      {
        "olt": "OLT_SNT_Michurinec",
        "onu_addr": "gpon-onu_1/1/3:116",
        "sn": "ZTEGC101F94F",
        "olt_ip": "10.21.123.4"
      }
    ]
  }
}
```

### `GET /onu/<olt>/search?sn=ZTEGXXXXXXXX`
Поиск ONU по серийнику на конкретном OLT через Telnet (`sh gpon onu by sn <sn>`). Актуально, если кэш Oxidized ещё не обновился.

**Ответ (`200`):**
```json
{
  "ok": true,
  "data": {
    "sn": "ZTEGC101F94F",
    "found": ["gpon-onu_1/1/3:116"]
  }
}
```

---

## ONU — диагностика

> **Совет:** для полной диагностики используйте `/onu/info?olt=...&onu=...` вместо path-варианта `/onu/<olt>/<onu>` — так не возникает проблем с URL-энкодингом слэшей в прокси.

### `GET /onu/info?olt=<olt>&onu=<onu_addr>`
### `GET /onu/<olt>/<onu_addr>`
Полная диагностика ONU: `detail-info` (через Telnet), оптические сигналы и таблица MAC (SNMP-first, Telnet как запасной вариант).

| Параметр | Пример | Описание |
|----------|--------|----------|
| `olt` | `OLT_SNT_Michurinec` | Имя или алиас OLT |
| `onu` | `gpon-onu_1/1/3:116` | Адрес ONU (для path-формы слэши можно кодировать как `%2F`) |

**Ответ (`200`, с заголовком `X-Observed-At`):**
```json
{
  "ok": true,
  "data": {
    "olt": "OLT_SNT_Michurinec",
    "onu": "gpon-onu_1/1/3:116",
    "info": {
      "Admin State": "enable",
      "Omcc State": "up",
      "Phase state": "working"
    },
    "history": [
      {
        "Index": "1",
        "AuthpassTime": "2026-11-30 22:00:00",
        "OfflineTime": "0000-00-00 00:00:00",
        "Cause": "Online"
      }
    ],
    "last_offline_at": null,
    "signals": {
      "olt_rx": -18.2,
      "onu_tx": 2.0,
      "up_atten": 20.2,
      "olt_tx": 3.0,
      "onu_rx": -20.5,
      "dn_atten": 23.5
    },
    "macs": [
      {
        "mac": "44f7.709f.4b3c",
        "vlan": "1401",
        "vendor": "TP-Link"
      }
    ]
  }
}
```

**Поле `data.last_offline_at`:**
* Выбирает максимальное значение `OfflineTime` из `data.history`, пропуская нулевые даты (`0000-00-00 00:00:00`).
* Заполняется строкой ISO-8601 с явным смещением UTC (например, `"2026-11-30T23:04:51+03:00"`), если все ненулевые даты отключения имеют валидный формат и явный часовой пояс.
* Если `history` пуста, содержит нераспознанную дату или локальную дату без смещения UTC (стандартный вывод ZTE CLI), значение равно `null`. Исходные строки при этом всегда доступны в `data.history`.

**Ошибки:** `400` (неверный формат адреса ONU), `404` (неизвестная OLT или ошибка OLT в `detail-info`, например ONU не существует), `503` (OLT недоступна).

---

### `GET /onu/<olt>/<onu_addr>/signal`
Быстрый опрос только оптических сигналов ONU (SNMP-first, Telnet fallback). Доступен также роли `installer`.

**Ответ (`200`):**
```json
{
  "ok": true,
  "data": {
    "signals": {
      "olt_rx": -18.2,
      "onu_tx": 2.0,
      "up_atten": 20.2,
      "olt_tx": 3.0,
      "onu_rx": -20.5,
      "dn_atten": 23.5
    },
    "online": true
  }
}
```

### `GET /onu/<olt>/<onu_addr>/macs`
Только таблица MAC-адресов за ONU (SNMP-first, Telnet fallback) с определением вендора по OUI.

**Ответ (`200`):**
```json
{
  "ok": true,
  "data": [
    {"mac": "44f7.709f.4b3c", "vlan": "1401", "vendor": "TP-Link"}
  ]
}
```

### `GET /onu/<olt>/<onu_addr>/eth`
Статус Ethernet-портов ONU (через Telnet).

**Ответ (`200`):**
```json
{
  "ok": true,
  "data": [
    {"Interface": "eth_0/1", "AdminStatus": "enable", "OperStatus": "up", "Speed": "full-1000"}
  ]
}
```

---

## ONU — действия

### `GET` / `POST /onu/<olt>/<onu_addr>/action`
Выполнить действие над **одной ONU**, указанной в адресе (`gpon-onu_X/X/X:N`). По cookie-сессии разрешён только `POST`, по `X-API-Key` — `GET` и `POST`.

> ⚠️ Для операций над всем PON-портом используйте `/port/<olt>/action`.

| `action` | Команда OLT | Описание |
|----------|-------------|----------|
| `reboot` | `reboot` в `pon-onu-mng` | Перезагрузить ONU |
| `disable_onu` | `disable` на интерфейсе ONU | Отключить ONU (`disable`) |
| `enable_onu` | `enable` на интерфейсе ONU | Включить ONU (`enable`) |
| `shutdown_onu` | `shutdown` на интерфейсе ONU | Административно выключить ONU |
| `no_shutdown_onu` | `no shutdown` на интерфейсе ONU | Снять административное выключение ONU |
| `delete` | `no onu N` на порту | Удалить регистрацию этой ONU |
| `save` | `write` / `save` | Сохранить конфигурацию OLT |
| `flap` | `eth_0/N state lock/unlock` | Управление ETH-портами ONU (требует `ports=1,2`; режим задаётся `mode=flap\|lock\|unlock`, по умолчанию `flap`) |

**Параметры (query или JSON-тело при `POST`):**
* `action` — одно из значений выше.
* `ports` — обязательно только для `flap`, например `1,2` (или `["1", "2"]`).
* `mode` — необязательный режим для `flap`: `flap` (`lock` → 1 сек → `unlock`, по умолчанию), `lock` (только отключить ETH-порт), `unlock` (только включить ETH-порт).
* `no_unlock` — устаревший алиас (`true`/`1` эквивалентно `mode=lock`; конфликтует с `mode=flap`/`unlock`).

**Примеры:**
```bash
# Перезагрузить ONU
curl -X POST "http://host:5000/api/v1/onu/OLT_Name/gpon-onu_1%2F1%2F3:116/action" \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" -d '{"action":"reboot"}'

# Flap ETH-портов 1 и 2 через GET с X-API-Key
curl "http://host:5000/api/v1/onu/OLT_Name/gpon-onu_1%2F1%2F3:116/action?action=flap&ports=1,2" -H "X-API-Key: $KEY"

# Отключить ETH-порт 1 (только state lock)
curl -X POST "http://host:5000/api/v1/onu/OLT_Name/gpon-onu_1%2F1%2F3:116/action" \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"action":"flap","ports":["1"],"mode":"lock"}'

# Включить ETH-порт 1 (только state unlock)
curl -X POST "http://host:5000/api/v1/onu/OLT_Name/gpon-onu_1%2F1%2F3:116/action" \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"action":"flap","ports":["1"],"mode":"unlock"}'
```

---

## ONU — регистрация

### `POST /onu/<olt>/register-auto`
Упрощённая регистрация — достаточно передать только `sn`, остальные параметры подбираются автоматически как в веб-интерфейсе:

| Поле | Если не указано |
|------|-----------------|
| `olt_port` | Порт, на котором ONU обнаружена в списке незарегистрированных (если SN там не найден — `404`) |
| `type` | По модели ONU из Настроек → ONU маппинг (с учётом платформы), иначе тип по умолчанию |
| `lead` | Первый свободный ONU ID на порту (SNMP, при неудаче Telnet) |
| `line_profile`, `service_profile` | Определяются по SN и профилям OLT |
| `vlan` | Берётся из сервисного профиля; если определить нельзя — `422`, передайте `vlan` явно |

Если переданный `vlan` отличается от автоматически найденного или автоподбор не нашёл VLAN, без явного имени `service_profile` выбирается `simple`. В этом случае план содержит `simple_profile: true` и пустой `service_profile`. Правило действует и для `dry_run`, и для записи.

Любое поле можно передать и переопределить вручную. Дополнительно поддерживаются: `replace`, `description`, `eth_vlans`, `gem_services`, `pon_mng_extra`, `interface_extra`, `dry_run` (`true` — вернуть план без записи на OLT), `force` (`true` — обойти паузу повторной регистрации).

```bash
# Минимум
curl -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"sn":"GPON506D28ED"}' http://host:5000/api/v1/onu/OLT_Manushino/register-auto

# Предпросмотр плана без изменений на OLT
curl -X POST -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"sn":"GPON506D28ED","dry_run":true}' http://host:5000/api/v1/onu/OLT_Manushino/register-auto
```

**Ответ (`dry_run: true`, `200`):**
```json
{
  "ok": true,
  "data": {
    "dry_run": true,
    "plan": {
      "olt": "OLT_Manushino",
      "olt_port": "gpon-olt_1/1/9",
      "sn": "GPON506D28ED",
      "lead": 10,
      "lead_source": "snmp",
      "type": "1ETH-bridge",
      "line_profile": "GPON",
      "service_profile": "",
      "vlan": "1229"
    }
  }
}
```
При реальной регистрации в `data` возвращаются `olt`, `onu_iface`, `olt_port`, `lead`, `vlan`, `onu_type`, `service_profile`, `line_profile`, `result` (вывод OLT), `plan` и `diag_url`.

**Ограничения для роли `installer`:** принимаются только `sn`, `description`, `vlan`, `type`, `dry_run`, `force`. `olt_port` всегда берётся из списка незарегистрированных ONU, а `replace`, `lead`, `olt_port`, `*_extra` и прочие поля игнорируются (их имена возвращаются в `data.ignored_fields`).

**Пауза против двойной регистрации:** после успешной регистрации тот же `(olt, sn)` блокируется на `reg_auto_cooldown_min` минут (по умолчанию 5, хранится в памяти процесса, `0` — выключить). При срабатывании возвращается `429` с заголовком `Retry-After`. Неудачная регистрация и `dry_run` паузу не включают; `"force": true` обходит её.

---

### `POST /onu/<olt>/register`
Полная регистрация с явным заданием параметров. Обязательны `olt_port`, `sn`, `vlan`. Необязательные поля: `lead` (по умолчанию `1`), `type`, `line_profile` (автоопределение по SN, если не передан), `service_profile`, `eth_vlans`, `gem_services`, `replace`, `description`, `pon_mng_extra`, `interface_extra`.

Параметр `simple_profile: true` очищает `service_profile` и отключает подбор сервисного профиля по модели C620. Линейный профиль сохраняется. На C320 команда `profile line simple` отправляется без `remote`.

```json
{"olt_port": "gpon-olt_1/1/3", "sn": "ZTEGC1007AB2", "vlan": "1401", "lead": 5, "type": "ZTE-F660"}
```

---

## BRAS

### `GET /bras/sessions?q=<mac|username>`
Поиск абонентских сессий на всех настроенных BRAS.

| Параметр | Пример |
|----------|--------|
| `q` | MAC `44:f7:70:9f:4b:3c` или логин `15510134` |

**Ответ (`200`):**
```json
{
  "ok": true,
  "count": 1,
  "errors": [],
  "data": [
    {
      "username": "15510134",
      "cpe": "44f7.709f.4b3c",
      "ip": "10.x.x.x",
      "bras": "BRAS1",
      "interface": "epon0/2:1:58d9d5cc9749",
      "vlan": "2280",
      "port": "gpon-onu_1/1/3:116"
    }
  ]
}
```
Поле `vlan` содержит строку с номером из `Outer VLAN ID` и отсутствует, если BRAS не сообщил номер.

> Поля `interface` и `bras` для сброса сессии нужно брать напрямую из этого ответа.

### `DELETE /bras/sessions/<interface>`
Сброс сессии на конкретном BRAS (`bras` передаётся в query `?bras=BRAS1` или JSON-теле `{"bras": "BRAS1"}`).

```bash
curl -X DELETE "http://host:5000/api/v1/bras/sessions/epon0%2F2:1:58d9d5cc9749?bras=BRAS1" -H "X-API-Key: $KEY"
```

**Ответ (`200`):**
```json
{"ok": true, "result": "..."}
```

### `GET /bras/traffic?bras=BRAS1&interface=<iface>`
Счётчики пакетов и байтов на интерфейсе BRAS.

**Ответ (`200`):**
```json
{
  "ok": true,
  "data": {
    "input_bytes": 12345678,
    "input_packets": 98765,
    "output_bytes": 87654321,
    "output_packets": 123456
  }
}
```
При отсутствии ответа от BRAS возвращается `502`.

---

## История сигналов ONU

### `GET /signals/history`

Читает сохранённые замеры мониторинга без опроса OLT. Доступен ролям `user` и `admin`. Выберите один способ поиска.

| Параметры | Какие данные вернутся |
|---|---|
| `sn` | История одного серийного номера на всех интерфейсах. До 64 символов, сервер приводит SN к верхнему регистру |
| `olt` и `onu_iface` | История интерфейса со всеми заменами модема. Поддерживаются псевдонимы OLT и оба формата интерфейса. Для удалённой OLT укажите сохранённое имя |

`days` задаёт число дней от 1 до 365, по умолчанию 30. В режиме `period=calendar` (по умолчанию) сервер отсчитывает указанное число суток от момента запроса. В режиме `period=measured` сервер выбирает последние дни с замерами по заданному SN или интерфейсу и возвращает все точки каждого выбранного дня по UTC. Например, `days=2&period=measured` позволяет сравнить последний день до длительного отключения с первым днём после подключения. Значение `days=0` возвращает все сохранённые замеры в обоих режимах. Неполная пара параметров, смешение двух способов поиска, неверный интерфейс или период дают HTTP 400.

```bash
curl -G "http://host:5000/api/v1/signals/history" -H "X-API-Key: $KEY" \
  --data-urlencode "sn=ZTEGC1007AB2" --data-urlencode "days=7"
curl -G "http://host:5000/api/v1/signals/history" -H "X-API-Key: $KEY" \
  --data-urlencode "olt=OLT1" --data-urlencode "onu_iface=gpon_onu-1/1/3:5" --data-urlencode "days=0"
```

В ответе HTTP 200 объект `data` содержит следующие поля.

| Поле | Содержание |
|---|---|
| `mode`, `days` | Способ поиска (`sn` или `onu`) и выбранный период |
| `points` | Замеры от старых к новым. В каждом есть `ts` (Unix-секунды), `sn`, затухание `dn_atten` и `up_atten` в дБ, приём `onu_rx` и `olt_rx` в дБм. Отсутствующее значение равно `null`. При поиске по SN также указаны `olt` и `onu_iface` |
| `current`, `duplicate_online` | Последнее состояние или `null`. При поиске по SN приоритет у Online ONU. Если одновременно активны несколько интерфейсов с этим SN, флаг равен `true` |
| `sn_changes`, `sn_timeline` | Смены SN между замерами выбранного периода на интерфейсе и все сохранённые интервалы наблюдения SN (`first_seen_at`, `last_seen_at`). При поиске по SN массив замен пуст |
| `thresholds` | Текущие пороги затухания `atten_onu` и `atten_olt` в дБ |

Если за период нет замеров, `points` пуст. Период не ограничивает `current` и `sn_timeline`.

---

## Проверка аварий по логину

### `GET /incidents/by_login?login=abonent123`

Роли `user` и `admin` могут проверить полный RADIUS-логин без учёта регистра. Пустой логин или длина более 128 символов дают HTTP 400. Для логинов с символом `+` используйте URL-кодирование.

```bash
curl -G "http://host:5000/api/v1/incidents/by_login" -H "X-API-Key: $KEY" \
  --data-urlencode "login=abonent123"
```

Пример ответа HTTP 200 для случая, когда мониторинг уже подтвердил подъём ONU, а RADIUS Start ещё не поступил. Сервер в этом примере работает в часовом поясе UTC+3.

```json
{
  "ok": true,
  "data": {
    "login": "abonent123",
    "in_incident": true,
    "pending": true,
    "incident_ids": [42],
    "sessions": [
      {
        "incident_id": 42,
        "source_incident_id": 43,
        "olt": "OLT1",
        "port": "gpon-olt_1/1/3",
        "onu": "gpon-onu_1/1/3:5",
        "sn": "ZTEGC1007AB2",
        "stopped_at": "2027-01-01 10:01:00",
        "stopped_at_utc": "2027-01-01T07:01:00Z",
        "radius_started": false,
        "started_at": null,
        "onu_state": "up",
        "onu_up": true,
        "onu_up_at": "2027-01-01 10:03:00",
        "onu_up_at_utc": "2027-01-01T07:03:00Z"
      }
    ]
  }
}
```

- `in_incident` равно `true`, если логин найден хотя бы в одной аварии со статусом `active` или `partial`, включая её дочерние аварии.
- `pending` равно `true`, если хотя бы для одного такого отключения нет подтверждения RADIUS Start.
- `incident_ids` содержит номера основных аварий без дублей по убыванию. Архив исключён.
- `sessions` содержит записи логина по каждой исходной аварии. При объединении аварий `incident_id` указывает на основную аварию, а `source_incident_id` — на источник записи. Один логин может встретиться в нескольких записях одной группы.

| Поля записи | Значение |
|---|---|
| `olt`, `port`, `onu`, `sn` | Имя узла исходной аварии, порт, интерфейс ONU и серийный номер. При отсутствии порта в сессии используется порт исходной аварии. Неизвестные координаты могут быть пустыми |
| `stopped_at`, `radius_started`, `started_at` | Время RADIUS Stop, признак получения Start и время Start для этого отключения |
| `onu_state` | `up` — мониторинг подтвердил подъём, `down` — зафиксировал отключение и пока не подтвердил подъём, `unknown` — нет данных о состоянии. Сам по себе Start не меняет состояние ONU |
| `onu_up`, `onu_up_at` | Признак подъёма и момент, когда мониторинг его подтвердил. Фактическое включение могло произойти раньше |

Времена указаны по часам сервера. Для известных дат дополнительно передаются поля с суффиксом `_utc` в формате ISO 8601. Неизвестное время равно `null`. При наличии обоих подтверждений ответ содержит и `started_at`, и `onu_up_at`.

Если совпадений нет, оба флага равны `false`, а массивы `incident_ids` и `sessions` пусты. Проверка использует [сохранённые сессии аварий](incidents.md#список-аварий-и-архив) без нового опроса OLT или BRAS.

---

## История миграций

### `GET /migrations`
Журнал переносов ONU из БД.

| Параметр | Описание |
|----------|----------|
| `page` | Номер страницы (по умолчанию `1`) |
| `per_page` | Записей на страницу (`1..200`, по умолчанию `50`) |
| `search` | Подстрока поиска по `sn`, `source_port`, `target_port`, `operator` |
| `source_olt` | Точный фильтр по исходной OLT |
| `target_olt` | Точный фильтр по целевой OLT |

**Ответ (`200`):**
```json
{
  "ok": true,
  "total": 42,
  "page": 1,
  "per_page": 50,
  "data": [...]
}
```

---

## Адресная книга

### `GET /address/by_sn?sn=ZTEGC1007AB2`
Получить запись из адресной книги по серийному номеру ONU. Поддерживается wildcard `*` (например `sn=ZTEG*`).

**Ответ при точном совпадении с одной записью (`200`):**
```json
{
  "ok": true,
  "data": {
    "sn": "ZTEGC1007AB2",
    "login": "15510134",
    "address": "ул. Ленина 1",
    "updated_at": "2026-11-30 12:00:00"
  }
}
```

**Ответ при wildcard или нескольких записях (`200`):**
```json
{
  "ok": true,
  "count": 5,
  "data": [...]
}
```
**404**, если совпадений нет.

---

## Пример интеграции на Python

```python
import json
import urllib.parse
import urllib.request

API = 'http://192.0.2.22:5000'
KEY = 'ВАШ_КЛЮЧ'


def api_get(path):
    req = urllib.request.Request(f'{API}/api/v1{path}', headers={'X-API-Key': KEY})
    with urllib.request.urlopen(req, timeout=30) as r:
        observed_at = r.headers.get('X-Observed-At')
        body = json.loads(r.read())
        return body['data'], observed_at


# 1. Найти OLT по IP управления (например, из NetBox)
olt_info, _ = api_get(f'/olt/lookup?{urllib.parse.urlencode({"ip": "192.0.2.10"})}')
olt = olt_info['olt']

# 2. Получить физические GPON-порты OLT и состояния ONU на нужном порту
ports_data, ts_ports = api_get(f'/olt/{urllib.parse.quote(olt)}/ports')
first_port = ports_data['ports'][0]['name']
state_data, ts_state = api_get(
    f'/port/{urllib.parse.quote(olt)}/state?{urllib.parse.urlencode({"port": first_port})}'
)
print(first_port, ts_state, state_data['count'])

# 3. Полная диагностика конкретной ONU
if state_data['states']:
    onu = state_data['states'][0]['onu_addr']
    details, ts_onu = api_get(f'/onu/info?{urllib.parse.urlencode({"olt": olt, "onu": onu})}')
    print(onu, ts_onu, details['last_offline_at'], details['signals'])
```

---

## Мониторинг оптического затухания (сессионные маршруты `/api/signals/*`)

Все `GET`-маршруты доступны после входа и не обращаются к оборудованию. Данные читаются из БД, кроме оперативного статуса воркера.

- `GET /api/signals/status` — `running`, `enabled`, `poll_in_progress`, `current_olts`, `done`, `total`, `progress`. В `progress` ключом служит имя OLT, значением — `state` (`queued|running|done|error`), `stage`, `processed`, `total` (для табличного чтения `null`) и `elapsed_sec` текущего или последнего цикла. В режиме service используется RPC `signals.status`. При недоступности службы возвращается HTTP 503.
- `GET /api/signals/events?event_id=&olt=&port=&direction=onu|olt&status=active|insufficient|recovered&from_ts=&to_ts=&sort=start|end|duration|peak&order=asc|desc&page=1&per_page=50` — события, пересекающие интервал включительно (Unix-секунды). По умолчанию новые сверху, до 200 записей на страницу. Ответ содержит `total`, `page`, `per_page`, `items`. Каждая запись содержит `id`, `olt`, `port`, `direction`, `status`, `started_at`, `updated_at`, `recovered_at` (до закрытия `null`), `duration_sec`, `start_online/bad/pct` и `last_online/bad/pct` (отдельные поля с соответствующим префиксом), `last_measured`, `peak_pct`, `threshold_db`, `threshold_pct`, `imported`. Для перенесённых событий `imported=1`, начальные значения взяты из последнего доступного снимка, пороги неизвестны. Socket.IO передаёт `event_id` и `measured_count` в `signal_port_event` при открытии и закрытии.

- `GET /api/signals/summary` — текущие настройки `signal_monitor`, сводные счётчики (`problem_ports`, `onu_problem_ports`, `olt_problem_ports`, `total_ports`, `total_onus`, `online_onus`, `bad_onu_onus`, `bad_olt_onus`), `last_poll_at`, `next_poll_at` и список `olts` из `signal_olt_state`.
- `GET /api/signals/ports?olt=&only_problem=1&dir=all|onu|olt&q=` — список портов из `signal_port_state` с флагами `onu_problem`, `olt_problem`, `onu_insufficient`, `olt_insufficient` и количеством актуальных замеров `onu_measured`, `olt_measured`. При нехватке данных открытые проблемы сохраняют флаг и время начала.
- `GET /api/signals/onus?olt=&port=&q=&online_only=1&problem_ports_only=0&bad_dir=all|any|onu|olt&dn_min=&dn_max=&up_min=&up_max=&sort=dn_desc|dn_asc|up_desc|up_asc|olt_asc|olt_desc|onu_asc|onu_desc|sn_asc|sn_desc|rx_asc|rx_desc|updated_desc|updated_asc&page=1&per_page=50` — постраничный список ONU с фильтрами по затуханию ONU/OLT, логину/адресу из адресной книги и числом замен серийного номера (`sn_changes_count`).
- `GET /api/signals/history?olt=&onu_iface=&sn=&days=30&period=measured` — история замеров (`points`), перечень замен модема (`sn_changes` со значениями до/после), таймлайн SN (`sn_timeline`) и пороги. Поиск по `olt` и `onu_iface` возвращает историю интерфейса с маркерами смен SN, поиск по `sn` — историю модема. При `period=measured` учитываются только дни с замерами по UTC. При `period=calendar` (по умолчанию) сервер отсчитывает `days` суток от момента запроса. При `days=0` доступна вся сохранённая история.
- `POST /api/signals/poll` (`admin`, CSRF) — запуск внеочередного фонового опроса всех ZTE OLT либо одного OLT (`{"olt": "..."}`). В режиме `OLT_CONNECTION_OWNER=service` вызывается RPC `signals.poll_now`.
- `POST /api/signals/prune` (`admin`, CSRF) — ручной запуск очистки истории. Лимит `retention_days` (опционально `{"retention_days": 30}`) применяется к дням с сохранёнными замерами по каждому SN, для записей без SN — по интерфейсу. Поле ответа `cutoff_ts` ограничивает только поиск пустых партиций MariaDB. Закрытые события очищаются по сохранённому `signal_monitor.event_retention_days` (1–3650 календарных дней, по умолчанию 90).

Дополнительный контроль Online при восстановлении включается через `signal_monitor.recover_online_guard` (по умолчанию `false`). Минимальную долю от числа Online при открытии задаёт `recover_online_pct` (1–100, по умолчанию 70).

В `summary` поле `last_poll_at` содержит время последней попытки, включая неудачную. Для каждой OLT доступны `last_ok_at` и `next_poll_at`. Общий `next_poll_at` показывает ближайший срок, при отключённом автоопросе равен нулю. После цикла Socket.IO отправляет `signal_monitor_update` с `cycle_done: true`, без обязательных счётчиков.

В `onus` полный номер порта выбирается точно. Режимы `onu_asc` и `onu_desc` сравнивают номера полки, слота, порта и ONU как числа до применения пагинации. В режимах `olt_asc` и `olt_desc` этот порядок действует внутри каждой OLT. В элементах `items` и объекте `history.current` поля `dn_at`, `up_at`, `onu_rx_at`, `olt_rx_at` содержат Unix-время соответствующего измерения в секундах. Ноль означает неизвестное время. При поиске по SN в `current` приоритет имеет Online ONU. Флаг `duplicate_online` сообщает о нескольких активных интерфейсах с одним SN.

## История расположения ONU

Сессионные маршруты `GET /api/migrations/locate?sn=...` и `GET /api/migrations/reverse?olt=...&port=...` учитывают успешные удаления и замены с известным SN из аудита. В истории и `last_event` обратного поиска возможны `registration`, `migration`, `deleted` и `replaced`.

---

## Коды ошибок HTTP

| Код | Причина |
|-----|---------|
| `400` | Отсутствуют или некорректны параметры / тело запроса / нет SNMP `community` у OLT |
| `401` | Нет авторизации или неверный / отключённый `X-API-Key` |
| `403` | Недостаточно прав (например, маршрут недоступен роли `installer` или не пройдена CSRF-проверка) |
| `404` | OLT, ONU, ключ или запись не найдены |
| `405` | Попытка вызвать изменяющий `/action` через `GET` с cookie-сессией (используйте `POST` или `X-API-Key`) |
| `409` | Конфликт (ONU уже зарегистрирована, нет свободных ID или несколько OLT с одним IP в `/olt/lookup`) |
| `422` | Не удалось автоматически определить обязательное значение (например, VLAN) — передайте его явно |
| `429` | Слишком частые запросы (60/мин анонимно, 240/мин для сессии, 300/мин для `X-API-Key`) или пауза против повторной регистрации `register-auto` (смотрите `Retry-After`) |
| `500` | Внутренняя ошибка сервера (подробности в `journalctl -u olt-man`) |
| `502` | Ошибка команды CLI OLT, пустой/нераспознанный вывод или отсутствие ответа от BRAS |
| `503` | OLT, BRAS (в части маршрутов) или выделенный сервис соединений (`olt-connection.service`) недоступны |
| `504` | Таймаут SNMP-опроса OLT (`/olt/<olt>/ports`) |
