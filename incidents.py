"""
Incident management (Этап 1): приём алертов Alertmanager, дедупликация, уведомления.

Настройки (settings['incidents'], все опционально):
  label_olt          имя label с OLT            (default 'olt')
  label_port         имя label с PON-портом     (default 'pon_port')
  skip_alertname_re  алерты, которые игнорируем (default 'start|recover')
  mass_ratio         доля ONU с одной причиной  (default 0.6)
  mass_min           минимум ONU с причиной     (default 5)
  window_min         окно давности отключения   (default 15)
  stop_before_min, stop_after_min  отбор Stop относительно начала аварии (default 2 и 5)
  telegram_token, telegram_chat_id, notify_url  — каналы уведомления ТП
  vlogs_url, vlogs_user, vlogs_password, vl_*   — VictoriaLogs (Этап 2/3), см. DEFAULTS
  topology           — {"olts": {OLT: {"uplink": SW, "site": "..."}},
                        "switches": {SW: {"ip": "...", "parent": SW2, "syslog": ["host",..]}}}
"""
from __future__ import annotations

import datetime
import json
import logging
import re
import subprocess
import threading
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor

from db import db_conn, db_type, execute, fetchall, fetchone, load_settings

log = logging.getLogger(__name__)

ACTIVE = ('active', 'partial')
DEDUP = ACTIVE + ('merged',)        # merged = дочерняя авария внутри мастера (Этап 4)
RECOVERY_LOCAL = 'Восстановлено OLT Manager'
RECOVERY_ONU = 'Восстановлено OLT Manager по RADIUS и состоянию ONU (SNMP)'
RECOVERY_ONU_SNMP = 'Восстановлено OLT Manager по состоянию ONU (SNMP)'
RECOVERY_ALERT = 'Восстановлено по алерту VictoriaLogs'
_ONU_RECOVERY_DELAY_SEC = 300
STOP_WINDOW_KEYS = ('stop_before_min', 'stop_after_min')
MAX_STOP_MINUTES = 1440
_ARCHIVED = ('recovered', 'closed')
_lock = threading.RLock()           # дополняется cluster_state.dist_lock при нескольких воркерах


@contextmanager
def _cross_worker_lock(name: str, *, ttl_sec: int = 20, wait_sec: float = 15.0):
    """Serialize multi-worker webhook/expiration transitions via Redis lock + local RLock."""
    from cluster_state import dist_lock
    with dist_lock(name, ttl_sec=ttl_sec, wait_sec=wait_sec), _lock:
        yield


def _is_retryable_db_lock(exc: Exception) -> bool:
    """Return True for transient MariaDB deadlock/lock-wait or SQLite lock errors."""
    args = getattr(exc, 'args', ()) or ()
    code = args[0] if args and isinstance(args[0], int) else None
    if code in (1205, 1213):
        return True
    msg = str(exc).lower()
    return ('deadlock found' in msg
            or 'try restarting transaction' in msg
            or 'lock wait timeout' in msg
            or 'database is locked' in msg)


def _run_tx(fn, attempts: int = 4):
    """Run an atomic incident DB transaction under _lock, retrying transient deadlocks."""
    import random
    for attempt in range(attempts):
        try:
            with _lock, db_conn() as cn:
                return fn(cn)
        except Exception as exc:
            if attempt + 1 >= attempts or not _is_retryable_db_lock(exc):
                raise
            time.sleep(0.02 * (attempt + 1) + random.uniform(0.0, 0.03))
_pool = ThreadPoolExecutor(6, thread_name_prefix='inc')
_RE_PORT = re.compile(r'(\d+/\d+/\d+)')
_RECOVERY_ALERTS = {
    'RadiusRecovered': 'RadiusMassDisconnects',
    'RadiusRecoveredOlt': 'RadiusMassDisconnectsOlt',
    'GponMassLosiRecovered': 'GponMassLosi',
    'GponMassLosiOltRecovered': 'GponMassLosiOlt',
}

_DDL_SQLITE = '''
CREATE TABLE IF NOT EXISTS incidents (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    dedup_key      TEXT NOT NULL,
    scope          TEXT NOT NULL DEFAULT 'port',
    olt            TEXT NOT NULL,
    port           TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'active',
    severity       TEXT NOT NULL DEFAULT '',
    cause_tag      TEXT NOT NULL DEFAULT '',
    cause_note     TEXT NOT NULL DEFAULT '',
    cause_json     TEXT NOT NULL DEFAULT '',
    affected_ports TEXT NOT NULL DEFAULT '[]',
    peak_stops     INTEGER NOT NULL DEFAULT 0,
    last_stops     INTEGER NOT NULL DEFAULT 0,
    alerts_count   INTEGER NOT NULL DEFAULT 1,
    started_at     TEXT NOT NULL,
    last_signal_at TEXT NOT NULL,
    timeout_sec    INTEGER NOT NULL DEFAULT 0,
    analyzed_at    TEXT NOT NULL DEFAULT '',
    closed_at      TEXT NOT NULL DEFAULT '',
    closed_by      TEXT NOT NULL DEFAULT '',
    close_reason   TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_inc_key    ON incidents(dedup_key, status);
CREATE INDEX IF NOT EXISTS idx_inc_status ON incidents(status, started_at);
CREATE TABLE IF NOT EXISTS incident_alerts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL,
    fingerprint TEXT NOT NULL DEFAULT '',
    am_status   TEXT NOT NULL DEFAULT '',
    alertname   TEXT NOT NULL DEFAULT '',
    starts_at   TEXT NOT NULL DEFAULT '',
    stops       INTEGER NOT NULL DEFAULT 0,
    labels      TEXT NOT NULL DEFAULT '{}',
    annotations TEXT NOT NULL DEFAULT '{}',
    received_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_inca_inc ON incident_alerts(incident_id);
CREATE TABLE IF NOT EXISTS incident_sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL,
    skey        TEXT NOT NULL,
    login       TEXT NOT NULL DEFAULT '',
    mac         TEXT NOT NULL DEFAULT '',
    onu         TEXT NOT NULL DEFAULT '',
    port        TEXT NOT NULL DEFAULT '',
    cause       TEXT NOT NULL DEFAULT '',
    stopped_at  TEXT NOT NULL DEFAULT '',
    started_at  TEXT NOT NULL DEFAULT '',
    recovered   INTEGER NOT NULL DEFAULT 0,
    UNIQUE (incident_id, skey)
);
CREATE INDEX IF NOT EXISTS idx_incs_login ON incident_sessions(login COLLATE NOCASE, incident_id);
CREATE TABLE IF NOT EXISTS incident_logs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL,
    ts          TEXT NOT NULL DEFAULT '',
    host        TEXT NOT NULL DEFAULT '',
    msg         TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_incl_inc ON incident_logs(incident_id);
'''

_DDL_MARIADB = [
'''CREATE TABLE IF NOT EXISTS incidents (
    id             INT AUTO_INCREMENT PRIMARY KEY,
    dedup_key      VARCHAR(255) NOT NULL,
    scope          VARCHAR(8)   NOT NULL DEFAULT 'port',
    olt            VARCHAR(128) NOT NULL,
    port           VARCHAR(64)  NOT NULL DEFAULT '',
    status         VARCHAR(16)  NOT NULL DEFAULT 'active',
    severity       VARCHAR(32)  NOT NULL DEFAULT '',
    cause_tag      VARCHAR(32)  NOT NULL DEFAULT '',
    cause_note     VARCHAR(512) NOT NULL DEFAULT '',
    cause_json     TEXT,
    affected_ports TEXT,
    peak_stops     INT NOT NULL DEFAULT 0,
    last_stops     INT NOT NULL DEFAULT 0,
    alerts_count   INT NOT NULL DEFAULT 1,
    started_at     VARCHAR(19) NOT NULL,
    last_signal_at VARCHAR(19) NOT NULL,
    timeout_sec    INT NOT NULL DEFAULT 0,
    analyzed_at    VARCHAR(19) NOT NULL DEFAULT '',
    closed_at      VARCHAR(19) NOT NULL DEFAULT '',
    closed_by      VARCHAR(64) NOT NULL DEFAULT '',
    close_reason   VARCHAR(512) NOT NULL DEFAULT '',
    KEY idx_inc_key (dedup_key, status),
    KEY idx_inc_status (status, started_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4''',
'''CREATE TABLE IF NOT EXISTS incident_alerts (
    id          INT AUTO_INCREMENT PRIMARY KEY,
    incident_id INT NOT NULL,
    fingerprint VARCHAR(64)  NOT NULL DEFAULT '',
    am_status   VARCHAR(16)  NOT NULL DEFAULT '',
    alertname   VARCHAR(128) NOT NULL DEFAULT '',
    starts_at   VARCHAR(32)  NOT NULL DEFAULT '',
    stops       INT NOT NULL DEFAULT 0,
    labels      TEXT,
    annotations TEXT,
    received_at VARCHAR(19) NOT NULL,
    KEY idx_inca_inc (incident_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4''',
'''CREATE TABLE IF NOT EXISTS incident_sessions (
    id          INT AUTO_INCREMENT PRIMARY KEY,
    incident_id INT NOT NULL,
    skey        VARCHAR(190) NOT NULL,
    login       VARCHAR(128) NOT NULL DEFAULT '',
    mac         VARCHAR(32)  NOT NULL DEFAULT '',
    onu         VARCHAR(64)  NOT NULL DEFAULT '',
    port        VARCHAR(64)  NOT NULL DEFAULT '',
    cause       VARCHAR(64)  NOT NULL DEFAULT '',
    stopped_at  VARCHAR(19)  NOT NULL DEFAULT '',
    started_at  VARCHAR(19)  NOT NULL DEFAULT '',
    recovered   TINYINT NOT NULL DEFAULT 0,
    UNIQUE KEY uq_inc_skey (incident_id, skey)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4''',
'''CREATE INDEX IF NOT EXISTS idx_incs_login ON incident_sessions(login, incident_id)''',
'''CREATE TABLE IF NOT EXISTS incident_logs (
    id          INT AUTO_INCREMENT PRIMARY KEY,
    incident_id INT NOT NULL,
    ts          VARCHAR(19)  NOT NULL DEFAULT '',
    host        VARCHAR(128) NOT NULL DEFAULT '',
    msg         VARCHAR(512) NOT NULL DEFAULT '',
    KEY idx_incl_inc (incident_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4''',
]

# колонки, добавляемые миграцией (Этапы 2–4)
_NEW_COLS = {
    'parent_id':         ('INTEGER NOT NULL DEFAULT 0', 'INT NOT NULL DEFAULT 0'),
    'olt_reach':         ("TEXT NOT NULL DEFAULT ''", "VARCHAR(16) NOT NULL DEFAULT ''"),
    'term_json':         ("TEXT NOT NULL DEFAULT ''", 'TEXT'),
    'rca_json':          ("TEXT NOT NULL DEFAULT ''", 'TEXT'),
    'enrich_error':      ("TEXT NOT NULL DEFAULT ''", "VARCHAR(255) NOT NULL DEFAULT ''"),
    'sessions_total':    ('INTEGER NOT NULL DEFAULT 0', 'INT NOT NULL DEFAULT 0'),
    'sessions_recovered': ('INTEGER NOT NULL DEFAULT 0', 'INT NOT NULL DEFAULT 0'),
    'recovery_pct':      ('INTEGER NOT NULL DEFAULT -1', 'INT NOT NULL DEFAULT -1'),
    'timeout_sec':       ('INTEGER NOT NULL DEFAULT 0', 'INT NOT NULL DEFAULT 0'),
    'needs_attention':   ('INTEGER NOT NULL DEFAULT 0', 'TINYINT NOT NULL DEFAULT 0'),
}


def _add_cols(c) -> None:
    maria = db_type() == 'mariadb'
    rows = fetchall(c, 'SHOW COLUMNS FROM incidents' if maria else 'PRAGMA table_info(incidents)')
    have = {r['Field'] if maria else r['name'] for r in rows}
    for col, (lite, mdb) in _NEW_COLS.items():
        if col not in have:
            execute(c, f'ALTER TABLE incidents ADD COLUMN {col} {mdb if maria else lite}')



_ONU_COLS = {
    'incident_sessions': {
        'sn':        ("TEXT NOT NULL DEFAULT ''", "VARCHAR(32) NOT NULL DEFAULT ''"),
        'onu_down':  ('INTEGER NOT NULL DEFAULT 0', 'TINYINT NOT NULL DEFAULT 0'),
        'onu_up':    ('INTEGER NOT NULL DEFAULT 0', 'TINYINT NOT NULL DEFAULT 0'),
        'onu_up_at': ("TEXT NOT NULL DEFAULT ''", "VARCHAR(19) NOT NULL DEFAULT ''"),
    },
    'incidents': {
        'onu_recovered':     ('INTEGER NOT NULL DEFAULT 0', 'INT NOT NULL DEFAULT 0'),
        'sessions_restored': ('INTEGER NOT NULL DEFAULT 0', 'INT NOT NULL DEFAULT 0'),
    },
}


def _add_onu_cols(c) -> None:
    maria = db_type() == 'mariadb'
    for table, cols in _ONU_COLS.items():
        rows = fetchall(c, f'SHOW COLUMNS FROM {table}' if maria else f'PRAGMA table_info({table})')
        have = {r['Field'] if maria else r['name'] for r in rows}
        for col, (lite, mdb) in cols.items():
            if col not in have:
                execute(c, f'ALTER TABLE {table} ADD COLUMN {col} {mdb if maria else lite}')


