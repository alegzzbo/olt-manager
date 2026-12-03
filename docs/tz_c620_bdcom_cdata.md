# Техническое задание: поддержка BDCOM EPON и C-DATA EPON в `olt-m`

Документ описывает интеграцию **BDCOM EPON (`P3310B` / `P3310C` / `P3310D` / `P3608-2TE`)** и **C-DATA EPON (`FD1204S-B1` / `FD1204S-R2-DAP` / `FD1208S-B1` / `FD1208S-R2-DAP`)** в `/home/alegzz/olt-m`.
*(Задачи по ZTE ZXA10 C620 вынесены в отдельный файл [tz_c620.md](file:///home/alegzz/olt-m/docs/tz_c620.md)).*

---

## 1. Парк BDCOM и C-DATA: автоопределение платформы и ревизии

### 1.1. Целевые профили

| Вендор (`vendor`) | Модели | Модель в Oxidized | `sysObjectID` (`1.3.6.1.2.1.1.2.0`) | `sysDescr` (`1.3.6.1.2.1.1.1.0`) | Профиль (`driver_profile`) |
|---|---|---|---|---|---|
| `bdcom` | P3310B | `BDCOMOLT` | `.1.3.6.1.4.1.3320.1.228.0` | `BDCOM(tm) P3310B ... Version 10.1.0B Build 36687` | `bdcom_10b` (SNMP FDB `3320.152.1.1.3`, нет `101.11.4.1.5`) |
| `bdcom` | P3310C / P3310D / P3608-2TE | `BDCOMOLT` | `.3320.1.294.0` / `.441.0` / `.2009.0` | `BDCOM(tm) ... Version 10.1.0F` | `bdcom_10f` (`101.11.4.1.5` работает, нет `152.1.1.3`) |
| `cdata` | FD1204S-B1/R2-DAP, FD1208S-B1/R2-DAP | `CDATA` | `.1.3.6.1.4.1.17409` | `EasyPath Ethernet-PON` | `cdata_epon` (`V1.6.0_*`, 4/8 PON-портов) |

### 1.2. Каскад определения вендора и ревизии
1. **Oxidized импорт и модели:**
   - В `_vendor_from_oxd_model()` ([routes/oxidized.py](file:///home/alegzz/olt-m/routes/oxidized.py#L865-L866)) исправить: `'CDATA'` → `'cdata'` (сейчас ошибочно возвращает `'zte'`).
   - Добавить `'cdata'` в список вендоров UI ([static/js/main.js](file:///home/alegzz/olt-m/static/js/main.js#L419)).
   - Включить `BDCOMOLT, CDATA` в список отслеживаемых моделей Oxidized (`OXIDIZED_MODEL` в [config.py](file:///home/alegzz/olt-m/config.py#L38), дефолты в [routes/oxidized.py](file:///home/alegzz/olt-m/routes/oxidized.py#L169) и [static/js/main.js](file:///home/alegzz/olt-m/static/js/main.js#L351)).
2. **SNMP-фингерпринтинг (`sysObjectID` + `sysDescr`, кэш с TTL):**
   - `.3320.` + `10.1.0B` (или `.3320.1.228.0`) → `bdcom_10b`;
   - `.3320.` + `10.1.0F` (или `.294.0`, `.441.0`, `.2009.0`) → `bdcom_10f`;
   - `.1.3.6.1.4.1.17409` или `EasyPath` → `cdata_epon`.
3. **Runtime feature-detection (fallback):** для `bdcom` проверять поддержку `.3320.152.1.1.3` (FDB) и `.3320.101.11.4.1.5` (dereg reason) с кэшем capabilities по хосту.

---

## 2. Адресация EPON и единая нормализация MAC/SN

### 2.1. Адреса интерфейсов (`validators.py`, `parsers.py`, `routes/*`)
- **BDCOM EPON:** порт `EPON0/<p>`, ONU `EPON0/<p>:<llid>` (допускать регистронезависимый ввод `ePON 0/1:6`).
- **C-DATA EPON:** порт `epon-0/0/<p>` (внутри CLI: `interface epon 0/0` → порт `<p>`), ONU `epon-0/0/<p>:<ont_id>`.
- Перевести `safe_olt_port()`, `safe_onu_iface()` в [validators.py](file:///home/alegzz/olt-m/validators.py#L22-L254) и маршруты ([routes/diag.py](file:///home/alegzz/olt-m/routes/diag.py#L31-L32), [routes/api_v1.py](file:///home/alegzz/olt-m/routes/api_v1.py), [routes/reg.py](file:///home/alegzz/olt-m/routes/reg.py), [routes/copy_onu.py](file:///home/alegzz/olt-m/routes/copy_onu.py)), где сейчас зашит regex `gpon-onu_\d+/\d+/\d+:\d+`, на vendor-aware `parse_onu_address(onu_addr, vendor=None)` — не ломая существующую логику ZTE.

### 2.2. Приём и форматирование MAC (`validators.py`, `parsers.py`)
- **Вход от пользователя / API:** принимать любые 4 формата в любом регистре: `aabbccddeeff`, `aa:bb:cc:dd:ee:ff`, `aa-bb-cc-dd-ee-ff`, `aaaa.bbbb.cccc`.
- **Валидация (`safe_sn` / `normalize_ident`):**
  - Для ZTE (GPON SN): не менять формат (`^[A-Za-z0-9]{4,32}$`, `.upper()`).
  - Для `bdcom` / `cdata` / глобального поиска: разрешить `:`, `-`, `.`, очищать в `raw_hex` (`^[0-9A-F]{4,12}$` для поиска — включая частичный ввод 4–11 hex; строго **12 hex** для регистрации/привязки и точных CLI-команд).
- **Форматирование перед отправкой / сравнением:**

| Назначение | Формат | Пример |
|---|---|---|
| **BDCOM CLI** (`show epon onu-information mac-address`, `bind-onu`, `no epon bind-onu`, `confirm-onu`) | `aaaa.bbbb.cccc` (lowercase, точка 4-4-4) | `80f7.a607.0b95` |
| **C-DATA CLI** (`show ont info by-mac`, `ont add ... mac-auth`) | `AA:BB:CC:DD:EE:FF` (UPPERCASE, двоеточие) | `80:F7:A6:19:5F:2E` |
| **БД `oxidized_cache`, глобальный поиск, SNMP-сравнения** | `AABBCCDDEEFF` (12-hex UPPERCASE слитно) | `80F7A6195F2E` |
| **UI / BRAS клиентские MAC** | `format_mac()` → `aaaa.bbbb.cccc` | `80f7.a619.5f2e` |

> Для частичного MAC (4–11 hex) **не вызывать** CLI-команды точного поиска (`show ont info by-mac` / `show epon onu-information mac-address`): искать через SNMP-таблицу ONU, `oxidized_cache` или полный список ONU по Telnet с фильтрацией в Python.

---

## 3. SNMP-слой для BDCOM и C-DATA (`snmp.py`, `incidents.py`)

### 3.1. BDCOM EPON (`bdcom_10b`, `bdcom_10f`)
- Маппинг `ifDescr` (`1.3.6.1.2.1.2.2.1.2`) вида `EPON0/1:6` ↔ `ifIndex` (кэшировать с TTL).
- MAC ONU: `1.3.6.1.4.1.3320.101.10.1.1.3.<ifIndex>` (6 байт `Hex-STRING`).
- Модель/описание: `.3320.101.10.1.1.2.<ifIndex>`.
- Статус ONU: `.3320.101.10.1.1.26.<ifIndex>` (`3` = up) и `.29.<ifIndex>`.
- Оптика (`0.1 dBm`): ONU RX `.3320.101.10.5.1.5.<ifIndex>`, ONU TX `.3320.101.10.5.1.6.<ifIndex>`.
- Различия ревизий:
  - Клиентские MAC: `10.1.0B` → `.3320.152.1.1.3.<vlan>.<ifIndex>.<mac6>`; `10.1.0F` → CLI fallback.
  - Причина дерегистрации: `10.1.0F` → `.3320.101.11.4.1.5.<portIfIndex>.<llid>` (зафиксировать словарь кодов `llidDeregReason`); `10.1.0B` → без кода причины / CLI.

### 3.2. C-DATA EPON (`cdata_epon`)
- Маппинг `onuIfIndex` ↔ `(f/s, port, ont_id)` через `ifDescr`/`ifName` и проверенную схему индексов (напр. `16779009 = 0x01000701` на `FD1204S`, `16780545 = 0x01000D01` на `FD1208S`).
- MAC ONU: `1.3.6.1.4.1.17409.2.3.4.1.1.7.<onuIfIndex>`.
- Статус (`1` = online): `.17409.2.3.4.1.1.8.<onuIfIndex>`; версия/тип: `.1.1.12`; дистанция (м): `.1.1.15`.
- Оптика (`0.01 dBm`): ONU RX `.17409.2.3.4.2.1.4.<onuIfIndex>.0.0`, ONU TX `.17409.2.3.4.2.1.5.<onuIfIndex>.0.0`.
- Клиентские MAC: `.34592.1.3.100.12.2.1.1.3.<...>.<vlan>` = `Gauge32: <onuIfIndex>` + CLI fallback.

### 3.3. Инциденты (`incidents.py`)
- Расширить `port_offline_summary()` ([incidents.py](file:///home/alegzz/olt-m/incidents.py#L455)) и `_snmp_summary()` на `bdcom_10f` (`.3320.101.11.4.1.5` + `.101.10.1.1.26`) и `cdata_epon` (`.17409.2.3.4.1.1.8`).

---

## 4. Telnet-слой и команды CLI (`connection_manager.py`, `olt_driver.py`)

### 4.1. Доработки `connection_manager.py` и `olt_driver.py`
1. Передавать `vendor` явно из `olt_driver` в `cm.olt_run()` / `cm.olt_run_write()`, не угадывая платформу по `shell_prompt == '>'`.
2. Поддержка входа `User name:` / `Username:`, авто-`enable` при попадании в `>` до `#`.
3. Обработка пагинации `--More--` / `---- More ----` в `_read_until()` отправкой `' '`.
4. Безопасная работа с подрежимами (`interface epon {fs}`, `config`) — гарантированный возврат в `#` в `finally` при любых ошибках/таймаутах.
5. Ожидание подтверждений `[yes/no]` для `epon confirm-onu` (BDCOM).

### 4.2. Реальные команды в `VENDOR_CMDS`

#### BDCOM EPON (`bdcom`) — заменить текущие GPON-заглушки
- Список / статус ONU: `show epon onu-information` (`interface EPON0/<p>`), `show epon active-onu`, `show epon inactive-onu`, `show interface brief`.
- Поиск по MAC (`aaaa.bbbb.cccc`): `show epon onu-information mac-address {mac_dot_lower}`.
- Оптика: `show epon interface ePON {port}:{llid} onu ctc optical-transceiver-diagnosis` (ONU RX/TX), `show epon optical-transceiver-diagnosis interface EPON {port}` / `ePON {port}:{llid}` (OLT RX).
- MAC-таблица: `show epon interface ePON {port}:{llid} onu mac address-table`, `show mac address-table interface ePON {port}:{llid}` / `EPON{port}` / `brief`.
- ETH и версии: `show epon interface ePON {port}:{llid} onu port {eth_n} state` / `statistics`, `show epon onu-software-version` (`interface EPON {port}`).
- Конфиги: `show running-config interface EPON{port}:{llid}` / `EPON{port}`, `show running-config`, `show configuration`.
- Действия (`olt_run_write`):
  - Ребут ONU: `epon reboot onu interface ePON {port}:{llid}`
  - Описание: `config` → `interface EPON{port}:{llid}` → `description {desc}` → `exit`
  - Ресет порта: `config` → `interface EPON{port}` → `shutdown` / `no shutdown` → `exit`
  - Удаление ONU: `config` → `interface EPON{port}` → `no epon bind-onu mac {mac_dot_lower}` → `exit` → `write`
  - Привязка/подтверждение ONU: поиск свободного LLID (`show interface brief` / `show running-config interface EPON{port}`, отклонённый порт в `show log`) → `config` → `interface EPON{port}` → `epon bind-onu mac {mac_dot_lower} {llid}` → `exit` → `exit` → `epon confirm-onu mac-address {mac_dot_lower}` (`yes`) → `write` / `write all`.
  - Фикс VLAN при глюке профиля: `config` → `interface EPON{port}:{llid}` → `no epon onu port 1 ctc vlan mode tag {old_vlan} priority 0` → `epon onu port 1 ctc vlan mode tag {new_vlan} priority 0` (или `translation {new_vlan}`) → на аплинке `GigaEthernet{uplink}` и PON `EPON {port}` выполнить `switchport trunk vlan-allowed add {new_vlan}` → `write all`.

#### C-DATA EPON (`cdata`) — добавить с нуля
- Верхний уровень (`#` / `(config)#`):
  - `show ont info {fs} {p} {ont_id}` / `all`
  - `show ont info by-mac {mac_colon_upper}` (`AA:BB:CC:DD:EE:FF`)
  - `show mac-address port epon {fs}/{p} with-ont-location` (фильтр по `ONT-Id`)
- Внутри `config` → **`interface epon {fs}`** (с обязательным `exit` → `exit`):
  - Оптика: `show ont optical-info {p} {ont_id}` / `all`
  - История Up/Down: `show ont up-down-log {p} {ont_id}`
  - ETH-порты: `show ont port state {p} {ont_id} eth all`
  - Дистанция и трафик: `show ont distance {p} {ont_id}`, `show statistics ont {p} {ont_id}`
  - Ребут / ресет (`olt_run_write`): `ont reboot {p} {ont_id}`, `shutdown {p}` / `no shutdown {p}`
  - Регистрация и настройка VLAN (`olt_run_write`):
    - `ont add {p} {ont_id} mac-auth {mac_colon_upper}`
    - `ont port vlan {p} {ont_id} eth {eth_n} translation {vlan} user-vlan {vlan}`
    - `ont port native-vlan {p} {ont_id} eth {eth_n} vlan {vlan} priority 0`

---

## 5. Парсеры (`parsers.py`) и Oxidized (`routes/oxidized.py`)

1. **Парсеры в `parsers.py` (унифицированный формат для UI и `api_v1`):**
   - C-DATA: `parse_cdata_optical_info()` (вкл. пустые строки у offline ONU), `parse_cdata_ont_info()`, `parse_cdata_up_down_log()` (совместимость с `onu_status_from_history()`), `parse_cdata_mac_table()`, `parse_cdata_port_state()`.
   - BDCOM: `parse_bdcom_onu_info()`, `parse_bdcom_int_brief()`, `parse_bdcom_optical()`, `parse_bdcom_eth_state()`, `parse_bdcom_mac_table()`.
2. **Oxidized `_parse_config()` (`routes/oxidized.py`):**
   - BDCOM (`interface EPON0/<port>` → `epon bind-onu mac <mac> <llid>`) → `sn` в 12-hex UPPERCASE, `onu_iface = 'EPON0/<port>:<llid>'`.
   - C-DATA (`interface epon <f/s>` → `ont add <p> <ont> mac-auth <mac>`) → `sn` в 12-hex UPPERCASE, `onu_iface = 'epon-<f/s>/<p>:<ont>'`.
3. **Поиск и дубликаты (`routes/oxidized.py`, `routes/diag.py`):**
   - `/api/oxidized/search`: очищать `q` от `.:-` перед `LIKE`.
   - `/api/diag/search_by_sn`: маршрутизация по `vendor` (SNMP → CLI fallback для BDCOM и C-DATA; учёт частичного MAC).
   - `duplicates_check()` и `duplicates_delete()` адаптировать под `bdcom` и `cdata` (удаление через `no epon bind-onu mac ...` / `ont delete ...`, а не `no onu <id>`).
