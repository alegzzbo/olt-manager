"""Клиент VictoriaLogs (LogsQL) для аварий: Radius Stop/Start и Syslog."""
from __future__ import annotations

import datetime
import json
import logging
import re

log = logging.getLogger(__name__)
_RE_ONU = re.compile(r'gpon-onu_(\d+/\d+/\d+):(\d+)')
_RE_PORT_PATH = re.compile(r'(\d+/\d+/\d+)')
_RE_FRAC = re.compile(r'(\.\d{1,6})\d*(Z|[+-]\d\d:\d\d)$')
_FMT = '%Y-%m-%d %H:%M:%S'
_QUERY_LIMIT = 5000


def to_utc_iso(local_str: str) -> str:
    dt = datetime.datetime.strptime(local_str, _FMT).astimezone(datetime.timezone.utc)
    return dt.strftime('%Y-%m-%dT%H:%M:%SZ')


def _event_time(ts: str) -> datetime.datetime | None:
    if not isinstance(ts, str):
        return None
    ts = _RE_FRAC.sub(r'\1\2', ts or '').replace('Z', '+00:00')
    try:
        return datetime.datetime.fromisoformat(ts).astimezone(datetime.timezone.utc)
    except (ValueError, OverflowError, OSError):
        return None


def to_local(ts: str) -> str:
    dt = _event_time(ts)
    return dt.astimezone().strftime(_FMT) if dt else ''


def q(s: str) -> str:
    """Строка/имя поля в кавычках LogsQL."""
    return json.dumps(s, ensure_ascii=False)


def _first_nonempty(rec: dict, *keys: str | None) -> str:
    for k in keys:
        if not k:
            continue
        val = rec.get(k)
        if val is not None:
            s = str(val).strip()
            if s:
                return s
    return ''


def enabled(cfg: dict) -> bool:
    url = (cfg.get('vlogs_url') or '').strip().lower()
    return url.startswith(('http://', 'https://'))


def run_query(cfg: dict, query: str, start: str, end: str, limit: int = _QUERY_LIMIT) -> list[dict]:
    import requests
    from urlguard import validate_url
    url = (cfg.get('vlogs_url') or '').strip().rstrip('/')
    if not url.lower().startswith(('http://', 'https://')):
        raise ValueError('VictoriaLogs URL must start with http:// or https://')
    validate_url(url)
    user = (cfg.get('vlogs_user') or '').strip()
    auth = (user, cfg.get('vlogs_password', '') or '') if user else None
    timeout = max(1, int(cfg.get('vlogs_timeout') or 20))
    r = requests.post(url + '/select/logsql/query',
                      data={'query': query, 'start': to_utc_iso(start), 'end': to_utc_iso(end),
                            'limit': limit},
                      auth=auth, timeout=timeout, allow_redirects=False)
    if 300 <= r.status_code < 400:
        raise ValueError(f'VictoriaLogs: redirect ({r.status_code}) blocked')
    r.raise_for_status()
    out = []
    for line in r.text.splitlines():
        if line.strip():
            row = json.loads(line)
            if not isinstance(row, dict):
                raise ValueError('Некорректная запись VictoriaLogs')
            out.append(row)
    return out


# ─── Radius ──────────────────────────────────────────────────────────────────

def _port_candidates(port: str, iface: bool) -> list[str]:
    raw_p = (port or '').strip()
    if not raw_p:
        return []
    candidates: list[str] = []
    if not iface:
        m = _RE_PORT_PATH.search(raw_p)
        if m:
            candidates.append(m.group(1))
    if raw_p not in candidates:
        candidates.append(raw_p)
    return candidates