def ensure_tables() -> None:
    with db_conn() as c:
        if db_type() == 'mariadb':
            for stmt in _DDL_MARIADB:
                execute(c, stmt)
        else:
            c.executescript(_DDL_SQLITE)
        _add_cols(c)
        _add_onu_cols(c)


def _now() -> str:
    return datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')


_LEGACY_VL_DEFAULTS = {
    'vl_radius_filter': '',
    'vl_f_status': 'Acct-Status-Type',
    'vl_stop_value': 'Stop',
    'vl_start_value': 'Start',
    'vl_f_login': 'User-Name',
    'vl_f_mac': 'Calling-Station-Id',
    'vl_f_cause': 'Acct-Terminate-Cause',
    'vl_f_circuit': 'Agent-Circuit-Id',
    'vl_syslog_filter': '',
    'vl_f_host': 'hostname',
}

DEFAULTS = {
    'label_olt': 'olt', 'label_port': 'pon_port',
    'label_switch': 'switch,device', 'label_iface': 'ifname,interface', 'skip_alertname_re': 'start|recover',
    # причина отключения (SNMP): массовый DyingGasp/LOS
    'mass_ratio': 0.6, 'mass_min': 5, 'window_min': 15,
    # общее
    'notify_health': 0,     # 1 — слать в Telegram/webhook падение/восстановление OLT и BRAS
    'notify_delay_sec': 15, 'enrich_throttle_sec': 120, 'recheck_sec': 120,
    'syslog_before_min': 10,
    'stop_before_min': 2, 'stop_after_min': 5,
    # VictoriaLogs (схема docs/victorialogs-guide.md; legacy Agent-Circuit-Id поддержан при пустом vl_f_node)
    'vlogs_url': '', 'vlogs_user': '', 'vlogs_password': '', 'vlogs_timeout': 20,
    'vl_radius_filter': 'log_source:radius_accounting circuit_node:*',
    'vl_f_status': 'status', 'vl_stop_value': 'Stop',
    'vl_start_value': 'Start', 'vl_f_login': 'radius_user', 'vl_f_mac': 'client_mac',
    'vl_f_node': 'circuit_node', 'vl_f_port': 'circuit_port', 'vl_f_llid': 'circuit_llid',
    'vl_f_cause': 'Acct-Terminate-Cause', 'vl_f_circuit': 'Agent-Circuit-Id',
    'vl_syslog_filter': 'log_source:network_equipment', 'vl_f_host': 'host',
    'vl_syslog_re': (r'link.?down|dying.?gasp|\blos\b|loss of signal|sfp|transceiver|'
                     r'power|reboot|restart|boot|fan|temperat|uplink|port.*down|lacp|stp'),
    # RCA
    'rca_window_min': 15, 'rca_port_min': 3, 'rca_olt_min': 2, 'topology': {},
}


def normalize_vl_settings(saved: dict | None) -> dict:
    """
    Автоперевод нетронутых старых дефолтов VictoriaLogs на актуальную схему
    (если в сохранённых настройках ещё нет vl_f_node).
    """
    src = dict(saved or {})
    if 'vl_f_node' not in src and src:
        untouched_legacy = all(
            src.get(k, v) == v
            for k, v in _LEGACY_VL_DEFAULTS.items()
            if k in src
        )
        if untouched_legacy:
            for k in _LEGACY_VL_DEFAULTS:
                src.pop(k, None)
        elif any(k in src for k in _LEGACY_VL_DEFAULTS):
            # Пользователь уже настраивал legacy-поля вручную — сохраняем regex-режим
            src['vl_f_node'] = ''
    return src


def valid_stop_minutes(value) -> bool:
    return type(value) is int and 0 <= value <= MAX_STOP_MINUTES


def cfg() -> dict:
    d = dict(DEFAULTS)
    saved = normalize_vl_settings(load_settings().get('incidents') or {})
    for k, v in saved.items():
        if k in STOP_WINDOW_KEYS and not valid_stop_minutes(v):
            continue
        if v is None:
            continue
        if v == '' and k not in ('vl_f_node', 'vl_f_port', 'vl_f_llid', 'vl_radius_filter', 'vl_syslog_filter', 'vl_f_cause'):
            continue
        d[k] = v
    for k in ('mass_ratio',):
        d[k] = float(d[k])
        if d[k] > 1:                       # в UI вводят проценты
            d[k] /= 100
    for k in ('mass_min', 'window_min', 'notify_delay_sec', 'enrich_throttle_sec',
              'recheck_sec', 'syslog_before_min',
              'rca_window_min', 'rca_port_min', 'rca_olt_min'):
        d[k] = int(d[k])
    if isinstance(d['topology'], str):
        try:
            d['topology'] = json.loads(d['topology'])
        except ValueError:
            d['topology'] = {}
    return d


_cfg = cfg   # обратная совместимость


def _ago(sec: int) -> str:
    return (datetime.datetime.now() - datetime.timedelta(seconds=sec)).strftime('%Y-%m-%d %H:%M:%S')


def _norm_port(p: str) -> str:
    m = _RE_PORT.search(p or '')
    return f'gpon-olt_{m.group(1)}' if m else ''


def _to_int(v) -> int:
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return 0


def _timeout_sec(labels: dict) -> int:
    try:
        value = int(str(labels.get('timeout', '')).strip())
    except (TypeError, ValueError):
        return 0
    return max(0, value)


def _description_count(labels: dict) -> int:
    """Extract the event count from the vmalert description label."""
    text = str(labels.get('description') or '')
    match = re.search(r':\s*(\d+)', text)
    if not match:
        match = re.search(r'(?<!\d)(\d+)(?!\d)', text)
    return int(match.group(1)) if match else 0


def _is_olt_alert(alertname: str) -> bool:
    return alertname.endswith('Olt') or alertname.endswith('OltRecovered')


def _instance_target(labels: dict, alertname: str, cfg_: dict) -> tuple[str, str, str]:
    """Return (resource, port, kind) using legacy labels or Alertmanager instance."""
    olt = _pick(labels, cfg_['label_olt'])
    kind = 'olt'
    if not olt:
        olt = _pick(labels, cfg_['label_switch'])
        kind = 'switch' if olt else 'olt'
    port = ''
    if kind == 'switch':
        port = _pick(labels, cfg_['label_iface'])
    else:
        port = _norm_port(labels.get(cfg_['label_port'], ''))
    if olt:
        return olt, port, kind

    instance = str(labels.get('instance') or '').strip()
    if not instance:
        return '', '', 'olt'
    if kind == 'switch' or labels.get('service') not in ('radius', 'gpon'):
        return instance, '', 'olt'
    if _is_olt_alert(alertname):
        return instance, '', 'olt'
    if labels.get('service') == 'gpon':
        match = re.fullmatch(r'(.+)-(\d+/\d+/\d+)', instance)
        if match:
            return match.group(1), _norm_port(match.group(2)), 'olt'
    if labels.get('service') == 'radius':
        match = re.fullmatch(r'(.+)-([^-]+)', instance)
        if match:
            return match.group(1), _norm_port(match.group(2)) or match.group(2), 'olt'
    return instance, '', 'olt'


def _find_alert_fingerprint(fingerprint: str) -> dict | None:
    if not fingerprint:
        return None
    with db_conn() as c:
        return fetchone(c, 'SELECT id, incident_id FROM incident_alerts '
                           'WHERE fingerprint=? ORDER BY id DESC LIMIT 1', (fingerprint,))


def _touch_duplicate_alert(alert_id: int, incident_id: int, labels: dict, annotations: dict,
                           status: str) -> None:
    now = _now()
    with db_conn() as c:
        execute(c, 'UPDATE incident_alerts SET am_status=?, labels=?, annotations=?, '
                    'received_at=? WHERE id=?',
                (status, json.dumps(labels, ensure_ascii=False),
                 json.dumps(annotations, ensure_ascii=False), now, alert_id))
        if status == 'firing':
            ttl = _timeout_sec(labels)
            if ttl:
                execute(c, 'UPDATE incidents SET last_signal_at=?, timeout_sec=? WHERE id=?',
                        (now, ttl, incident_id))
            else:
                execute(c, 'UPDATE incidents SET last_signal_at=? WHERE id=?',
                        (now, incident_id))


# ─── WEBHOOK ─────────────────────────────────────────────────────────────────

def process_webhook(payload: dict) -> dict:
    """Alertmanager webhook v4 → инциденты. Возвращает сводку."""
    c = cfg()
    skip_re = re.compile(c['skip_alertname_re'], re.I) if c['skip_alertname_re'] else None
    res = {'created': [], 'updated': [], 'skipped': 0, 'deduplicated': 0,
           'recovery_checks': []}
    touched: set = set()
    recov: set = set()

    with _cross_worker_lock('incident_webhook', ttl_sec=20, wait_sec=15.0):
        for al in payload.get('alerts') or []:
            _process_webhook_alert(al, payload, c, skip_re, res, touched, recov)
    res['recovery_checks'] = sorted(recov)
    if touched or recov:
        threading.Thread(target=_post, args=(list(res['created']), sorted(touched), sorted(recov)),
                         daemon=True, name='inc-post').start()
    return res


def _process_webhook_alert(al: dict, payload: dict, c: dict, skip_re, res: dict,
                           touched: set, recov: set) -> None:
    common = payload.get('commonLabels') or {}
    labels = {**common, **(al.get('labels') or {})}
    ann = al.get('annotations') or {}
    alertname = str(labels.get('alertname') or '')
    am_status = al.get('status') or payload.get('status') or 'firing'
    fingerprint = str(al.get('fingerprint') or '').strip()
    if fingerprint:
        duplicate = _find_alert_fingerprint(fingerprint)
        if duplicate:
            _touch_duplicate_alert(duplicate['id'], duplicate['incident_id'],
                                   labels, ann, am_status)
            res['deduplicated'] += 1
            return

    olt, port, kind = _instance_target(labels, alertname, c)
    if not olt:
        res['skipped'] += 1
        return

    severity = str(labels.get('severity') or '').strip().lower()
    if severity == 'normal':
        expected_alert = _RECOVERY_ALERTS.get(alertname)
        if not expected_alert:
            res['skipped'] += 1
            return
        ids = _find_ids(olt, port, kind=kind, alertnames=[expected_alert])
        if not ids:
            res['skipped'] += 1
            return
        for iid in ids:
            _record_alert(iid, al, labels, ann, am_status)
            # The matching recovery rule resolves the incident independently
            # of RADIUS. Only actual Start records may change session counters.
            if _mark_recovered(iid, by_alert=True):
                inc = _get(iid)
                if inc['parent_id']:
                    _rollup(inc['parent_id'])
            recov.add(iid)
        return

    if skip_re and skip_re.search(alertname):
        recov.update(_find_ids(olt, port, kind=kind))
        return
    stops = (_to_int(ann.get('stops') or ann.get('value') or labels.get('stops'))
             or _description_count(labels))
    inc_id, created = _upsert_incident(olt, port, labels, stops, am_status, al, ann, kind)
    if not inc_id:
        return
    if am_status != 'firing':
        recov.add(inc_id)
        return
    (res['created'] if created else res['updated']).append(inc_id)
    touched.add(inc_id)


def _pick(labels: dict, names: str) -> str:
    """Первый непустой label из списка имён через запятую."""
    for n in (names or '').split(','):
        v = str(labels.get(n.strip()) or '').strip()
        if v:
            return v
    return ''


def _find_ids(olt: str, port: str, kind: str = 'olt', alertnames: list[str] | None = None) -> list[int]:
    with db_conn() as c:
        scope = 'switch' if kind == 'switch' else ('port' if port else 'olt')
        rows = fetchall(c, "SELECT id, port FROM incidents WHERE olt=? AND scope=? "
                           "AND status IN (?,?,?)", (olt, scope, *DEDUP))
        rows = [r for r in rows if not port or r['port'] == port]
        if not alertnames or not any(alertnames):
            return [r['id'] for r in rows]
        wanted = {name for name in alertnames if name}
        result = []
        for row in rows:
            alerts = fetchall(c, 'SELECT alertname FROM incident_alerts '
                               'WHERE incident_id=? ORDER BY id DESC', (row['id'],))
            if any(a['alertname'] in wanted for a in alerts):
                result.append(row['id'])
        return result


def _record_alert(iid: int, al: dict, labels: dict, ann: dict, am_status: str) -> None:
    with db_conn() as c:
        _insert_alert(c, iid, al, labels, ann, am_status)


def _insert_alert(c, iid: int, al: dict, labels: dict, ann: dict, am_status: str) -> None:
    execute(c, 'INSERT INTO incident_alerts (incident_id,fingerprint,am_status,alertname,'
               'starts_at,stops,labels,annotations,received_at) VALUES (?,?,?,?,?,?,?,?,?)',
            (iid, str(al.get('fingerprint') or ''), am_status,
             labels.get('alertname', ''), al.get('startsAt', ''),
             _to_int(ann.get('stops') or ann.get('value') or labels.get('stops')),
             json.dumps(labels, ensure_ascii=False), json.dumps(ann, ensure_ascii=False), _now()))


def _pending_onus(c, iid: int, lock: str = '') -> dict[int, str]:
    rows = fetchall(c, 'SELECT id,onu FROM incident_sessions WHERE incident_id=? '
                       'AND recovered=0 ORDER BY id' + lock, (iid,))
    return {r['id']: r['onu'] for r in rows}


