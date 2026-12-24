"""Parse Telegram chat export JSON to build address book: {sn -> (login, address)}"""
import json
import logging
from os import PathLike
import re
from typing import BinaryIO
from timeutil import utcnow

log = logging.getLogger(__name__)

_SERIAL_RE = re.compile(
    r'\b(?:GP[O0]N|G[O0][O0]N|ZTEG[CcС]|ZTEC|HWTC|ZXHN)[A-Z0-9]+\b', re.I)
_LOGIN_RE  = re.compile(r'\b(?:155\d{5}|355\d{5})\b')

# Cyrillic lookalikes
_CYR_MAP = str.maketrans('СсОоВвАа', 'CcOoBbAa')

def _fix_sn(sn: str) -> str:
    """Normalize common typos in serial number."""
    s = sn.upper().translate(_CYR_MAP)
    # Prefix fixes: GOON/G0ON/G00N/GP0N → GPON
    if s[:4] in ('GOON', 'G0ON', 'G00N'):
        s = 'GPON' + s[4:]
    elif s[:4] == 'GP0N':
        s = 'GPON' + s[4:]
    # Fix O→0 in hex part (after prefix: GPON=4, ZTEGC=5, HWTC=4, ZXHN=4)
    prefixes = [('GPON', 4), ('ZTEGC', 5), ('HWTC', 4), ('ZXHN', 4)]
    for pfx, plen in prefixes:
        if s.startswith(pfx):
            s = pfx + s[plen:].replace('O', '0')
            break
    return s

_MONTHS = (
    r'января|февраля|марта|апреля|мая|июня|июля|августа|'
    r'сентября|октября|ноября|декабря'
)
_DAYS = (
    r'понедельник|вторник|среда|четверг|пятница|суббота|воскресенье|'
    r'понед|втор|сред|четв|пятн|суб|воск|вск'
)
_STOP_PATTERNS = [
    r'\bподкл\b', r'\bаб\b', r'\bна\s+счет\b', r'\bсчет\b',
    r'\bпароль\b', r'\bлогин\b', r'\butm\b', r'\bмб\b',
    r'\bап\b', r'\bмо\s+чс\b', r'\bплатная\s+точка\b',
]
_RE_PHONE = re.compile(r'(\+7|8)[\s-]?\(?\d{3}\)?[\s-]?\d{3}[\s-]?\d{2}[\s-]?\d{2}')
_RE_MONTH = re.compile(rf'\d+\s+(?:{_MONTHS})', re.I)
_RE_STOP_LIST = [re.compile(p, re.I) for p in _STOP_PATTERNS]
_RE_DAY = re.compile(rf'(?<=[\s,.\-\u2013\u2014])({_DAYS}).*$', re.I)
_RE_MARKED_DATE = re.compile(r'[\s,;]+дата(?:\s*:\s*|\s+)\d{1,2}(?:\s*[-–—]\s*\d{1,2})?\s*$', re.I)
_RE_RECONNECT = re.compile(r'\b(переоформление|переоформить|подкл|подключение)\b(?!\s+на\b).*', re.I)
_RE_SPACES = re.compile(r'\s+')
_RE_COMMAS = re.compile(r',\s*,')


def _normalize(text) -> str:
    if isinstance(text, str):
        return text
    if isinstance(text, list):
        parts = []
        for p in text:
            if isinstance(p, str):
                parts.append(p)
            elif isinstance(p, dict):
                parts.append(p.get('text', ''))
        return ''.join(parts)
    return ''


def _clean_address(text: str) -> str:
    if not text:
        return ''
    text = text.replace('""', '"')
    text = _RE_PHONE.sub('', text)
    text = _RE_MONTH.split(text, maxsplit=1)[0]
    for pat in _RE_STOP_LIST:
        text = pat.split(text, maxsplit=1)[0]
    text = _RE_DAY.sub('', text)
    # A bare number may be a house or flat number. Strip only marked dates.
    text = _RE_MARKED_DATE.sub('', text)
    text = _RE_RECONNECT.split(text, maxsplit=1)[0]
    text = _RE_SPACES.sub(' ', text)
    text = _RE_COMMAS.sub(',', text)
    return text.strip(' ,.\n-')


def _chain_lookup(old_sn: str, sn_db: dict, replacements: dict):
    """Walk replacement chain backwards to find address entry."""
    visited = set()
    sn = old_sn
    while sn not in visited:
        if sn in sn_db:
            return sn_db[sn]
        visited.add(sn)
        found = False
        for k, v in replacements.items():
            if v == sn and k not in visited:
                sn = k; found = True; break
        if not found:
            break
    return None


def _db_lookup(old_sn: str):
    """Look up SN in address book DB — fallback for incremental import."""
    try:
        from db import db_conn, fetchone
        with db_conn() as conn:
            row = fetchone(conn,
                'SELECT login, address FROM address_book WHERE sn=?',
                (old_sn,))
        if row:
            return (row.get('login') or '', row.get('address') or '')
    except Exception:
        pass
    return None