def radius_query(cfg: dict, names: list[str], port: str, status_value: str,
                 iface: bool = False) -> str:
    """
    Построить LogsQL-фильтр для RADIUS accounting.

    Поддерживает две схемы:
    1) Основную (docs/victorialogs-guide.md): отдельные поля
       status / circuit_node / circuit_port (+ фильтр log_source:radius_accounting).
    2) Legacy (если vl_f_node пуст): единая строка Agent-Circuit-Id по regex.
    """
    parts = []
    if cfg.get('vl_radius_filter'):
        parts.append(cfg['vl_radius_filter'])
    status_field = (cfg.get('vl_f_status') or 'status').strip()
    parts.append(f'{q(status_field)}:={q(status_value)}')

    clean_names = [n for n in names if n]
    node_field = (cfg.get('vl_f_node') or '').strip()
    port_field = (cfg.get('vl_f_port') or '').strip()

    if node_field:
        if clean_names:
            alt = '|'.join(re.escape(n) for n in clean_names)
            rx = f'(?i)^({alt})$'
            parts.append(f'{q(node_field)}:~{q(rx)}')
        if port and port_field:
            candidates = _port_candidates(port, iface)
            if len(candidates) == 1:
                parts.append(f'{q(port_field)}:={q(candidates[0])}')
            elif candidates:
                parts.append(f'{q(port_field)}:in({",".join(q(p) for p in candidates)})')
    else:
        alt = '|'.join(re.escape(n) for n in clean_names)
        rx = f'(?i)({alt})'
        if iface:
            if port:
                rx += f'.*{re.escape(port)}'
        else:
            m = _RE_PORT_PATH.search(port or '')
            if m:
                rx += f'.*gpon-onu_{m.group(1)}:'
        circuit_field = (cfg.get('vl_f_circuit') or 'Agent-Circuit-Id').strip()
        parts.append(f'{q(circuit_field)}:~{q(rx)}')
    return ' '.join(parts)


def parse_session(cfg: dict, rec: dict, *, event_time: datetime.datetime | None = None) -> dict | None:
    login = _first_nonempty(rec, cfg.get('vl_f_login'), 'radius_user', 'User-Name')
    mac = _first_nonempty(rec, cfg.get('vl_f_mac'), 'client_mac', 'Calling-Station-Id').lower()
    key = (login or mac).lower()
    if not key:
        return None

    circuit = _first_nonempty(rec, cfg.get('vl_f_circuit'), 'Agent-Circuit-Id')
    c_port = _first_nonempty(rec, cfg.get('vl_f_port'), 'circuit_port')
    c_llid = _first_nonempty(rec, cfg.get('vl_f_llid'), 'circuit_llid')
    cause = _first_nonempty(rec, cfg.get('vl_f_cause'), 'terminate_cause', 'Acct-Terminate-Cause')

    onu, norm_port = '', ''
    m = _RE_ONU.search(circuit)
    if m:
        onu = f'gpon-onu_{m.group(1)}:{m.group(2)}'
        norm_port = f'gpon-olt_{m.group(1)}'
    elif c_llid and (m_llid := _RE_ONU.search(c_llid)):
        onu = f'gpon-onu_{m_llid.group(1)}:{m_llid.group(2)}'
        norm_port = f'gpon-olt_{m_llid.group(1)}'
    elif m_port := _RE_PORT_PATH.search(c_port):
        base = m_port.group(1)
        norm_port = f'gpon-olt_{base}'
        onu = f'gpon-onu_{base}:{c_llid}' if c_llid else c_port
    elif c_port:
        norm_port = c_port
        onu = f'{c_port}:{c_llid}' if c_llid else c_port
    else:
        onu = (circuit or c_llid)[:64]

    return {
        'skey': key,
        'login': login,
        'mac': mac,
        'sn': _first_nonempty(rec, 'circuit_device_id').upper(),
        'onu': onu,
        'port': norm_port,
        'cause': cause,
        'sid': _first_nonempty(rec, 'session_id', 'Acct-Session-Id'),
        'ts': event_time.astimezone().strftime(_FMT) if event_time else to_local(rec.get('_time', '')),
    }