def _mark_recovered(iid: int, *, by_alert: bool = False,
                    checked_onus: dict[int, str] | None = None,
                    has_radius_start: bool = False) -> bool:
    """Revalidate the evidence under lock before moving the incident to the archive."""
    def _tx(c):
        ids = _descendants(c, iid)
        ph = ','.join('?' * len(ids))
        lock = ' FOR UPDATE' if db_type() == 'mariadb' else ''
        rows = fetchall(c, 'SELECT id,scope,status,sessions_total,sessions_recovered,sessions_restored,close_reason,last_signal_at '
                           'FROM incidents '
                           f'WHERE id IN ({ph}) ORDER BY id' + lock, tuple(ids))
        root = next((r for r in rows if r['id'] == iid), None)
        if not root or root['status'] not in DEDUP:
            return False
        reason = RECOVERY_ALERT if by_alert else RECOVERY_LOCAL
        children = [r for r in rows if r['id'] != iid]
        if root['scope'] == 'rca':
            if not children or any(r['status'] != 'recovered' for r in children):
                return False
            if any(r['close_reason'] == RECOVERY_ONU for r in children):
                reason = RECOVERY_ONU
            elif any(r['close_reason'] == RECOVERY_ONU_SNMP for r in children):
                reason = RECOVERY_ONU_SNMP
            elif any(r['close_reason'] == RECOVERY_ALERT for r in children):
                reason = RECOVERY_ALERT
        elif checked_onus is not None:
            if (root['scope'] not in ('olt', 'port')
                    or root['last_signal_at'] > _ago(_ONU_RECOVERY_DELAY_SEC)
                    or any(r['status'] != 'recovered' for r in children)
                    or _pending_onus(c, iid, lock) != checked_onus):
                return False
            # Choose reason based on whether we had any RADIUS Start sessions
            reason = RECOVERY_ONU if has_radius_start else RECOVERY_ONU_SNMP
        if reason == RECOVERY_LOCAL:
            if any(_done(r) < r['sessions_total'] for r in rows):
                return False
            if fetchone(c, f'SELECT id FROM incident_sessions WHERE incident_id IN ({ph}) '
                           'AND recovered=0 AND onu_up=0 LIMIT 1', tuple(ids)):
                return False
            # Часть абонентов без Start, только ONU: ждём окно догрузки Stop, причина — ONU.
            if fetchone(c, f'SELECT id FROM incident_sessions WHERE incident_id IN ({ph}) '
                           'AND recovered=0 LIMIT 1', tuple(ids)):
                if (root['scope'] in ('olt', 'port')
                        and root['last_signal_at'] > _ago(_ONU_RECOVERY_DELAY_SEC)):
                    return False
                reason = RECOVERY_ONU if root['sessions_recovered'] else RECOVERY_ONU_SNMP
        now = _now()
        execute(c, "UPDATE incidents SET status='recovered', closed_at=?, closed_by='auto', "
                   "close_reason=?, needs_attention=0 WHERE id=?", (now, reason, iid))
        # SNMP подтвердил только ONU: recovered/started_at остаются за RADIUS Start.
        if checked_onus:
            ph_sess = ','.join('?' * len(checked_onus))
            execute(c, f'UPDATE incident_sessions SET onu_up=1, onu_up_at=? '
                       f'WHERE onu_up=0 AND id IN ({ph_sess})', (now, *checked_onus))
            _save_totals(c, iid)
        _close_children(c, iid, 'recovered', 'auto', reason)
        return reason
    reason = _run_tx(_tx)
    if not reason:
        return False
    inc_now = _get(iid)
    if inc_now['parent_id']:
        _emit_update(iid)
        return True
    _emit_update(iid, status='recovered', close_reason=reason, **_inc_event_meta(inc_now))
    text = f"✅ Авария #{iid} ({_title(inc_now)}) — {reason}"
    pending = inc_now['sessions_total'] - inc_now['sessions_recovered']
    if pending > 0:
        text += f"\nБез подтверждения Start RADIUS: {pending} из {inc_now['sessions_total']}"
    threading.Thread(target=_send, args=(text,), daemon=True).start()
    return True


def _upsert_incident(olt, port, labels, stops, am_status, al, ann, kind='olt'):
    """kind='olt': уровни olt/port. kind='switch': оба уровня scope='switch' (port = интерфейс)."""
    now = _now()
    firing = am_status == 'firing'
    sc_dev, sc_port = ('switch', 'switch') if kind == 'switch' else ('olt', 'port')
    def _tx(c):
        q = 'SELECT * FROM incidents WHERE status IN (?,?,?) AND olt=? AND scope=? '
        if kind == 'switch':
            inc = fetchone(c, q + "AND port='' ORDER BY id DESC LIMIT 1",
                           (*DEDUP, olt, sc_dev))
        elif port:
            inc = fetchone(c, q + 'AND port=? ORDER BY id DESC LIMIT 1',
                           (*DEDUP, olt, sc_port, port))
        else:
            inc = fetchone(c, q + "AND port='' ORDER BY id DESC LIMIT 1",
                           (*DEDUP, olt, sc_dev))
        created = False
        if not inc:
            if not firing:           # resolved-алерт без аварии — игнор
                return 0, False, 0
            scope = sc_port if port else sc_dev
            key = (f'sw|{olt}|{port}' if kind == 'switch' else (f'{olt}|{port}' if port else olt))
            iid = execute(c, 'INSERT INTO incidents (dedup_key,scope,olt,port,severity,'
                             'affected_ports,peak_stops,last_stops,started_at,last_signal_at,timeout_sec) '
                             'VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                          (key, scope, olt, port, labels.get('severity', ''),
                           json.dumps([port] if port else []), stops, stops, now, now,
                           _timeout_sec(labels)))
            created = True
        else:
            iid = inc['id']
            ports = json.loads(inc['affected_ports'] or '[]')
            if port and port not in ports:
                ports.append(port)
            if firing:
                execute(c, 'UPDATE incidents SET last_signal_at=?, last_stops=?, '
                           'peak_stops=?, alerts_count=alerts_count+1, affected_ports=?, '
                           'timeout_sec=? WHERE id=?',
                        (now, stops, max(stops, inc['peak_stops']), json.dumps(sorted(ports)),
                         _timeout_sec(labels) or inc.get('timeout_sec', 0), iid))
        _insert_alert(c, iid, al, labels, ann, am_status)
        return iid, created, (inc.get('parent_id') or 0) if inc else 0
    iid, created, parent_id = _run_tx(_tx)
    if parent_id:
        _refresh_master(parent_id)
    return iid, created


def _post(created: list, touched: list, recov: list) -> None:
    """Фон после вебхука: обогащение → RCA/группировка → уведомления → сверка Start."""
    try:
        time.sleep(cfg()['notify_delay_sec'])           # дать шторму собраться
        list(_pool.map(_safe(lambda iid: enrich(iid, allow_recovered=True)), touched))
        from incident_rca import run_rca
        masters = run_rca()
        for mid in masters:
            _notify_new(mid)
        for iid in created:
            inc = _get(iid)
            if inc and inc['status'] in ACTIVE and not inc['parent_id']:
                _notify_new(iid)
        for iid in recov:
            _safe(check_recovery)(iid, allow_recovered=True)
    except Exception:
        log.exception('incident post-processing')


def _safe(fn):
    def w(*a, **k):
        try:
            return fn(*a, **k)
        except Exception as e:
            log.warning(f'{fn.__name__}{a}: {e}')
    return w


def _get(iid: int) -> dict | None:
    with db_conn() as c:
        return fetchone(c, 'SELECT * FROM incidents WHERE id=?', (iid,))


def _emit_update(iid: int, **kw) -> None:
    _emit('incident_update', {'id': iid, **kw})


# ─── ДОСТУПНОСТЬ УЗЛА ────────────────────────────────────────────────────────

def host_alive(host: str, ports=(23, 22, 80, 443), timeout: float = 2.0) -> bool:
    from olt_service.ownership import assert_flask_direct_olt_access_allowed
    assert_flask_direct_olt_access_allowed()
    """TCP (accept или refused = жив) → ping. Блокирует не дольше ~4с."""
    import asyncio

    async def one(p):
        try:
            _r, w = await asyncio.wait_for(asyncio.open_connection(host, p), timeout)
            w.close()
            return True
        except ConnectionRefusedError:
            return True
        except Exception:
            return False

    async def tcp():
        return any(await asyncio.gather(*[one(p) for p in ports]))

    try:
        if asyncio.run(tcp()):
            return True
    except Exception as e:
        log.debug(f'host_alive tcp {host}: {e}')
    try:
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.:-]{0,252}', str(host)):
            return False
        return subprocess.run(['ping', '-c', '1', '-W', '2', '--', host],
                              capture_output=True, timeout=5).returncode == 0
    except Exception:
        return False


# ─── ПРИЧИНА ОТКЛЮЧЕНИЯ ONU (SNMP), МАССОВЫЙ DyingGasp ───────────────────────

def summarize_causes(offline: dict, since: str = '', conf: dict | None = None) -> dict:
    """offline: {key: {'time','cause'}}. Фильтр по времени ≥ since, подсчёт причин."""
    conf = conf or cfg()
    causes: dict = {}
    for v in offline.values():
        t, cz = v.get('time', ''), v.get('cause', '') or 'Unknown'
        if not t or (since and t < since):
            continue
        causes[cz] = causes.get(cz, 0) + 1
    total = sum(causes.values())
    out = {'total': total, 'causes': causes, 'mass': '', 'ratio': 0.0}
    if total:
        top, n = max(causes.items(), key=lambda kv: kv[1])
        out['ratio'] = round(n / total, 2)
        if n >= conf['mass_min'] and n / total >= conf['mass_ratio']:
            out['mass'] = top
    return out


def port_offline_summary(olt_cfg: dict, olt_port: str, window_min: int | None = None,
                         timeout: float = 5.0, olt_name: str | None = None) -> dict | None:
    """Свод причин отключения ONU на PON-порту. None — SNMP недоступен."""
    try:
        from olt_service.ownership import flask_owns_olt_connections
        service_owned = not flask_owns_olt_connections()
    except Exception:
        service_owned = False
    if service_owned:
        if not olt_name:
            return None
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter().incidents_port_offline_summary(
                olt_name, olt_port, window_min=window_min, timeout=timeout)
            return result.get('summary')
        except Exception as e:
            log.warning(f'incident port summary RPC {olt_name}/{olt_port}: {e}')
            return None
    comm = olt_cfg.get('community')
    if not comm or olt_cfg.get('vendor', 'zte') not in ('zte', 'zte_c620'):
        return None
    from snmp import get_port_offline_info_snmp_sync
    data = get_port_offline_info_snmp_sync(olt_cfg['host'], comm, olt_port, timeout)
    if not data:
        return None
    w = window_min or cfg()['window_min']
    since = (datetime.datetime.now() - datetime.timedelta(minutes=w)).strftime('%Y-%m-%d %H:%M:%S')
    return summarize_causes(data, since)


def _snmp_summary(inc: dict, ocfg: dict, c: dict) -> dict | None:
    from snmp import get_port_offline_info_snmp_sync, get_olt_offline_info_snmp_sync
    ports = json.loads(inc['affected_ports'] or '[]')
    gpon_ports = [p for p in ports if re.fullmatch(r'gpon-olt_\d+/\d+/\d+', p)]
    if ports and not gpon_ports:
        return None
    since = (datetime.datetime.strptime(inc['started_at'], '%Y-%m-%d %H:%M:%S')
             - datetime.timedelta(minutes=c['window_min'])).strftime('%Y-%m-%d %H:%M:%S')
    data: dict = {}
    if gpon_ports and len(gpon_ports) <= 8:
        for p in gpon_ports:
            for lead, v in get_port_offline_info_snmp_sync(
                    ocfg['host'], ocfg['community'], p, 5.0).items():
                data[(p, lead)] = v
    else:
        data = get_olt_offline_info_snmp_sync(ocfg['host'], ocfg['community'], 10.0)
    return summarize_causes(data, since, c)


def _has_firing_alert_prefix(iid: int, prefix: str) -> bool:
    """Return True if the incident has a firing non-recovery alert with the given prefix."""
    with db_conn() as cn:
        rows = fetchall(cn, 'SELECT alertname FROM incident_alerts '
                            'WHERE incident_id=? AND am_status=?', (iid, 'firing'))
    return any(
        str(r.get('alertname') or '').startswith(prefix)
        and not str(r.get('alertname') or '').endswith('Recovered')
        for r in rows
    )


# ─── ЭТАП 2: ОБОГАЩЕНИЕ ─────────────────────────────────────────────────────

def _olt_names(olt: str, ocfg: dict | None) -> list[str]:
    names = [olt]
    if ocfg:
        al = ocfg.get('aliases') or []
        if isinstance(al, str):
            al = [a.strip() for a in al.split(',') if a.strip()]
        names += list(al)
    return list(dict.fromkeys(n for n in names if n))


