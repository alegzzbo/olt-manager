"""Клиент VictoriaLogs (LogsQL) для аварий: Radius Stop/Start и Syslog."""
from __future__ import annotations

import datetime
import json
import logging
import re

log = logging.getLogger(__name__)
_RE_ONU = re.compile(r'gpon-onu_(\d+/\d+/\d+):(\d+)')
_RE_FRAC = re.compile(r'(\.\d{1,6})\d*(Z|[+-]\d\d:\d\d)$')
_FMT = '%Y-%m-%d %H:%M:%S'


def to_utc_iso(local_str: str) -> str:
    dt = datetime.datetime.strptime(local_str, _FMT).astimezone(datetime.timezone.utc)
    return dt.strftime('%Y-%m-%dT%H:%M:%SZ')


def to_local(ts: str) -> str:
    ts = _RE_FRAC.sub(r'\1\2', ts or '').replace('Z', '+00:00')
    try:
        return datetime.datetime.fromisoformat(ts).astimezone().strftime(_FMT)
    except ValueError:
        return ''


def q(s: str) -> str:
    """Строка/имя поля в кавычках LogsQL."""
    return json.dumps(s, ensure_ascii=False)


def enabled(cfg: dict) -> bool:
    return bool(cfg.get('vlogs_url'))


def run_query(cfg: dict, query: str, start: str, end: str, limit: int = 5000) -> list[dict]:
    import requests
    auth = (cfg['vlogs_user'], cfg.get('vlogs_password', '')) if cfg.get('vlogs_user') else None
    r = requests.post(cfg['vlogs_url'].rstrip('/') + '/select/logsql/query',
                      data={'query': query, 'start': to_utc_iso(start), 'end': to_utc_iso(end),
                            'limit': limit},
                      auth=auth, timeout=cfg.get('vlogs_timeout', 20))
    r.raise_for_status()
    out = []
    for line in r.text.splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except ValueError:
                pass
    return out


# ─── Radius ──────────────────────────────────────────────────────────────────

def radius_query(cfg: dict, names: list[str], port: str, status_value: str,
                 iface: bool = False) -> str:
    """
    Пример результата (port='gpon-olt_1/5/3'):
      "Acct-Status-Type":="Stop" "Agent-Circuit-Id":~"(?i)(OLT\\ CORE1|CORE1).*gpon-onu_1/5/3:"
    Circuit ID на BRAS содержит алиас OLT и gpon-onu_X/X/X:N (см. README).
    """
    parts = []
    if cfg.get('vl_radius_filter'):
        parts.append(cfg['vl_radius_filter'])
    parts.append(f'{q(cfg["vl_f_status"])}:={q(status_value)}')
    alt = '|'.join(re.escape(n) for n in names if n)
    rx = f'(?i)({alt})'
    if iface:                       # FTTH: коммутатор + интерфейс (Gi0/1 и т.п.)
        if port:
            rx += f'.*{re.escape(port)}'
    else:
        m = re.search(r'(\d+/\d+/\d+)', port or '')
        if m:
            rx += f'.*gpon-onu_{m.group(1)}:'
    parts.append(f'{q(cfg["vl_f_circuit"])}:~{q(rx)}')
    return ' '.join(parts)


def parse_session(cfg: dict, rec: dict) -> dict | None:
    login = (rec.get(cfg['vl_f_login']) or '').strip()
    mac = (rec.get(cfg['vl_f_mac']) or '').strip().lower()
    key = (login or mac).lower()
    if not key:
        return None
    circuit = rec.get(cfg['vl_f_circuit']) or ''
    m = _RE_ONU.search(circuit)
    return {'skey': key, 'login': login, 'mac': mac,
            'onu': f'gpon-onu_{m.group(1)}:{m.group(2)}' if m else circuit[:64],   # FTTH: circuit как есть
            'port': f'gpon-olt_{m.group(1)}' if m else '',
            'cause': rec.get(cfg['vl_f_cause']) or '',
            'ts': to_local(rec.get('_time', ''))}


def fetch_sessions(cfg: dict, names: list[str], port: str, kind: str,
                   start: str, end: str, iface: bool = False) -> list[dict]:
    """kind: 'stop' | 'start'. Возвращает уникальные сессии (первое событие на ключ)."""
    val = cfg['vl_stop_value'] if kind == 'stop' else cfg['vl_start_value']
    recs = run_query(cfg, radius_query(cfg, names, port, val, iface), start, end)
    seen: dict = {}
    for r in sorted(recs, key=lambda r: r.get('_time', '')):
        s = parse_session(cfg, r)
        if s and s['skey'] not in seen:
            seen[s['skey']] = s
        elif s and kind == 'start':
            seen[s['skey']] = s       # для Start берём самый поздний
    return list(seen.values())


# ─── Syslog ──────────────────────────────────────────────────────────────────

def syslog_query(cfg: dict, hosts: list[str], regex: str | None = None) -> str:
    parts = []
    if cfg.get('vl_syslog_filter'):
        parts.append(cfg['vl_syslog_filter'])
    parts.append(f'{q(cfg["vl_f_host"])}:in({",".join(q(h) for h in hosts if h)})')
    parts.append(f'_msg:~{q("(?i)" + (regex or cfg["vl_syslog_re"]))}')
    return ' '.join(parts)


def fetch_syslog(cfg: dict, hosts: list[str], start: str, end: str,
                 limit: int = 300, regex: str | None = None) -> list[dict]:
    recs = run_query(cfg, syslog_query(cfg, hosts, regex), start, end, limit)
    out = [{'ts': to_local(r.get('_time', '')), 'host': r.get(cfg['vl_f_host'], ''),
            'msg': (r.get('_msg') or '')[:500]} for r in recs]
    return sorted(out, key=lambda x: x['ts'], reverse=True)