def parse_telegram(path: str | PathLike[str] | BinaryIO, since_id: int = 0) -> tuple:
    """
    Parse a Telegram JSON export from a path or an already open upload stream.
    since_id: skip new message processing for id <= since_id.
              addr_map always built for ALL messages for reply lookup.
    Returns (dict{sn: (login, address)}, max_message_id).
    """
    if isinstance(path, (str, PathLike)):
        with open(path, encoding='utf-8-sig') as f:
            data = json.load(f)
    else:
        data = json.load(path)

    messages = data.get('messages', [])
    batch_max = max((m['id'] for m in messages), default=None)
    if batch_max is None:
        max_id = since_id
    elif since_id == 0:
        max_id = batch_max
    else:
        max_id = max(since_id, batch_max)
    log.info(f'telegram_parser: {len(messages)} messages, max_id={max_id}, since_id={since_id}')

    sn_db        = {}
    replacements = {}
    addr_map     = {}
    sn_messages  = {}

    # ── Pass 1: SN + ADDRESS ─────────────────────────────────────────────────
    for msg in messages:
        mid  = msg['id']
        text = _normalize(msg.get('text', ''))

        # Build addr_map for ALL messages (needed for reply lookup)
        addr_map[mid] = text

        # since_id=0 means full import (no filter)
        # IDs can be negative in some Telegram exports
        if since_id != 0 and mid <= since_id:
            continue

        sns = [_fix_sn(s) for s in _SERIAL_RE.findall(text)]

        if len(sns) >= 2:
            for i in range(len(sns) - 1):
                replacements[sns[i]] = sns[i + 1]

        if not sns:
            continue

        reply = msg.get('reply_to_message_id')
        if not reply:
            continue

        addr = _clean_address(addr_map.get(reply, ''))
        if not addr:
            continue

        # Save ALL SNs from message (original: "ВАЖНО: сохраняем ВСЕ SN")
        for sn in sns:
            sn_messages[mid] = sn_messages.get(mid, [])
            sn_messages[mid].append((sn, addr))

    # ── После Pass 1: сохраняем все SN+адрес (логин необязателен) ───────────
    for mid, pairs in sn_messages.items():
        for sn, addr in pairs:
            sn_db[sn] = ('', addr)

    # ── Pass 2: LOGIN — обогащаем логином где есть ────────────────────────────
    for msg in messages:
        if since_id != 0 and msg['id'] <= since_id:
            continue

        text  = _normalize(msg.get('text', ''))
        m     = _LOGIN_RE.search(text)
        if not m:
            continue

        login = m.group(0)
        reply = msg.get('reply_to_message_id')
        mid   = msg['id']

        # Case 1: login message replies to SN message
        if reply in sn_messages:
            for sn, addr in sn_messages[reply]:
                sn_db[sn] = (login, addr)

        # Case 2: login + SN in same message, reply = address message
        sns_here = [_fix_sn(s) for s in _SERIAL_RE.findall(text)]
        if sns_here and reply:
            addr = _clean_address(addr_map.get(reply, ''))
            if addr:
                for sn in sns_here:
                    sn_db[sn] = (login, addr)
                    sn_messages[mid] = sn_messages.get(mid, [])
                    sn_messages[mid].append((sn, addr))

        # Case 3: replacement message without reply (2+ SNs, no reply)
        if sns_here and len(sns_here) >= 2 and not reply:
            old_sn = sns_here[0]
            entry  = (sn_db.get(old_sn)
                      or _chain_lookup(old_sn, sn_db, replacements)
                      or _db_lookup(old_sn))
            if entry:
                old_login, addr = entry
                # If no login in current message — inherit from old SN record
                eff_login = login if login else old_login
                sn_db[sns_here[-1]] = (eff_login, addr)

    # ── Resolve replacement chains ────────────────────────────────────────────
    def resolve(sn):
        visited = set()
        while sn in replacements and sn not in visited:
            visited.add(sn)
            sn = replacements[sn]
        return sn

    final_db = {}
    for sn, entry in sn_db.items():
        final_db[resolve(sn)] = entry

    log.info(f'telegram_parser: {len(final_db)} SN resolved')
    return final_db, max_id


def save_address_book(db: dict) -> int:
    if not db:
        return 0
    from db import db_conn, executemany, upsert_sql
    now = utcnow().isoformat(sep=' ', timespec='seconds')
    sql = upsert_sql('address_book', ['sn', 'login', 'address', 'updated_at'], 'sn')
    rows = ((sn, login, address, now) for sn, (login, address) in db.items())
    with db_conn() as conn:
        executemany(conn, sql, rows)
    return len(db)


def lookup_address(sn: str) -> dict:
    from db import db_conn, fetchone
    try:
        with db_conn() as conn:
            row = fetchone(conn,
                'SELECT login, address FROM address_book WHERE sn=?',
                (sn.upper(),))
        if row:
            return {'login': row['login'], 'address': row['address']}
    except Exception:
        pass
    return {}


def lookup_addresses(sns: list) -> dict:
    if not sns:
        return {}
    from db import db_conn, fetchall_in
    try:
        with db_conn() as conn:
            rows = fetchall_in(conn,
                'SELECT sn, login, address FROM address_book WHERE sn IN ({ph})',
                [s.upper() for s in sns])
        return {r['sn']: {'login': r['login'], 'address': r['address']} for r in rows}
    except Exception:
        return {}