def enrich(iid: int, force: bool = False, allow_recovered: bool = False, *, load_stops: bool = True) -> None:
    """Доступность OLT, причины отключения (SNMP), Radius Stop-сессии и Syslog."""
    c = cfg()
    inc = _get(iid)
    allowed = (*DEDUP, 'recovered') if allow_recovered else DEDUP
    if not inc or inc['status'] not in allowed or inc['scope'] == 'rca':
        return
    if not force and inc['analyzed_at'] and inc['analyzed_at'] > _ago(c['enrich_throttle_sec']):
        return
    if inc['scope'] == 'switch':
        return _enrich_switch(inc, c, load_stops=load_stops)
    from olt_driver import get_olt_config
    from incident_vlogs import enabled
    olt = inc['olt']
    try:
        ocfg = get_olt_config(olt)
    except ValueError:
        ocfg = None
    snmp = None
    err, term, dg_syslog = '', None, 0
    already_enriched = bool((inc.get('analyzed_at') or inc.get('olt_reach'))
                            and inc.get('olt_reach') != 'unknown_service')
    if inc['status'] == 'recovered' and already_enriched:
        if enabled(c):
            try:
                term = _enrich_vlogs(inc, ocfg, c, load_stops=load_stops)
                term.pop('_dg', 0)
            except Exception as e:
                err = f'VictoriaLogs: {e}'[:250]
                log.warning(f'vlogs enrich #{iid}: {e}')
        _run_tx(lambda cn: execute(
            cn,
            'UPDATE incidents SET term_json=?, enrich_error=?, analyzed_at=? WHERE id=?',
            (json.dumps(term, ensure_ascii=False) if term else inc.get('term_json', ''), err, _now(), iid),
        ))
        return
    service_owned = False
    try:
        from olt_service.ownership import flask_owns_olt_connections
        service_owned = not flask_owns_olt_connections()
    except Exception:
        service_owned = False

    if service_owned:
        # In service-owner mode Flask must not probe the OLT or issue SNMP.
        # A failed RPC is fail-closed: do not fall back to local SNMP.
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter, OltRpcBadRequest
            result = OltReadOnlyRpcAdapter().incidents_olt_enrichment(
                olt, json.loads(inc['affected_ports'] or '[]'),
                window_min=c['window_min'], started_at=inc['started_at'], timeout=2.0)
            reach = result.get('reach', 'unknown_service')
            snmp = result.get('snmp')
            if result.get('snmp_error'):
                log.warning(f'service SNMP summary #{iid}: {result["snmp_error"]}')
        except OltRpcBadRequest as e:
            reach = ''
            err = f'Connection Service (параметры): {e}'[:250]
            log.warning(f'incident OLT enrichment RPC params #{iid}: {e}')
        except Exception as e:
            reach = 'unknown_service'
            err = f'Connection Service: {e}'[:250]
            log.warning(f'incident OLT enrichment RPC #{iid}: {e}')
    else:
        reach = 'unknown_olt' if not ocfg else ('up' if host_alive(ocfg['host']) else 'down')
        if reach == 'up' and ocfg.get('community'):
            try:
                snmp = _snmp_summary(inc, ocfg, c)
            except Exception as e:
                log.warning(f'snmp summary #{iid}: {e}')

    if enabled(c):
        try:
            term = _enrich_vlogs(inc, ocfg, c, load_stops=load_stops)
            dg_syslog = term.pop('_dg', 0)
        except Exception as e:
            vlogs_error = f'VictoriaLogs: {e}'[:250]
            err = '; '.join(x for x in (err, vlogs_error) if x)[:250]
            log.warning(f'vlogs enrich #{iid}: {e}')

    snmp_info = snmp if isinstance(snmp, dict) else None
    causes_map = snmp_info.get('causes', {}) if snmp_info else {}
    snmp_total = snmp_info.get('total', 0) if snmp_info else 0
    snmp_mass = snmp_info.get('mass', '') if snmp_info else ''
    los_cnt = causes_map.get('LOS', 0) + causes_map.get('LOSi', 0)
    tag, note = '', ''
    if reach == 'down':
        tag, note = 'olt_unreachable', ('OLT не отвечает (TCP 23/22/80/443 и ping) — вероятно, '
                                        'пропало питание или связь с узлом')
    elif snmp_info and snmp_mass == 'DyingGasp':
        tag = 'mass_dying_gasp'
        note = (f"Массовый DyingGasp: {causes_map['DyingGasp']} из {snmp_total} ONU "
                f"({int(snmp_info['ratio'] * 100)}%) — вероятно, пропало питание")
    elif snmp_info and snmp_mass in ('LOS', 'LOSi'):
        tag = 'mass_los'
        note = (f"Массовый {snmp_mass}: {causes_map[snmp_mass]} из {snmp_total} ONU "
                f"({int(snmp_info['ratio'] * 100)}%) — вероятно, обрыв/авария ВОЛС")
    elif snmp_total and los_cnt >= c['mass_min'] and (los_cnt / snmp_total) >= c['mass_ratio']:
        ratio_pct = int(round(los_cnt * 100 / snmp_total))
        tag = 'mass_los'
        note = (f"Массовый LOS/LOSi: {los_cnt} из {snmp_total} ONU "
                f"({ratio_pct}%) — вероятно, обрыв/авария ВОЛС")
    elif dg_syslog >= c['mass_min']:
        tag = 'mass_dying_gasp'
        note = f'Syslog: {dg_syslog} сообщений DyingGasp с OLT — вероятно, пропало питание'
    elif reach != 'down' and not snmp_total and _has_firing_alert_prefix(iid, 'GponMassLosi'):
        tag = 'mass_los'
        note = 'Alertmanager (GponMassLosi): массовая потеря оптического сигнала ONU'
    elif reach == 'unknown_olt':
        note = f'OLT «{olt}» не найдена в настройках OLTman — проверка доступности невозможна'
    elif reach == 'unknown_service':
        note = 'Connection Service недоступен — проверка OLT и SNMP не выполнена'
    elif snmp_total:
        parts = ', '.join(f'{k}: {v}' for k, v in sorted(causes_map.items(), key=lambda kv: -kv[1]))
        if snmp_mass == 'Unknown':
            note = f'SNMP: причина отключения ONU не определена ({parts})'
        else:
            note = f'Смешанные/единичные причины SNMP ({parts}) — ниже массового порога'

    _run_tx(lambda cn: execute(
        cn,
        'UPDATE incidents SET cause_tag=?, cause_note=?, cause_json=?, term_json=?, '
        'olt_reach=?, enrich_error=?, analyzed_at=? WHERE id=?',
        (tag, note, json.dumps(snmp, ensure_ascii=False) if snmp else '',
         json.dumps(term, ensure_ascii=False) if term else '', reach, err, _now(), iid),
    ))
    inc_now = _get(iid) or {**inc, 'cause_tag': tag, 'cause_note': note}
    _emit_update(iid, **_inc_event_meta(inc_now))


def _device_ip(name: str, iid: int) -> str:
    """IP коммутатора: топология → label алерта (ip/instance/address) → само имя."""
    sw = ((cfg().get('topology') or {}).get('switches') or {}).get(name) or {}
    if sw.get('ip'):
        return sw['ip']
    with db_conn() as cn:
        row = fetchone(cn, 'SELECT labels FROM incident_alerts WHERE incident_id=? '
                           'ORDER BY id DESC LIMIT 1', (iid,))
    lab = json.loads(row['labels']) if row else {}
    for k in ('ip', 'address', 'instance'):
        v = (lab.get(k) or '').strip()
        if v:
            return v.rsplit(':', 1)[0] if v.count(':') == 1 else v
    return name


def _sw_names(name: str) -> list[str]:
    sw = ((cfg().get('topology') or {}).get('switches') or {}).get(name) or {}
    al = sw.get('aliases') or []
    if isinstance(al, str):
        al = [a.strip() for a in al.split(',') if a.strip()]
    return list(dict.fromkeys([name, *al]))


def _radius_window(inc: dict, c: dict) -> tuple[str, str, str, str]:
    """Bounds for first Stop, last qualifying Stop, repeated Stops and Starts."""
    origin = inc['started_at']
    begin = _shift(origin, -60 * c['stop_before_min'])
    cutoff = _shift(origin, 60 * c['stop_after_min'])
    stop_end = start_end = _now()
    if inc['status'] in _ARCHIVED:
        closed = inc['closed_at']
        if not closed or closed < origin:
            raise ValueError('Некорректное время закрытия аварии')
        stop_end = min(stop_end, closed)
        start_end = min(start_end, _shift(closed, 1800))
    return begin, min(cutoff, stop_end), stop_end, start_end


def _initial_stops(inc: dict, c: dict, names: list[str]) -> None:
    import incident_vlogs as vl
    begin, end, _, _ = _radius_window(inc, c)
    # Include the entire final second of _time, even when both offsets are zero.
    rows = vl.fetch_sessions(c, names, inc['port'], 'stop', begin, _shift(end, 1),
                             iface=inc['scope'] == 'switch', all_events=True)
    _store_sessions(inc['id'], [s for s in rows if begin <= s['ts'] <= end])


def _enrich_switch(inc: dict, c: dict, *, load_stops: bool = True) -> None:
    """Коммутатор (FTTH, нет в OLTman): доступность, Radius Stop-сессии, syslog."""
    import incident_vlogs as vl
    name, iid = inc['olt'], inc['id']
    ip = _device_ip(name, iid)
    reach = inc['olt_reach'] if inc['status'] == 'recovered' else ('up' if host_alive(ip) else 'down')
    sw = ((cfg().get('topology') or {}).get('switches') or {}).get(name) or {}
    err = ''
    if vl.enabled(c):
        try:
            hosts = list(dict.fromkeys([name, ip, *(sw.get('syslog') or [])]))
            t0 = datetime.datetime.strptime(inc['started_at'], '%Y-%m-%d %H:%M:%S')
            start = (t0 - datetime.timedelta(minutes=c['syslog_before_min'])).strftime('%Y-%m-%d %H:%M:%S')
            end = _vlogs_window_end(inc, post_recovery_min=5)
            if load_stops:
                _initial_stops(inc, c, _sw_names(name))
            logs = vl.fetch_syslog(c, hosts, start, end, 300)
            def _sw_tx(cn):
                rows = fetchall(cn, 'SELECT cause, COUNT(*) AS n FROM incident_sessions '
                                    'WHERE incident_id=? GROUP BY cause', (iid,))
                n, r = _session_totals(cn, iid)
                execute(cn, 'UPDATE incidents SET sessions_total=?, sessions_recovered=?, '
                            'recovery_pct=?, term_json=? WHERE id=?',
                        (n, r, int(r * 100 / n) if n else -1,
                         json.dumps({'terminate': {(x['cause'] or '—'): x['n'] for x in rows}},
                                    ensure_ascii=False), iid))
                _sync_incident_logs(cn, iid, logs)
            _run_tx(_sw_tx)
        except Exception as e:
            err = f'VictoriaLogs: {e}'[:250]
    if inc['status'] == 'recovered':
        _run_tx(lambda cn: execute(
            cn,
            'UPDATE incidents SET enrich_error=?, analyzed_at=? WHERE id=?',
            (err, _now(), iid),
        ))
        return
    tag, note = ('switch_down', f'Коммутатор {name} ({ip}) не отвечает (TCP/ping)') if reach == 'down' else ('', '')
    _run_tx(lambda cn: execute(
        cn,
        'UPDATE incidents SET cause_tag=?, cause_note=?, olt_reach=?, enrich_error=?, '
        'analyzed_at=? WHERE id=?', (tag, note, reach, err, _now(), iid),
    ))
    inc_now = _get(iid) or {**inc, 'cause_tag': tag, 'cause_note': note}
    _emit_update(iid, **_inc_event_meta(inc_now))


def _sync_incident_logs(cn, iid: int, logs: list[dict]) -> None:
    """Replace incident_logs rows only when the syslog slice actually changed."""
    want = [(r['ts'], r['host'][:128], r['msg'][:500]) for r in logs[:200]]
    cur = [(r['ts'], r['host'], r['msg']) for r in fetchall(
        cn, 'SELECT ts,host,msg FROM incident_logs WHERE incident_id=? ORDER BY id', (iid,))]
    if cur == want:
        return
    execute(cn, 'DELETE FROM incident_logs WHERE incident_id=?', (iid,))
    if want:
        from db import executemany
        executemany(cn, 'INSERT INTO incident_logs (incident_id,ts,host,msg) VALUES (?,?,?,?)',
                    [(iid, ts, host, msg) for ts, host, msg in want])


def _enrich_vlogs(inc: dict, ocfg: dict | None, c: dict, *, load_stops: bool = True) -> dict:
    import incident_vlogs as vl
    names = _olt_names(inc['olt'], ocfg)
    t0 = datetime.datetime.strptime(inc['started_at'], '%Y-%m-%d %H:%M:%S')
    end = _vlogs_window_end(inc, post_recovery_min=5)
    if load_stops:
        _initial_stops(inc, c, names)

    hosts = names + ([ocfg['host']] if ocfg and ocfg.get('host') else [])
    s_start = (t0 - datetime.timedelta(minutes=c['syslog_before_min'])).strftime('%Y-%m-%d %H:%M:%S')
    logs = vl.fetch_syslog(c, hosts, s_start, end, 300)
    def _vl_tx(cn):
        _sync_incident_logs(cn, inc['id'], logs)
        rows = fetchall(cn, 'SELECT cause, COUNT(*) AS n FROM incident_sessions '
                            'WHERE incident_id=? GROUP BY cause', (inc['id'],))
        _save_totals(cn, inc['id'])
        return rows
    rows = _run_tx(_vl_tx)
    dg = sum(1 for r in logs if re.search(r'dying.?gasp', r['msg'], re.I))
    term = {r['cause']: r['n'] for r in rows if r.get('cause')}
    return {'terminate': term, '_dg': dg}