def _radius_records(cfg: dict, query: str, start: str, end: str):
    """Split saturated intervals before using the result to replace stored sessions."""
    records = run_query(cfg, query, start, end)
    if len(records) < _QUERY_LIMIT:
        yield from records
        return
    left = datetime.datetime.strptime(start, _FMT)
    right = datetime.datetime.strptime(end, _FMT)
    seconds = int((right - left).total_seconds())
    if seconds < 2:
        raise ValueError('Достигнут лимит VictoriaLogs за одну секунду')
    mid = (left + datetime.timedelta(seconds=seconds // 2)).strftime(_FMT)
    # A boundary event may be returned twice. Reconciliation is by key and timestamp.
    yield from _radius_records(cfg, query, start, mid)
    yield from _radius_records(cfg, query, mid, end)


def fetch_sessions(cfg: dict, names: list[str], port: str, kind: str,
                   start: str, end: str, iface: bool = False, *, all_events: bool = False,
                   complete: bool = False) -> list[dict]:
    """По умолчанию последнее событие на ключ. Для сверки нужны все события по времени."""
    val = cfg['vl_stop_value'] if kind == 'stop' else cfg['vl_start_value']
    query = radius_query(cfg, names, port, val, iface)
    recs = _radius_records(cfg, query, start, end)
    events = []
    for rec in recs:
        dt = _event_time(rec.get('_time'))
        if dt is None:
            if complete:
                raise ValueError('В записи RADIUS отсутствует корректное время')
            continue
        session = parse_session(cfg, rec, event_time=dt)
        if session:
            events.append((dt, session))
    events.sort(key=lambda pair: pair[0])
    if all_events:
        return [s for _, s in events]
    return list({s['skey']: s for _, s in events}.values())


def fetch_stop_ids(cfg: dict, names: list[str], port: str, start: str, end: str,
                   iface: bool = False) -> set[tuple[str, str]]:
    """Все (ключ, session_id) с Stop в окне, без дедупликации по абоненту."""
    query = radius_query(cfg, names, port, cfg['vl_stop_value'], iface)
    parsed = (parse_session(cfg, r) for r in run_query(cfg, query, start, end))
    return {(s['skey'], s['sid']) for s in parsed if s and s['sid']}


# ─── Syslog / Equipment ──────────────────────────────────────────────────────

def syslog_query(cfg: dict, hosts: list[str], regex: str | None = None) -> str:
    parts = []
    if cfg.get('vl_syslog_filter'):
        parts.append(cfg['vl_syslog_filter'])
    host_field = (cfg.get('vl_f_host') or 'host').strip()
    clean_hosts = [h for h in hosts if h]
    if clean_hosts:
        in_list = ','.join(q(h) for h in clean_hosts)
        if host_field == 'host':
            parts.append(f'({q(host_field)}:in({in_list}) OR "olt":in({in_list}))')
        else:
            parts.append(f'{q(host_field)}:in({in_list})')
    rx = regex or cfg['vl_syslog_re']
    if regex is None and cfg.get('vl_syslog_filter', '').strip() == 'log_source:network_equipment':
        parts.append(f'(_msg:~{q("(?i)" + rx)} OR "gpon_status":="alarm")')
    else:
        parts.append(f'_msg:~{q("(?i)" + rx)}')
    return ' '.join(parts)


def fetch_syslog(cfg: dict, hosts: list[str], start: str, end: str,
                 limit: int = 300, regex: str | None = None) -> list[dict]:
    recs = run_query(cfg, syslog_query(cfg, hosts, regex), start, end, limit)
    host_field = (cfg.get('vl_f_host') or 'host').strip()
    out = []
    for r in recs:
        msg = (r.get('_msg') or '').strip()
        if not msg and (r.get('gpon_status') or r.get('gpon_key')):
            msg = ' '.join(x for x in (
                str(r.get('gpon_status') or '').strip(),
                str(r.get('gpon_port') or '').strip(),
                str(r.get('gpon_key') or '').strip(),
            ) if x)
        host = _first_nonempty(r, host_field, 'host', 'olt')
        out.append({'ts': to_local(r.get('_time', '')), 'host': host, 'msg': msg[:500]})
    return sorted(out, key=lambda x: x['ts'], reverse=True)