def _advance_stops(cn, iid: int, latest: dict) -> bool:
    """Move existing subscribers forward only. Evidence belongs to one outage."""
    from db import executemany
    rows = fetchall(cn, 'SELECT id,skey,stopped_at FROM incident_sessions WHERE incident_id=? ORDER BY id', (iid,))
    updates = []
    for row in rows:
        s = latest.get(row['skey'])
        if s and s['ts'] > row['stopped_at']:
            updates.append((s['ts'], s['login'][:128], s['mac'][:32], s['onu'][:64],
                            s['port'][:64], s['cause'][:64], s.get('sn', '')[:32], row['id'], s['ts']))
    if updates:
        executemany(cn, 'UPDATE incident_sessions SET stopped_at=?,login=?,mac=?,onu=?,port=?,cause=?,sn=?,'
                        "recovered=0,started_at='',onu_down=0,onu_up=0,onu_up_at='' WHERE id=? AND stopped_at<?",
                    updates)
    return bool(updates)


def _insert_sessions(cn, iid: int, by_key: dict) -> None:
    from db import executemany
    if not by_key:
        return
    params = [(iid, key, s['login'][:128], s['mac'][:32], s['onu'][:64], s['port'][:64],
               s['cause'][:64], s['ts'], s.get('sn', '')[:32]) for key, s in sorted(by_key.items())]
    verb = 'INSERT IGNORE INTO' if db_type() == 'mariadb' else 'INSERT OR IGNORE INTO'
    sql = (f'{verb} incident_sessions (incident_id,skey,login,mac,onu,port,cause,'
           'stopped_at,sn) VALUES (?,?,?,?,?,?,?,?,?)')
    executemany(cn, sql, params)


def _store_sessions(iid: int, sessions: list[dict]) -> None:
    if not sessions:
        return
    by_key = {}
    for s in sessions:
        key = s['skey'][:190]
        if key not in by_key or s['ts'] > by_key[key]['ts']:
            by_key[key] = s

    def _tx(cn):
        _insert_sessions(cn, iid, by_key)
        if _advance_stops(cn, iid, by_key):
            _save_totals(cn, iid)
    _run_tx(_tx)


# ─── ЭТАП 3: ВОССТАНОВЛЕНИЕ ─────────────────────────────────────────────────

def _session_totals(c, iid: int) -> tuple[int, int]:
    # One subscriber can be present in both OLT and port alerts. Keep them
    # pending until every Stop for that key has a corresponding Start.
    ids = _descendants(c, iid)
    if len(ids) == 1:
        source = 'incident_sessions WHERE incident_id=?'
    else:
        ph = ','.join('?' * len(ids))
        source = (f'(SELECT MIN(recovered) AS recovered FROM incident_sessions '
                  f'WHERE incident_id IN ({ph}) GROUP BY skey) AS grouped_sessions')
    row = fetchone(c, f'SELECT COUNT(*) AS n, SUM(recovered) AS r FROM {source}', tuple(ids))
    return row['n'], int(row['r'] or 0)


def _save_totals(c, iid: int) -> int:
    """Пересчитать счётчики. Абонент восстановлен, если есть Start или поднялась ONU."""
    n, started = _session_totals(c, iid)
    ids = _descendants(c, iid)
    ph = ','.join('?' * len(ids))
    row = fetchone(c, 'SELECT SUM(up) AS up, SUM(ok) AS ok FROM ('
                      'SELECT MIN(onu_up) AS up, '
                      'MIN(CASE WHEN recovered=1 OR onu_up=1 THEN 1 ELSE 0 END) AS ok '
                      f'FROM incident_sessions WHERE incident_id IN ({ph}) GROUP BY skey) AS t',
                   tuple(ids))
    up, ok = int(row['up'] or 0), int(row['ok'] or 0)
    pct = int(ok * 100 / n) if n else -1
    execute(c, 'UPDATE incidents SET sessions_total=?, sessions_recovered=?, onu_recovered=?, '
               'sessions_restored=?, recovery_pct=? WHERE id=?', (n, started, up, ok, pct, iid))
    return pct


def _done(r: dict) -> int:
    return max(r['sessions_recovered'], r.get('sessions_restored') or 0)


ONU_DROP_WINDOW_SEC = 600


def _onu_states(olt: str, port: str) -> dict:
    """SNMP напрямую только в процессе-владельце OLT, иначе через RPC."""
    from olt_service.ownership import olt_rpc_route_enabled, olt_connection_process
    if olt_rpc_route_enabled() and olt_connection_process() != 'service':
        from olt_rpc.adapter import OltReadOnlyRpcAdapter
        return OltReadOnlyRpcAdapter().incidents_onu_states(olt, port)
    from olt_rpc.incidents import onu_states_sync
    return onu_states_sync(olt, port)


def _check_onu(iid: int, olt: str, ocfg: dict | None) -> bool:
    """Отметить поднявшиеся ONU. Только те, что действительно падали:
    виделись не в working или их last offline на OLT совпадает со Stop
    (иначе авария на BRAS закрылась бы по всегда включённым ONU)."""
    if not ocfg or not ocfg.get('community') or not str(ocfg.get('vendor', '')).startswith('zte'):
        return False
    with db_conn() as cn:
        rows = fetchall(cn, 'SELECT id,sn,onu,port,stopped_at,onu_down FROM incident_sessions '
                            'WHERE incident_id=? AND onu_up=0', (iid,))
    ports: dict[str, list] = {}
    for r in rows:
        if r['port'].startswith('gpon-olt_'):
            ports.setdefault(r['port'], []).append(r)
    down, up = [], []
    for port, items in ports.items():
        try:
            data = _onu_states(olt, port)
            states, offline = data['states'], data['offline']
            by_sn = {s['sn'].upper(): s for s in states if s['sn']}
            by_lead = {s['lead']: s for s in states}
            for r in items:
                if r['sn']:
                    st = by_sn.get(r['sn'])
                else:
                    lead = r['onu'].rpartition(':')[2]
                    st = by_lead.get(int(lead)) if lead.isdigit() else None
                if not st:
                    continue
                if st['phase'] != 'working':
                    down.append((r['id'], r['stopped_at']))
                    continue
                dropped = bool(r['onu_down'])
                if not dropped and r['stopped_at']:
                    t = offline.get(str(st['lead']), '')
                    dropped = bool(t) and (_shift(r['stopped_at'], -ONU_DROP_WINDOW_SEC) <= t
                                           <= _shift(r['stopped_at'], ONU_DROP_WINDOW_SEC))
                if dropped:
                    up.append((_now(), r['id'], r['stopped_at']))
        except Exception as e:
            log.warning('incident #%s: ONU state %s: %s', iid, port, str(e) or type(e).__name__)
    if down or up:
        def _tx(cn):
            from db import executemany
            if down:
                executemany(cn, 'UPDATE incident_sessions SET onu_down=1 WHERE id=? AND stopped_at=?', down)
            if up:
                executemany(cn, 'UPDATE incident_sessions SET onu_up=1, onu_up_at=? WHERE id=? AND stopped_at=?', up)
        _run_tx(_tx)
    return bool(up)


def _vlogs_window_end(inc: dict, post_recovery_min: int = 30) -> str:
    """Верхняя граница окна VictoriaLogs (для recovered ограничена closed_at + окно)."""
    now_limit = datetime.datetime.now() + datetime.timedelta(minutes=1)
    if inc.get('status') == 'recovered' and inc.get('closed_at'):
        try:
            closed_dt = datetime.datetime.strptime(inc['closed_at'], '%Y-%m-%d %H:%M:%S')
            return min(now_limit, closed_dt + datetime.timedelta(minutes=post_recovery_min)).strftime('%Y-%m-%d %H:%M:%S')
        except ValueError:
            pass
    return now_limit.strftime('%Y-%m-%d %H:%M:%S')


def _check_onu_recovery(inc: dict) -> bool:
    """Wait for a quiet period after the last signal before checking the OLT."""
    iid = inc['id']
    if (inc['scope'] not in ('olt', 'port') or inc['status'] not in DEDUP
            or inc['last_signal_at'] > _ago(_ONU_RECOVERY_DELAY_SEC)):
        return False
    with db_conn() as cn:
        if fetchone(cn, "SELECT id FROM incidents WHERE parent_id=? AND status!='recovered' LIMIT 1", (iid,)):
            return False
        pending = _pending_onus(cn, iid)
    if pending:
        ifaces = sorted(set(pending.values()))
        port = _norm_port(inc['port'])
        if any(not onu or (port and _norm_port(onu) != port) for onu in ifaces):
            return False
        try:
            from olt_service.ownership import olt_rpc_route_enabled, olt_connection_process
            if olt_rpc_route_enabled() and olt_connection_process() != 'service':
                from olt_rpc.adapter import OltReadOnlyRpcAdapter
                result = OltReadOnlyRpcAdapter().incidents_onus_working(inc['olt'], ifaces)
                if result.get('working') is not True:
                    return False
            else:
                from olt_rpc.incidents import onus_working_sync
                if not onus_working_sync(inc['olt'], ifaces):
                    return False
        except Exception as exc:
            log.warning('incident #%s ONU recovery check failed: %s', iid, str(exc) or type(exc).__name__)
            return False
    # has_radius_start = True если была хотя бы одна RADIUS Start сессия
    has_radius_start = bool(inc.get('sessions_recovered'))
    return _mark_recovered(iid, checked_onus=pending, has_radius_start=has_radius_start)


START_BEFORE_STOP_SEC = 120


def _shift(ts: str, sec: int) -> str:
    fmt = '%Y-%m-%d %H:%M:%S'
    return (datetime.datetime.strptime(ts, fmt) + datetime.timedelta(seconds=sec)).strftime(fmt)


def _same_line(row: dict, event: dict) -> bool:
    if any(row.get(k) and event.get(k) and row[k] != event[k] for k in ('sn', 'port')):
        return False
    return not (row.get('onu', '').startswith('gpon-onu_') and event.get('onu', '').startswith('gpon-onu_')
                and row['onu'] != event['onu'])


def _radius_events(inc: dict, c: dict, ocfg: dict | None, *, complete: bool = False):
    """Derive membership before reducing the events to a single outage per subscriber."""
    import incident_vlogs as vl
    begin, cutoff, stop_end, start_end = _radius_window(inc, c)
    switch = inc['scope'] == 'switch'
    names = _sw_names(inc['olt']) if switch else _olt_names(inc['olt'], ocfg)
    options = dict(iface=switch, all_events=True, complete=complete)
    stops = vl.fetch_sessions(c, names, inc['port'], 'stop', begin, _shift(stop_end, 1), **options)
    members, stopped_ids = {}, set()
    has_history = False
    for event in stops:
        if not begin <= event['ts'] <= stop_end:
            continue
        has_history = True
        key = event['skey'][:190]
        if event['ts'] <= cutoff:
            members[key] = event
        if event.get('sid'):
            stopped_ids.add((key, event['sid']))
    latest = members.copy()
    for event in stops:
        key = event['skey'][:190]
        if key in members and cutoff < event['ts'] <= stop_end and _same_line(members[key], event):
            latest[key] = event
    starts = {}
    for event in vl.fetch_sessions(c, names, inc['port'], 'start', begin, start_end, **options):
        if begin <= event['ts'] <= start_end:
            starts.setdefault(event['skey'][:190], []).append(event)
    return latest, starts, stopped_ids, has_history


def _matching_start(row: dict, candidates: list[dict], stop: dict | None, stopped_ids: set) -> str:
    """Keep the Start on the same line. A delayed Stop may follow a different session's Start."""
    for event in reversed(candidates):
        if not _same_line(row, event):
            continue
        sid = event.get('sid')
        if sid and (row['skey'], sid) in stopped_ids:
            continue
        if event['ts'] >= row['stopped_at']:
            return event['ts']
        if (sid and stop and stop.get('sid') and stop['ts'] == row['stopped_at']
                and event['ts'] >= _shift(row['stopped_at'], -START_BEFORE_STOP_SEC)):
            return event['ts']
    return ''


def check_recovery(iid: int, allow_recovered: bool = False) -> None:
    """Сверка Start RADIUS и проверка ONU абонентов без Start."""
    c = cfg()
    import incident_vlogs as vl
    inc = _get(iid)
    allowed = (*DEDUP, 'recovered') if allow_recovered else DEDUP
    if not inc or inc['status'] not in allowed:
        return
    if inc['scope'] == 'rca':
        _rollup(iid)
        return
    is_sw = inc['scope'] == 'switch'
    if not vl.enabled(c) and not is_sw:
        return
    need_stop_catchup = (
        vl.enabled(c)
        and inc['status'] in ACTIVE
        and inc.get('started_at', '') >= _ago(60 * c['stop_after_min'])
        and inc['sessions_total'] < inc.get('peak_stops', 0)
    )
    if (not inc['sessions_total'] or need_stop_catchup) and vl.enabled(c):
        enrich(iid, force=False, allow_recovered=allow_recovered)
        inc = _get(iid)
        if not inc or inc['status'] not in allowed:
            return
    if not inc['sessions_total']:
        if is_sw and _all_resolved(iid):          # нет Radius-данных: закрываем по resolved
            _apply_recovery_status(iid, 100)
        return
    from olt_driver import get_olt_config
    try:
        ocfg = None if is_sw else get_olt_config(inc['olt'])
    except ValueError:
        ocfg = None
    latest, starts, stopped_ids, _ = _radius_events(inc, c, ocfg)
    onu_changed = False if is_sw or inc['status'] in _ARCHIVED else _check_onu(iid, inc['olt'], ocfg)
    def _rec_tx(cn):
        added = {}
        if latest:
            known = {r['skey'] for r in fetchall(cn, 'SELECT skey FROM incident_sessions WHERE incident_id=?', (iid,))}
            added = {k: v for k, v in latest.items() if k not in known}
            _insert_sessions(cn, iid, added)
        advanced = _advance_stops(cn, iid, latest) if latest else False
        rows = fetchall(cn, 'SELECT id,skey,stopped_at,sn,port,onu FROM incident_sessions '
                            'WHERE incident_id=? AND recovered=0 ORDER BY id', (iid,))
        updates = []
        for r in rows:
            key = r['skey']
            ts = _matching_start(r, starts.get(key, []), latest.get(key), stopped_ids)
            if ts:
                updates.append((ts, r['id'], r['stopped_at']))
        if updates:
            from db import executemany
            executemany(cn, 'UPDATE incident_sessions SET recovered=1, started_at=? '
                            'WHERE id=? AND stopped_at=? AND recovered=0', updates)
        return _save_totals(cn, iid), advanced or bool(added), bool(updates)
    pct, advanced, new_starts = _run_tx(_rec_tx)
    changed = advanced or new_starts or onu_changed
    _apply_recovery_status(iid, pct, check_onus=True)
    if inc['status'] == 'recovered' and changed:
        inc_now = _get(iid) or inc
        _emit_update(iid, **_inc_event_meta(inc_now))
    if inc['parent_id']:
        _rollup(inc['parent_id'])
    if changed and pct < 100 and (inc['status'] == 'partial' or inc['parent_id'] or
                                  (advanced and inc['status'] == 'active' and pct == 0)):
        _emit_update(iid)


def _all_resolved(iid: int) -> bool:
    """Все алерты аварии (по fingerprint) в последнем состоянии resolved."""
    with db_conn() as cn:
        rows = fetchall(cn, 'SELECT fingerprint, labels, am_status FROM incident_alerts '
                            'WHERE incident_id=? ORDER BY id', (iid,))
    last = {(r['fingerprint'] or r['labels']): r['am_status'] for r in rows}
    return bool(last) and all(v != 'firing' for v in last.values())


def _apply_recovery_status(iid: int, pct: int, *, check_onus: bool = False) -> None:
    """Частично восстановленные дочерние аварии остаются в группе."""
    inc = _get(iid)
    if not inc or inc['status'] not in DEDUP or pct < 0:
        return
    if pct >= 100 and _mark_recovered(iid):
        return
    if check_onus and _check_onu_recovery(inc):
        return
    elif inc['status'] == 'partial' and not _done(inc):
        _run_tx(lambda cn: execute(cn, "UPDATE incidents SET status='active' WHERE id=? AND status='partial' "
                                  "AND sessions_restored=0 AND sessions_recovered=0", (iid,)))
    elif (pct > 0 or _done(inc) > 0) and inc['status'] == 'active':
        _run_tx(lambda cn: execute(cn, "UPDATE incidents SET status='partial' WHERE id=? AND status='active'", (iid,)))
        inc_now = _get(iid) or inc
        if inc_now['status'] == 'partial':
            _emit_update(iid, status='partial', **_inc_event_meta(inc_now))


def _close_children(cn, pid: int, status: str, who: str, reason: str) -> None:
    now = _now()
    for k in fetchall(cn, 'SELECT id,sessions_total,sessions_recovered,sessions_restored FROM incidents WHERE parent_id=? AND status IN (?,?,?)',
                      (pid, *DEDUP)):
        full = k['sessions_total'] > 0 and _done(k) == k['sessions_total']
        values = ('recovered', 'auto', RECOVERY_LOCAL) if full and status == 'closed' else (status, who, reason)
        execute(cn, 'UPDATE incidents SET status=?, closed_by=?, close_reason=?, closed_at=?, needs_attention=0 '
                    'WHERE id=?', (*values, now, k['id']))
        # При закрытии по SNMP отмечаем у дочерних подъём ONU, а не сессии.
        if reason in (RECOVERY_ONU, RECOVERY_ONU_SNMP) and _session_totals(cn, k['id'])[0]:
            execute(cn, 'UPDATE incident_sessions SET onu_up=1, onu_up_at=? '
                        'WHERE incident_id=? AND recovered=0 AND onu_up=0', (now, k['id']))
            _save_totals(cn, k['id'])
        _close_children(cn, k['id'], status, who, reason)


def _rollup(pid: int) -> None:
    """Агрегаты мастера (Этап 4) + статус по суммарному восстановлению детей."""
    _refresh_master(pid)
    inc = _get(pid)
    while inc:
        # A synthetic RCA group has no webhook of its own. A recovery for
        # one port must never resolve an unrelated sibling.
        if not (inc['scope'] == 'rca' and inc['status'] in DEDUP and _mark_recovered(pid)):
            _apply_recovery_status(pid, inc['recovery_pct'])
        if not inc['parent_id']:
            break
        pid = inc['parent_id']
        inc = _get(pid)


def _refresh_master(pid: int) -> None:
    def _tx(cn):
        kids = fetchall(cn, 'SELECT * FROM incidents WHERE parent_id=?', (pid,))
        if not kids:
            return False
        ports: set = set()
        for k in kids:
            if k['scope'] == 'rca':
                ports.update(json.loads(k['affected_ports'] or '[]'))
            else:
                ps = json.loads(k['affected_ports'] or '[]')
                ports.update(f"{k['olt']} {p}".strip() for p in ps) if ps else ports.add(k['olt'])
        tot, rec = _session_totals(cn, pid)
        if not tot:
            tot = sum(k['sessions_total'] for k in kids)
            rec = sum(k['sessions_recovered'] for k in kids)
        own = fetchone(cn, 'SELECT scope, started_at, affected_ports FROM incidents WHERE id=?', (pid,))
        started = min(k['started_at'] for k in kids)
        if own['scope'] == 'rca':
            execute(cn, 'UPDATE incidents SET peak_stops=?, last_stops=?, alerts_count=?, started_at=?, '
                        'last_signal_at=?, affected_ports=?, sessions_total=?, sessions_recovered=?, '
                        'recovery_pct=? WHERE id=?',
                    (sum(k['peak_stops'] for k in kids), sum(k['last_stops'] for k in kids),
                     sum(k['alerts_count'] for k in kids), started,
                     max(k['last_signal_at'] for k in kids), json.dumps(sorted(ports)),
                     tot, rec, int(rec * 100 / tot) if tot else -1, pid))
        else:       # OLT/коммутатор как родитель: свои счётчики сохраняем
            execute(cn, 'UPDATE incidents SET sessions_total=?, sessions_recovered=?, recovery_pct=? '
                        'WHERE id=?', (tot, rec, int(rec * 100 / tot) if tot else -1, pid))
        if _session_totals(cn, pid)[0]:
            _save_totals(cn, pid)
        else:
            up = sum(k['onu_recovered'] for k in kids)
            ok = sum(_done(k) for k in kids)
            execute(cn, 'UPDATE incidents SET onu_recovered=?, sessions_restored=?, recovery_pct=? '
                        'WHERE id=?', (up, ok, int(ok * 100 / tot) if tot else -1, pid))
        return True
    if not _run_tx(_tx):
        return
    parent = _get(pid)
    if parent and parent['parent_id']:
        _refresh_master(parent['parent_id'])


def _close_expired_incidents() -> None:
    """Only confirmed recovery closes a timed-out incident. Keep polling the rest."""
    with _cross_worker_lock('incident_webhook', ttl_sec=20, wait_sec=15.0):
        now = datetime.datetime.now()
        with db_conn() as c:
            rows = fetchall(c, "SELECT id, last_signal_at, timeout_sec FROM incidents "
                              "WHERE status IN (?,?,?) AND timeout_sec>0 AND needs_attention=0", DEDUP)
        for row in rows:
            try:
                last_signal = datetime.datetime.strptime(row['last_signal_at'], '%Y-%m-%d %H:%M:%S')
            except (TypeError, ValueError):
                continue
            if last_signal + datetime.timedelta(seconds=int(row['timeout_sec'])) > now:
                continue
            iid = row['id']
            inc = _get(iid)
            if not inc or inc['status'] not in DEDUP or inc['needs_attention']:
                continue
            if inc['sessions_total'] and _done(inc) == inc['sessions_total']:
                if _mark_recovered(iid):
                    if inc['parent_id']:
                        _rollup(inc['parent_id'])
                    continue
            elif _done(inc):
                _apply_recovery_status(iid, inc['recovery_pct'])
            def _flag(c):
                current = iid
                while current:
                    item = fetchone(c, 'SELECT status,parent_id,needs_attention FROM incidents WHERE id=?',
                                    (current,))
                    if not item or item['status'] not in DEDUP or item['needs_attention']:
                        return None
                    execute(c, 'UPDATE incidents SET needs_attention=1 WHERE id=? AND status IN (?,?,?)',
                            (current, *DEDUP))
                    if not item['parent_id']:
                        return current
                    current = item['parent_id']
            root = _run_tx(_flag)
            if root:
                _emit_update(root, needs_attention=True)


# фоновая сверка (Start-алерт может прийти один раз, сессии поднимаются долго)
_bg_started = False
_bg_thread: threading.Thread | None = None
_bg_stop = threading.Event()
_bg_lock = threading.Lock()


def _check_recovery_recovered(iid: int) -> None:
    """Дозаполнение Start-дат для недавно восстановленных инцидентов."""
    check_recovery(iid, allow_recovered=True)


def start_background() -> bool:
    """Start periodic incident reconciliation only in the configured owner process."""
    global _bg_started, _bg_thread
    from olt_service.ownership import incident_background_owner_allowed
    if not incident_background_owner_allowed():
        log.info("incident recheck worker not started in non-owner process")
        return False

    with _bg_lock:
        if _bg_thread is not None and _bg_thread.is_alive():
            return True
        _bg_stop.clear()

        def loop():
            while not _bg_stop.wait(max(30, cfg()['recheck_sec'])):
                try:
                    # Pick up vlogs/incidents settings saved by Flask in this worker process.
                    from db import invalidate_settings_cache
                    invalidate_settings_cache()
                    with db_conn() as cn:
                        ids = [r['id'] for r in fetchall(
                            cn, "SELECT id FROM incidents WHERE status IN (?,?,?) AND scope!='rca' "
                                "", DEDUP)]
                        recov_ids = [r['id'] for r in fetchall(
                            cn, "SELECT id FROM incidents WHERE status='recovered' AND scope!='rca' "
                                "AND closed_at >= ? AND (sessions_total=0 OR sessions_recovered < sessions_total)",
                            (_ago(1800),))]
                    list(_pool.map(_safe(check_recovery), ids))
                    _close_expired_incidents()
                    if recov_ids:
                        list(_pool.map(_safe(_check_recovery_recovered), recov_ids))
                except Exception:
                    log.exception('incident recheck loop')
            log.info("incident recheck worker stopped")

        _bg_thread = threading.Thread(target=loop, daemon=True, name='inc-recheck')
        _bg_thread.start()
        _bg_started = True
        return True


def stop_background(timeout: float = 10.0) -> bool:
    """Stop and join the periodic incident worker during owner-process shutdown."""
    global _bg_started, _bg_thread
    _bg_stop.set()
    with _bg_lock:
        thread = _bg_thread
    if thread is not None and thread is not threading.current_thread():
        thread.join(max(0.0, float(timeout)))
        if thread.is_alive():
            raise TimeoutError("incident recheck worker did not stop")
    with _bg_lock:
        if _bg_thread is thread:
            _bg_thread = None
            _bg_started = False
    return True


# ─── УВЕДОМЛЕНИЯ ─────────────────────────────────────────────────────────────

def _emit(event: str, data: dict) -> None:
    try:
        from connection_manager import cm
        if cm._sio:
            cm._sio.emit(event, data, to='operators')
    except Exception as e:
        log.debug(f'emit {event}: {e}')


_KIND = {'switch': 'Коммутатор', 'site': 'Узел', 'olt': 'OLT'}


def _title(inc: dict) -> str:
    if inc['scope'] == 'rca':
        k = (json.loads(inc['rca_json'] or '{}')).get('kind', '')
        return f"{_KIND.get(k, 'Узел')} {inc['olt']}"
    if inc['scope'] == 'switch':
        return f"Коммутатор {inc['olt']} {inc['port']}".strip()
    return f"{inc['olt']} {inc['port']}".strip()


def _inc_event_meta(inc: dict) -> dict:
    """Compact incident identity & stats attached to Socket.IO updates."""
    return {
        'title': _title(inc),
        'olt': inc.get('olt', ''),
        'port': inc.get('port', ''),
        'scope': inc.get('scope', ''),
        'cause_tag': inc.get('cause_tag', ''),
        'cause_note': inc.get('cause_note', ''),
        'stops': inc.get('peak_stops', 0),
        'sessions_recovered': inc.get('sessions_recovered', 0),
        'onu_recovered': inc.get('onu_recovered', 0),
        'sessions_total': inc.get('sessions_total', 0),
        'recovery_pct': inc.get('recovery_pct', -1),
    }


def _send(text: str) -> None:
    c = cfg()
    import requests
    from urlguard import validate_url
    if c.get('telegram_token') and c.get('telegram_chat_id'):
        try:
            requests.post(f"https://api.telegram.org/bot{c['telegram_token']}/sendMessage",
                          json={'chat_id': c['telegram_chat_id'], 'text': text},
                          timeout=5, allow_redirects=False)
        except Exception as e:
            log.warning(f'notify telegram: {e}')
    if c.get('notify_url'):
        try:
            notify_url = str(c['notify_url']).strip()
            validate_url(notify_url)
            requests.post(notify_url, json={'text': text}, timeout=5, allow_redirects=False)
        except Exception as e:
            log.warning(f'notify webhook: {e}')


def _notify_new(inc_id: int) -> None:
    inc = _get(inc_id)
    if not inc:
        return
    lines = [f"🚨 Авария #{inc['id']}: {_title(inc)}"]
    if inc['scope'] == 'rca':
        lines.append('Первопричина найдена, дочерних аварий объединено: '
                     f"{len(json.loads(inc['affected_ports'] or '[]'))} объектов")
    if inc['cause_note']:
        lines.append(inc['cause_note'])
    lines += [f"Упало сессий (Stop): {inc['peak_stops']}", f"Начало: {inc['started_at']}"]
    text = '\n'.join(lines)
    _emit('incident_new', {
        **_inc_event_meta(inc),
        'id': inc['id'],
        'started_at': inc.get('started_at', ''),
        'affected_ports': json.loads(inc.get('affected_ports') or '[]'),
        'text': text,
    })
    _send(text)


# ─── API ─────────────────────────────────────────────────────────────────────

# Only these SQL expressions may appear in ORDER BY. Sort before LIMIT so an
# old incident closed today is included even in a large archive.
_SORT_FIELDS = {
    'id': ('id',),
    'title': ('olt', 'port'),
    'started_at': ('started_at',),
    'closed_at': ('closed_at',),
    'peak_stops': ('peak_stops',),
    'recovery_pct': ('recovery_pct',),
    'pending': ('(sessions_total - sessions_recovered)',),
    'cause_tag': ("COALESCE(NULLIF(cause_tag, ''), NULLIF(olt_reach, ''), cause_note)", 'cause_note'),
    'close_reason': ('close_reason', 'closed_by'),
    'status': ("CASE WHEN needs_attention=1 THEN 2 WHEN status IN ('active', 'recovered') THEN 0 ELSE 1 END",),
}


class IncidentSortError(ValueError):
    pass


def _incident_order(archive: bool, sort: str, order: str) -> str:
    key = sort or ('closed_at' if archive else 'id')
    if key not in _SORT_FIELDS or order not in ('asc', 'desc') or (
            not archive and key in ('closed_at', 'close_reason')):
        raise IncidentSortError('Некорректная сортировка аварий')
    direction = 'ASC' if order == 'asc' else 'DESC'
    parts = []
    if key == 'recovery_pct':
        parts.append('(recovery_pct < 0) ASC')  # Нет данных RADIUS — всегда в конце.
    elif key == 'pending':
        parts.append('(sessions_total = 0) ASC')
    elif key == 'closed_at':
        parts.append("(closed_at = '') ASC")
    fields = _SORT_FIELDS[key]
    if key in ('title', 'close_reason'):
        lower = 'LOWER' if db_type() == 'mariadb' else 'inc_lower'
        fields = tuple(f'{lower}({field})' for field in fields)
    parts.extend(f'{field} {direction}' for field in fields)
    if key != 'id':
        parts.append('id DESC')
    return ', '.join(parts)


def _login_filter(c, login, subscriber='', *, time_search=None):
    """Keep exact RADIUS lookup separate from the UI's literal substring search."""
    maria = db_type() == 'mariadb'
    if login:
        if maria:
            return 'login = ? AND BINARY LOWER(login) = BINARY LOWER(?)', (login, login)
        if login.isascii():
            return 'login = ? COLLATE NOCASE', (login,)
        c.create_function('inc_lower', 1, str.lower)
        return 'inc_lower(login) = ?', (login.lower(),)

    lower = 'LOWER' if maria else 'inc_lower'
    if not maria:
        c.create_function('inc_lower', 1, str.lower)
    fields = ['login', 'onu', 'port']
    if time_search is not None:
        fields.extend(['mac', 'cause'])
    predicates = [f'INSTR({lower}({field}), ?) > 0' for field in fields]
    values = [subscriber.lower()] * len(fields)
    if time_search is not None:
        for field in ('stopped_at', 'started_at', 'onu_up_at'):
            predicates.append(f'INSTR({field}, ?) > 0')
            values.append(time_search)
    # Only normalize a plausible MAC fragment, never strip letters from a login.
    if re.fullmatch(r'[0-9a-fA-F]+(?:[.:-][0-9a-fA-F]+)*', subscriber):
        fragment = re.sub(r'[.:-]', '', subscriber).lower()
        if 2 <= len(fragment) <= 12:
            mac = "REPLACE(REPLACE(REPLACE(LOWER(mac), ':', ''), '-', ''), '.', '')"
            predicates.append(f'INSTR({mac}, ?) > 0')
            values.append(fragment)
    return '(' + ' OR '.join(predicates) + ')', tuple(values)


def _date_bound(day: str, clock: str, offset: int | None) -> str:
    value = f'{day} {clock}'
    if offset is None:
        return value
    zone = datetime.timezone(datetime.timedelta(minutes=offset))
    return datetime.datetime.fromisoformat(value).replace(tzinfo=zone).astimezone().strftime('%Y-%m-%d %H:%M:%S')


# A subscriber can occur at several levels of a merged incident. The list and
# the expanded card must take all timestamps from the same representative row.
_SESSION_PICK = ("COALESCE(MIN(CASE WHEN recovered=0 AND onu_up=0 THEN id END), "
                 "MIN(CASE WHEN recovered=0 THEN id END), MIN(CASE WHEN onu_up=0 THEN id END), MIN(id))")


def _subscriber_summaries(c, rows, login, subscriber):
    """Fetch one summary per visible incident, including its merged children."""
    ids = [row['id'] for row in rows]
    ph = ','.join('?' for _ in ids)
    predicate, values = _login_filter(c, login, subscriber)
    exact, exact_values = _login_filter(c, login or subscriber)
    sql = f"""
        WITH RECURSIVE tree(root_id, iid) AS (
            SELECT id, id FROM incidents WHERE id IN ({ph})
            UNION
            SELECT t.root_id, i.id FROM tree t JOIN incidents i ON i.parent_id=t.iid
        ), picked AS (
            SELECT root_id, {_SESSION_PICK} AS sid
            FROM tree JOIN incident_sessions ON incident_id=iid
            WHERE {predicate} GROUP BY root_id, skey
        ), candidates AS (
            SELECT root_id, sid, recovered, CASE WHEN {exact} THEN sid END AS exact_id
            FROM picked JOIN incident_sessions ON id=sid
        ), summary AS (
            SELECT root_id, COUNT(*) AS n, COUNT(CASE WHEN recovered=0 THEN 1 END) AS pending,
                   CASE WHEN COUNT(*)=1 THEN MIN(sid)
                        WHEN COUNT(exact_id)=1 THEN MIN(exact_id) END AS match_id
            FROM candidates GROUP BY root_id
        )
        SELECT root_id, n, pending, match_id, login, mac, onu, port,
               stopped_at, started_at, recovered, onu_up, onu_up_at
        FROM summary LEFT JOIN incident_sessions ON id=match_id
    """
    summaries = {}
    for item in fetchall(c, sql, (*ids, *values, *exact_values)):
        iid = item.pop('root_id')
        summary = {'count': item.pop('n'), 'pending': item.pop('pending')}
        if item.pop('match_id') is not None:
            _add_utc(item, 'stopped_at', 'started_at', 'onu_up_at')
            summary['session'] = item
        summaries[iid] = summary
    for row in rows:
        row['subscriber_summary'] = summaries.get(row['id'])


def _login_hits(c, login, subscriber='', *, by_session=False):
    # Keep each source session for the API. The list only needs distinct
    # recovery flags per incident, even for broad subscriber searches.
    predicate, values = _login_filter(c, login, subscriber)
    field = 'id' if by_session else 'recovered'
    prefix = f'''WITH RECURSIVE hits(iid, hit_value) AS (
        SELECT incident_id, {field} FROM incident_sessions WHERE {predicate}
        UNION
        SELECT i.parent_id, h.hit_value FROM incidents i JOIN hits h ON i.id=h.iid
        WHERE i.parent_id<>0
    ) '''
    return prefix, values


def active_incidents_by_login(login: str) -> dict:
    """Keep RADIUS and ONU evidence tied to the same Stop and source OLT."""
    from validators import canon_iface

    with db_conn() as c:
        prefix, values = _login_hits(c, login, by_session=True)
        rows = fetchall(c, f'''{prefix}
            SELECT root.id AS incident_id, src.id AS source_incident_id, src.olt,
                   COALESCE(NULLIF(s.port, ''), src.port) AS port, s.onu, s.sn,
                   s.stopped_at, s.recovered, s.started_at, s.onu_down, s.onu_up, s.onu_up_at
            FROM hits h JOIN incidents root ON root.id=h.iid
            JOIN incident_sessions s ON s.id=h.hit_value
            JOIN incidents src ON src.id=s.incident_id
            WHERE root.status IN (?,?) AND root.parent_id=0
            ORDER BY root.id DESC, s.stopped_at DESC, s.id DESC''',
                        (*values, *ACTIVE))
    for row in rows:
        row['port'] = canon_iface(row['port'])
        row['onu'] = canon_iface(row['onu'])
        row['radius_started'] = bool(row.pop('recovered'))
        row['onu_up'] = bool(row['onu_up'])
        down = row.pop('onu_down')
        row['onu_state'] = 'up' if row['onu_up'] else 'down' if down else 'unknown'
        row['stopped_at'] = row['stopped_at'] or None
        row['started_at'] = (row['started_at'] or None) if row['radius_started'] else None
        row['onu_up_at'] = (row['onu_up_at'] or None) if row['onu_up'] else None
        _add_utc(row, 'stopped_at', 'started_at', 'onu_up_at')
    return {'login': login, 'in_incident': bool(rows),
            'pending': any(not r['radius_started'] for r in rows),
            'incident_ids': list(dict.fromkeys(r['incident_id'] for r in rows)),
            'sessions': rows}


def incident_page(archive: bool = False, *, page=1, per_page=200, date_from='', date_to='',
                  sort='', order='desc', by_closure=False, search='', login='', subscriber='',
                  from_offset=None, to_offset=None) -> dict:
    ordering = _incident_order(archive, sort, order)
    date_field = 'closed_at' if archive and by_closure else 'started_at'
    where = 'status NOT IN (?,?,?)' if archive else 'status IN (?,?) AND parent_id=0'
    args = list(DEDUP if archive else ACTIVE)
    if date_from:
        where += f' AND {date_field} >= ?'
        args.append(_date_bound(date_from, '00:00:00', from_offset))
    if date_to:
        where += f' AND {date_field} <= ?'
        args.append(_date_bound(date_to, '23:59:59', to_offset))
    search = search.strip()
    if re.fullmatch(r'#[0-9]+', search):
        where += ' AND id = ?'
        args.append(search[1:])
    elif search:
        # Literal substring search, including underscores in GPON interface names.
        fields = ('id', "CASE WHEN scope = 'switch' THEN 'Коммутатор' ELSE '' END",
                  'olt', 'port', 'status', 'cause_tag', 'cause_note', 'close_reason',
                  'closed_by', 'started_at', 'closed_at')
        if db_type() == 'mariadb':
            text = "LOWER(CONCAT_WS(' ', " + ', '.join(fields) + '))'
        else:
            text = "inc_lower(" + " || ' ' || ".join(fields) + ')'
        where += f' AND INSTR({text}, ?) > 0'
        args.append(search.lower())
    with db_conn() as c:
        if db_type() != 'mariadb' and (search or sort in ('title', 'close_reason')):
            # SQLite's built-in LOWER only handles ASCII.
            c.create_function('inc_lower', 1, str.lower)
        login, subscriber = login.strip(), subscriber.strip()
        prefix, source, columns = '', 'incidents', 'incidents.*'
        if login or subscriber:
            prefix, values = _login_hits(c, login, subscriber)
            source += ''' JOIN (SELECT iid, MIN(hit_value) AS login_recovered
                          FROM hits GROUP BY iid) AS login_hits ON login_hits.iid=incidents.id'''
            columns += ', login_hits.login_recovered'
            args = [*values, *args]
        total = fetchone(c, f'{prefix}SELECT COUNT(*) AS n FROM {source} WHERE {where}', tuple(args))['n']
        page = min(page, max(1, (total + per_page - 1) // per_page))
        rows = fetchall(c, f'{prefix}SELECT {columns} FROM {source} WHERE {where} '
                        f'ORDER BY {ordering} LIMIT ? OFFSET ?',
                        (*args, per_page, (page - 1) * per_page))
        if rows and (login or subscriber):
            _subscriber_summaries(c, rows, login, subscriber)
    return {'incidents': [_row(r) for r in rows], 'total': total, 'page': page, 'per_page': per_page}


def list_incidents(archive: bool = False, limit: int = 200, date_from='', date_to='', **kwargs) -> list[dict]:
    if limit <= 0:
        return []
    return incident_page(archive, per_page=limit, date_from=date_from, date_to=date_to, **kwargs)['incidents']


def _descendants(c, iid: int) -> list[int]:
    out, level = [iid], [iid]
    while level:
        ph = ','.join('?' * len(level))
        kids = fetchall(c, f'SELECT id FROM incidents WHERE parent_id IN ({ph})', tuple(level))
        level = [k['id'] for k in kids]
        out.extend(level)
    return out


SESSION_STATES = {
    'all': '1=1',
    'pending': 'recovered=0',
    'none': 'recovered=0 AND onu_up=0',
    'onu_only': 'recovered=0 AND onu_up=1 AND mixed=0',
    'start_only': 'recovered=1 AND onu_up=0',
    'both': 'recovered=1 AND onu_up=1',
    'mixed': 'mixed=1',
}


def get_incident(inc_id: int, *, pending_page: int = 0, login: str = '',
                 subscriber: str = '', session_state: str = 'all', session_page: int = 1,
                 session_per_page: int | None = None, session_search: str = '', session_port: str = '',
                 session_offset: int | None = None) -> dict | None:
    with db_conn() as c:
        r = fetchone(c, 'SELECT * FROM incidents WHERE id=?', (inc_id,))
        if not r:
            return None
        ids = _descendants(c, inc_id)
        ph = ','.join('?' * len(ids))
        alerts = fetchall(c, 'SELECT id,incident_id,am_status,alertname,starts_at,stops,labels,'
                             f'received_at FROM incident_alerts WHERE incident_id IN ({ph}) '
                             'ORDER BY id DESC LIMIT 100', tuple(ids))
        session_filter = ''
        session_args = tuple(ids)
        login, subscriber = login.strip(), subscriber.strip()
        if login or subscriber:
            predicate, values = _login_filter(c, login, subscriber)
            session_filter += ' AND ' + predicate
            session_args += values
        # Pick one row per key before filtering so a duplicate cannot appear
        # in multiple groups. Prefer missing Start, then missing ONU confirmation.
        matching = f'incident_sessions WHERE incident_id IN ({ph}) {session_filter}'
        source = f'(SELECT *, 0 AS mixed FROM {matching}) AS single_sessions'
        if len(ids) > 1:
            # As in _save_totals, each Stop must have confirmation. Different
            # Stops may have different signals with neither common to all.
            grouped = (f'SELECT {_SESSION_PICK} AS sid '
                       ', CASE WHEN MIN(recovered)=0 AND MIN(onu_up)=0 AND MIN(recovered+onu_up)>0 '
                       f'THEN 1 ELSE 0 END AS mixed FROM {matching} GROUP BY skey')
            source = f'incident_sessions JOIN ({grouped}) AS selected ON id=sid'
        # Narrow the displayed rows only after deduplication. Keep the port
        # selector available even when no rows match the other filters.
        ports = fetchall(c, f"SELECT DISTINCT port FROM {source} WHERE port<>'' ORDER BY port", session_args)
        session_search, session_port = session_search.strip(), session_port.strip()
        predicates = []
        if session_port:
            predicates.append('port=?')
            session_args += (session_port,)
        if session_search:
            needle = session_search
            clock = re.fullmatch(r'(?:(\d{4}-\d\d-\d\d) )?(\d\d:\d\d(?::\d\d)?)', needle)
            if clock and session_offset is not None:
                try:
                    local = _date_bound(clock[1] or r['started_at'][:10], clock[2], session_offset)
                    needle = (local if clock[1] else local[11:])[:len(needle)]
                except (ValueError, OverflowError, OSError):
                    pass
            predicate, values = _login_filter(c, '', session_search, time_search=needle)
            predicates.append(predicate)
            session_args += values
        if predicates:
            source = f"(SELECT * FROM {source} WHERE {' AND '.join(predicates)}) AS filtered_sessions"
        totals = ', '.join(f'COUNT(CASE WHEN {condition} THEN 1 END) AS n_{key}'
                           for key, condition in SESSION_STATES.items())
        counts = fetchone(c, f'SELECT {totals} FROM {source}', session_args)
        counts = {key: counts['n_' + key] for key in SESSION_STATES}
        if pending_page:
            session_state, session_page = 'pending', pending_page
        limit = 100 if session_state == 'pending' else 1000
        if session_per_page is not None and not pending_page:
            limit = max(1, min(session_per_page, limit))
        count = counts[session_state]
        session_page = max(1, min(session_page, (count + limit - 1) // limit))
        offset = (session_page - 1) * limit
        sessions = fetchall(c, 'SELECT incident_id,skey,login,mac,onu,port,cause,stopped_at,started_at,'
                            f'recovered,onu_up,onu_up_at,mixed FROM {source} WHERE {SESSION_STATES[session_state]} '
                            'ORDER BY recovered, onu_up, stopped_at, id LIMIT ? OFFSET ?', (*session_args, limit, offset))
        logs = fetchall(c, f'SELECT incident_id,ts,host,msg FROM incident_logs '
                           f'WHERE incident_id IN ({ph}) ORDER BY ts DESC LIMIT 300', tuple(ids))
        kids = fetchall(c, 'SELECT * FROM incidents WHERE parent_id=? ORDER BY id', (inc_id,))
    d = _row(r)
    if login or subscriber:
        d['session_login'] = login or subscriber
    d.update(session_state=session_state, session_counts=counts, session_page=session_page, session_per_page=limit)
    d.update(session_search=session_search, session_port=session_port, session_ports=[p['port'] for p in ports])
    if session_state == 'pending':
        d.update(pending_page=session_page, pending_total=count, pending_per_page=limit)
    for session in sessions:
        _add_utc(session, 'stopped_at', 'started_at', 'onu_up_at')
    for line in logs:
        _add_utc(line, 'ts')
    d.update(alerts=alerts, sessions=sessions, logs=logs, children=[_row(k) for k in kids])
    d['title'] = _title(r)
    return d


def _add_utc(row: dict, *fields: str) -> None:
    """Keep local API values for existing clients and supply instants to the browser."""
    from incident_vlogs import to_utc_iso
    for key in fields:
        if row.get(key):
            try:
                row[key + '_utc'] = to_utc_iso(row[key])
            except (TypeError, ValueError, OverflowError, OSError):
                continue


def _row(r: dict) -> dict:
    d = dict(r)
    d['pending'] = max(0, d['sessions_total'] - d['sessions_recovered']) if d['sessions_total'] else None
    d['affected_ports'] = json.loads(d.get('affected_ports') or '[]')
    d['cause'] = json.loads(d['cause_json']) if d.get('cause_json') else None
    d['terminate'] = json.loads(d['term_json']).get('terminate') if d.get('term_json') else None
    d['rca'] = json.loads(d['rca_json']) if d.get('rca_json') else None
    _add_utc(d, 'started_at', 'closed_at')
    for line in ((d['rca'] or {}).get('evidence') or {}).get('syslog') or []:
        _add_utc(line, 'ts')
    d['title'] = _title(r)
    for k in ('cause_json', 'term_json', 'rca_json'):
        d.pop(k, None)
    return d


def close_incident(inc_id: int, user: str, reason: str = '') -> bool:
    reason_clean = str(reason or '').strip()[:500]
    if not reason_clean:
        return False
    def _close_tx(c):
        inc = fetchone(c, 'SELECT status, parent_id FROM incidents WHERE id=?', (inc_id,))
        if not inc or inc['status'] not in DEDUP:
            return None
        execute(c, "UPDATE incidents SET status='closed', needs_attention=0, closed_at=?, closed_by=?, "
                   "close_reason=? WHERE id=?", (_now(), user, reason_clean, inc_id))
        _close_children(c, inc_id, 'closed', user, reason_clean)
        return inc
    inc = _run_tx(_close_tx)
    if not inc:
        return False
    if inc['parent_id']:
        _refresh_master(inc['parent_id'])
    _emit('incident_closed', {'id': inc_id})
    return True


class IncidentRefreshError(RuntimeError):
    """Failure before committing a complete RADIUS snapshot."""


def _replace_sessions(cn, inc, events):
    from db import executemany
    iid = inc['id']
    latest, starts, stopped_ids, has_history = events
    old = {r['skey']: r for r in fetchall(cn, 'SELECT * FROM incident_sessions WHERE incident_id=?', (iid,))}
    if not has_history and old:
        raise IncidentRefreshError(f'В VictoriaLogs нет истории Stop для аварии #{iid}. Данные не изменены.')
    rows, causes = [], {}
    for key, stop in sorted(latest.items()):
        row = dict(stop, skey=key, stopped_at=stop['ts'])
        ts = _matching_start(row, starts.get(key, []), stop, stopped_ids)
        # A current SNMP poll cannot reconstruct an archived outage.
        prev = old.get(key)
        if (not prev or prev['stopped_at'] != stop['ts'] or not _same_line(prev, stop)
                or prev['onu'] != stop['onu'] or prev['port'] != stop['port']):
            prev = {}
        elif prev['onu_up'] and (prev['onu_up_at'] < stop['ts']
                                or (inc['closed_at'] and prev['onu_up_at'] > inc['closed_at'])):
            prev = {}
        cause = stop['cause'][:64]
        if cause or inc['scope'] == 'switch':
            causes[cause or '—'] = causes.get(cause or '—', 0) + 1
        rows.append((iid, key, stop['login'][:128], stop['mac'][:32], stop['onu'][:64], stop['port'][:64],
                     cause, stop['ts'], stop.get('sn', '')[:32], int(bool(ts)), ts,
                     prev.get('onu_down', 0), prev.get('onu_up', 0), prev.get('onu_up_at', '')))
    execute(cn, 'DELETE FROM incident_sessions WHERE incident_id=?', (iid,))
    if rows:
        executemany(cn, 'INSERT INTO incident_sessions (incident_id,skey,login,mac,onu,port,cause,stopped_at,'
                        'sn,recovered,started_at,onu_down,onu_up,onu_up_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)', rows)
    execute(cn, 'UPDATE incidents SET term_json=? WHERE id=?',
            (json.dumps({'terminate': causes}, ensure_ascii=False), iid))


def _refresh_snapshot(cn, iid, *, lock=False):
    ids = _descendants(cn, iid)
    ph = ','.join('?' * len(ids))
    suffix = ' FOR UPDATE' if lock and db_type() == 'mariadb' else ''
    nodes = fetchall(cn, f'SELECT id,parent_id,scope,olt,port,started_at,closed_at,status,last_signal_at '
                         f'FROM incidents WHERE id IN ({ph}) ORDER BY id' + suffix, tuple(ids))
    sessions = fetchall(cn, f'SELECT id,stopped_at,started_at,recovered,onu_down,onu_up,onu_up_at FROM incident_sessions '
                            f'WHERE incident_id IN ({ph}) ORDER BY id' + suffix, tuple(ids))
    return ids, {n['id']: n for n in nodes}, sessions


def refresh_incident(inc_id: int) -> bool:
    """Read the entire tree first. Replace session rows and counts in one transaction."""
    import incident_vlogs as vl
    from olt_driver import get_olt_config
    with db_conn() as c:
        snapshot = _refresh_snapshot(c, inc_id)
    ids, nodes, _ = snapshot
    if inc_id not in nodes:
        return False
    settings = cfg()
    if not vl.enabled(settings):
        if nodes[inc_id]['status'] in _ARCHIVED:
            raise IncidentRefreshError('Для пересчёта архива настройте VictoriaLogs. Данные не изменены.')
        for iid in reversed(ids):
            if nodes[iid]['status'] in DEDUP:
                _safe(enrich)(iid, True)
                _safe(check_recovery)(iid)
        return True

    events, configs = {}, {}
    try:
        for iid, node in nodes.items():
            if node['scope'] == 'rca':
                continue
            try:
                ocfg = None if node['scope'] == 'switch' else get_olt_config(node['olt'])
            except ValueError:
                ocfg = None
            configs[iid] = ocfg
            events[iid] = _radius_events(node, settings, ocfg, complete=True)
    except Exception as exc:
        log.warning('incident #%s: RADIUS refresh failed: %s', inc_id, exc)
        raise IncidentRefreshError('Не удалось получить все события VictoriaLogs. Данные не изменены.') from exc

    def _tx(cn):
        if _refresh_snapshot(cn, inc_id, lock=True) != snapshot:
            raise IncidentRefreshError('Данные аварии изменились во время сверки. Повторите обновление.')
        for iid in reversed(ids):
            if iid in events:
                _replace_sessions(cn, nodes[iid], events[iid])
            _save_totals(cn, iid)
        parent = nodes[inc_id]['parent_id']
        while parent:
            _save_totals(cn, parent)
            parent = fetchone(cn, 'SELECT parent_id FROM incidents WHERE id=?', (parent,))['parent_id']
    _run_tx(_tx)

    for iid in reversed(ids):
        node = nodes[iid]
        if node['status'] in DEDUP:
            if node['scope'] == 'rca':
                _rollup(iid)
                continue
            _safe(enrich)(iid, True, load_stops=False)
            if configs[iid]:
                _safe(_check_onu)(iid, node['olt'], configs[iid])
            pct = _run_tx(lambda cn: _save_totals(cn, iid))
            if pct < 0 and node['scope'] == 'switch' and _all_resolved(iid):
                pct = 100
            _apply_recovery_status(iid, pct, check_onus=True)
            if node['parent_id']:
                _rollup(node['parent_id'])
        _emit_update(iid)
    return True
