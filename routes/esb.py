"""
ESB (External Service Bus) integration.
Provides search by login and SN through external billing/CRM API.
"""
import logging
import urllib.request
import urllib.error
import urllib.parse
import json

from urlguard import safe_urlopen

from flask import Blueprint, jsonify, request
from auth import login_required, admin_required

log = logging.getLogger(__name__)

esb_bp = Blueprint('esb', __name__, url_prefix='/api/esb')

CACHE_TTL  = 86400  # seconds (24h)
NEG_TTL    = 300    # seconds: remember "not found" so repeats don't hit ESB (2-4 HTTP calls)
MEM_TTL    = 600    # seconds: in-process cache in front of the DB

import time as _time
import threading as _threading
from timeutil import utcnow
_mem: dict = {}
_mem_epoch: int | None = None
_mem_lock = _threading.Lock()


def _sync_esb_epoch() -> None:
    """Drop in-process ESB cache if another worker flushed or changed ESB config."""
    global _mem_epoch
    from cluster_state import get_epoch
    remote = get_epoch('esb')
    if remote is not None and remote != _mem_epoch:
        with _mem_lock:
            _mem.clear()
            _mem_epoch = remote


def _mem_get(kind: str, key: str):
    _sync_esb_epoch()
    with _mem_lock:
        e = _mem.get((kind, key))
    if e and e[0] > _time.monotonic():
        return e[1]
    return None


def _mem_set(kind: str, key: str, val, ttl: float = MEM_TTL) -> None:
    _sync_esb_epoch()
    with _mem_lock:
        if len(_mem) > 5000:
            _mem.clear()
        _mem[(kind, key)] = (_time.monotonic() + ttl, val)


def _mem_drop(key: str) -> None:
    with _mem_lock:
        for k in [k for k in _mem if k[1] == key]:
            del _mem[k]


# ─── Cache helpers ────────────────────────────────────────────────────────────

def _cache_get(q: str) -> dict | None:
    """Look up by login or SN — one row, two indexed columns."""
    try:
        from db import db_conn, fetchone
        import datetime
        key = q.strip().lower()
        m = _mem_get('one', key)
        if m is not None:
            return m
        with db_conn() as conn:
            row = fetchone(conn,
                           'SELECT result_json, cached_at FROM esb_cache WHERE login=? OR sn=?',
                           (key, key))
        if not row:
            return None
        cached_at = (row['cached_at'] if isinstance(row['cached_at'], datetime.datetime) else datetime.datetime.fromisoformat(row['cached_at']))
        if (utcnow() - cached_at).total_seconds() > CACHE_TTL:
            return None
        res = json.loads(row['result_json'])
        _mem_set('one', key, res)
        return res
    except Exception as e:
        log.debug(f'ESB cache_get: {e}')
        return None


_schema_ok = False


def _ensure_cache_schema(conn) -> None:
    """Drop and recreate esb_cache if schema is outdated (SQLite only).

    On MariaDB the schema is already managed by db.migrate_db()/init_db(),
    and `PRAGMA table_info(...)` plus a bare `conn.execute(...)` are SQLite-only
    (a pymysql connection has no .execute() method at all — it raises
    AttributeError), so this used to hard-fail on every cache write under
    MariaDB. Just trust the central schema management there instead.
    """
    global _schema_ok
    from db import db_type
    if db_type() == 'mariadb' or _schema_ok:
        return
    _schema_ok = True
    cols = {r[1] for r in conn.execute('PRAGMA table_info(esb_cache)')}
    if cols and 'login' not in cols:
        conn.execute('DROP TABLE esb_cache')
        log.info('ESB: dropped old esb_cache, recreating')
    conn.execute('''CREATE TABLE IF NOT EXISTS esb_cache (
        login       TEXT PRIMARY KEY,
        sn          TEXT,
        result_json TEXT NOT NULL,
        cached_at   TEXT NOT NULL
    )''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_esb_cache_sn ON esb_cache(sn)')


def _cache_set(result: dict) -> None:
    """Store one row keyed by login (PRIMARY KEY); sn indexed separately."""
    try:
        from db import db_conn, execute
        login = (result.get('User_Name') or '').strip().lower()
        sn    = (result.get('onusn') or '').strip().lower()
        if not login and not sn:
            return
        key = login or sn
        now = utcnow().isoformat(sep=' ', timespec='seconds')
        for k in {login, sn}:
            if k:
                _mem_set('one', k, result)
        with db_conn() as conn:
            _ensure_cache_schema(conn)
            # REPLACE INTO works on both SQLite and MariaDB (unlike SQLite's
            # "INSERT OR REPLACE" spelling, which MariaDB doesn't understand).
            execute(conn,
                'REPLACE INTO esb_cache (login, sn, result_json, cached_at) VALUES (?,?,?,?)',
                (key, sn or None, json.dumps(result, ensure_ascii=False), now)
            )
        log.debug(f'ESB cache_set: {key}')
    except Exception as e:
        log.warning(f'ESB cache_set error: {e}')


def _cache_list_get(q: str) -> list | None:
    """Return cached list of ESB records for a lklogin query."""
    try:
        from db import db_conn, fetchone
        import datetime
        key = q.strip().lower()
        m = _mem_get('list', key)
        if m is not None:
            return m
        with db_conn() as conn:
            row = fetchone(conn, 'SELECT list_json, cached_at FROM esb_cache_list WHERE q=?', (key,))
        if not row:
            return None
        cached_at = (row['cached_at'] if isinstance(row['cached_at'], datetime.datetime) else datetime.datetime.fromisoformat(row['cached_at']))
        if (utcnow() - cached_at).total_seconds() > CACHE_TTL:
            return None
        res = json.loads(row['list_json'])
        _mem_set('list', key, res)
        return res
    except Exception as e:
        log.debug(f'ESB cache_list_get: {e}')
        return None


def _cache_list_set(q: str, results: list) -> None:
    """Store list of ESB records under lklogin key."""
    try:
        from db import db_conn, execute
        key = q.strip().lower()
        now = utcnow().isoformat(sep=' ', timespec='seconds')
        _mem_set('list', key, results)
        with db_conn() as conn:
            execute(conn,
                'REPLACE INTO esb_cache_list (q, list_json, cached_at) VALUES (?,?,?)',
                (key, json.dumps(results, ensure_ascii=False), now)
            )
    except Exception as e:
        log.warning(f'ESB cache_list_set: {e}')


def _cache_invalidate(q: str) -> None:
    """Remove entry by login or SN."""
    try:
        from db import db_conn, execute
        key = q.strip().lower()
        _mem_drop(key)
        with db_conn() as conn:
            execute(conn, 'DELETE FROM esb_cache WHERE login=? OR sn=?', (key, key))
            execute(conn, 'DELETE FROM esb_cache_list WHERE q=?', (key,))
        from cluster_state import bump_epoch
        bump_epoch('esb')
    except Exception as e:
        log.debug(f'ESB cache_invalidate: {e}')


def _get_esb_token() -> str:
    """Get ESB Bearer token from settings."""
    try:
        from db import load_settings
        tok = load_settings().get('esb', {}).get('token', '')
        if isinstance(tok, str) and tok.startswith('enc:'):
            log.warning('ESB token could not be decrypted — check OLT_ENCRYPT_KEY or re-save token in Настройки → ESB')
        return tok
    except Exception:
        return ''


# URL webhook содержит секретный токен — в исходниках не хранится.
# Задаётся в Настройки → ESB → URL или переменной окружения OLT_ESB_URL.
_ESB_DEFAULT = __import__('os').environ.get('OLT_ESB_URL', '').strip()


def _get_esb_base() -> str:
    """Get ESB base URL from settings, fallback to OLT_ESB_URL."""
    import os
    try:
        from db import load_settings
        cfg_url = load_settings().get('esb', {}).get('url', '')
    except Exception:
        cfg_url = ''
    base = (cfg_url or os.environ.get('OLT_ESB_URL', '') or _ESB_DEFAULT).strip().rstrip('/')
    if base.startswith('enc:'):
        log.warning('ESB URL could not be decrypted — check OLT_ENCRYPT_KEY or re-save URL in Настройки → ESB')
    return base


class EsbUnavailable(RuntimeError):
    """Сбой обращения к ESB (не пустой результат поиска)."""


def _esb_get(path: str, token: str, timeout: int = 10) -> list:
    """Perform ESB API GET request. Returns list (possibly empty) or raises EsbUnavailable."""
    base = _get_esb_base()
    if not base:
        log.warning('ESB base URL not configured (Настройки → ESB → URL)')
        raise EsbUnavailable('ESB URL не настроен')
    url = f'{base}{path}'
    req = urllib.request.Request(url, headers={
        'Authorization': f'Bearer {token}',
        'Accept': 'application/json',
    })
    try:
        with safe_urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if isinstance(raw, (bytes, bytearray)):
                text = raw.decode('utf-8-sig', errors='replace').strip()
            elif raw is None:
                text = ''
            else:
                text = str(raw).lstrip('\ufeff').strip()
            if not text:
                log.debug(f'ESB {path}: empty response body')
                return []
            try:
                data = json.loads(text)
            except json.JSONDecodeError as e:
                snippet = ' '.join(text.split())[:100]
                log.warning(f'ESB {url}: invalid JSON ({e}): {text[:200]}')
                raise EsbUnavailable(f'ESB вернула некорректный JSON: {snippet}') from e
            # Normalize to list of dicts
            if isinstance(data, list):
                items = [r for r in data if isinstance(r, dict)]
            elif isinstance(data, dict) and data:
                items = [data]
            else:
                items = []
            log.debug(f'ESB {path}: {len(items)} record(s)')
            return items
    except EsbUnavailable:
        raise
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors='replace')[:200]
        log.warning(f'ESB {url}: HTTP {e.code}: {body}')
        if e.code == 404:
            return []
        detail = ''
        try:
            err_json = json.loads(body)
            if isinstance(err_json, dict) and err_json.get('message'):
                detail = f': {str(err_json["message"])[:100]}'
        except Exception:
            pass
        raise EsbUnavailable(f'ESB вернула HTTP {e.code}{detail}') from e
    except Exception as e:
        log.warning(f'ESB {url}: {e}')
        raise EsbUnavailable(f'ESB недоступна: {e}') from e


def _best(items: list) -> dict | None:
    """Pick most recently updated record from ESB list."""
    if not items:
        return None
    return max(items, key=lambda x: x.get('last_update_date') or x.get('recv_date') or '')


def _fetch_login_items(login: str, token: str) -> tuple[list, str]:
    """Query ESB by lklogin first, then pppoelogin.

    If lklogin fails with an upstream HTTPError (e.g. n8n 500 Workflow execution failed),
    still try pppoelogin before failing so PPPoE logins stay searchable.
    """
    q_login = urllib.parse.quote(login.strip())
    lk_err = None
    try:
        items = _esb_get(f'/cpe?lklogin={q_login}', token) or []
        valid = [r for r in items if r.get('onusn')]
        if valid:
            return valid, 'lklogin'
    except EsbUnavailable as e:
        if not isinstance(e.__cause__, urllib.error.HTTPError):
            raise
        lk_err = e

    items = _esb_get(f'/cpe?pppoelogin={q_login}', token) or []
    valid = [r for r in items if r.get('onusn')]
    if valid:
        return valid, 'pppoelogin'
    if lk_err is not None:
        raise lk_err
    return [], 'pppoelogin'


def _search_by_login(login: str, token: str) -> dict | None:
    """Search by login (single result): try lklogin first, then pppoelogin."""
    items, stype = _fetch_login_items(login, token)
    result = _best(items)
    if result:
        result['_search_type'] = stype
        return result
    return None


def _search_by_login_all(login: str, token: str) -> list:
    """Return ALL records for a login (lklogin fallback pppoelogin)."""
    items, stype = _fetch_login_items(login, token)
    for r in items:
        r['_search_type'] = stype
    return items


def _search_by_sn(sn: str, token: str) -> dict | None:
    """Search by ONU serial number."""
    items = _esb_get(f'/loginbycpe?sn={urllib.parse.quote(sn.strip())}', token) or []
    result = _best(items)
    if result and (result.get('User_Name') or result.get('onusn')):
        result['_search_type'] = 'sn'
        return result
    return None


def _enrich_result(result: dict) -> dict:
    """
    Enrich ESB result with local data:
    - BRAS session info
    - Address book entry
    - OLT name normalization
    """
    if not result:
        return result

    sn       = result.get('onusn', '')
    olt_name = result.get('olt', '')

    # Address book
    if sn:
        try:
            from db import db_conn, fetchone
            with db_conn() as db:
                row = fetchone(db, 'SELECT login, address FROM address_book WHERE UPPER(sn)=?',
                               (sn.upper(),))
            if row:
                result['_address'] = {'login': row['login'], 'address': row['address']}
        except Exception as e:
            log.debug(f'ESB enrich address: {e}')

    # Resolve OLT real name from settings
    if olt_name:
        try:
            from olt_driver import get_olt_config
            cfg = get_olt_config(olt_name)
            result['_olt_real'] = cfg['name']
        except Exception:
            result['_olt_real'] = olt_name

    return result


@esb_bp.get('/search')
@login_required
def esb_search():
    """
    Universal search via ESB.
    Query: q=<login|sn>&type=login|sn (type auto-detected if omitted)

    - login: search by lklogin, fallback to pppoelogin, then BRAS
    - sn: search by ONU serial number
    """
    q    = request.args.get('q', '').strip()
    mode = request.args.get('type', 'auto').strip().lower()

    if not q:
        return jsonify({'error': 'q parameter required'}), 400

    token = _get_esb_token()
    if not token:
        return jsonify({'error': 'ESB token not configured (Настройки → ESB)'}), 503

    # Auto-detect mode: SN looks like 8+ hex chars or known prefixes
    import re
    if mode == 'auto':
        # SN format: exactly 4 letters (vendor prefix) + 8 hex digits = 12 chars
        # e.g. ZTEGC1025A2C, HWTCABCDEF12, GPON1A2B3C4D
        if re.match(r'^[A-Za-z]{4}[0-9A-Fa-f]{8}$', q):
            mode = 'sn'   # GPON SN: 4 letters + 8 hex
        elif re.match(r'^[0-9a-fA-F]{12}$', q):
            mode = 'sn'   # EPON MAC: 12 hex digits (no separators)
        else:
            mode = 'login'

    # Cache lookup (skip if force=1). Query-key cache first: it covers lklogin
    # queries (stored record is keyed by PPPoE User_Name, so the per-record
    # cache never matched them) and any single/multi result.
    force = request.args.get('force', '0') == '1'
    cache_key = q.lower()
    if not force:
        if _mem_get('neg', cache_key):
            return jsonify({'found': False, 'query': q, 'mode': mode, 'cached': True,
                            'hint': 'Не найдено (кэш 5 мин, нажмите «Повторить без кэша»)'})
        cached_list = _cache_list_get(cache_key)
        if cached_list:
            result = _best(cached_list)
            distinct_c = {(r.get('onusn',''), r.get('olt','')) for r in cached_list}
            is_multi_c = len(distinct_c) > 1
            return jsonify({'found': True, 'query': q, 'source': 'cache',
                            'cached': True, 'data': result,
                            'all': cached_list if is_multi_c else None,
                            'count': len(distinct_c) if is_multi_c else 1})
        cached = _cache_get(cache_key)
        if cached:
            return jsonify({'found': True, 'query': q, 'source': cached.get('_source', 'cache'),
                            'cached': True, 'data': cached})

    result = None
    source = None

    try:
        if mode == 'sn':
            result = _search_by_sn(q, token)
            source = 'sn'
            if not result:
                result = _search_by_login(q, token)
                source = 'login_fallback'
            results_all = [result] if result else []
        else:
            results_all = _search_by_login_all(q, token)
            result = _best(results_all)
            source = 'login'
    except EsbUnavailable as e:
        return jsonify({'error': str(e)}), 502

    if not result:
        _mem_set('neg', cache_key, True, NEG_TTL)
        return jsonify({'found': False, 'query': q, 'mode': mode,
                        'hint': 'В ESB нет записи по этому запросу (кэш 5 мин, «Повторить без кэша» — повторить)'})

    # Enrich all records
    for r in results_all:
        _enrich_result(r)
        r['_source'] = source

    # Cache individual records + full list (for multi-record lklogin)
    for r in results_all:
        _cache_set(r)
    _cache_list_set(cache_key, results_all)   # any mode, any size

    result = _best(results_all)

    # Only treat as multi-record if entries differ by SN or OLT
    # (same SN + same OLT = history snapshots of one subscriber, not duplicates)
    distinct = {(r.get('onusn',''), r.get('olt','')) for r in results_all}
    is_multi = len(distinct) > 1

    return jsonify({'found': True, 'query': q, 'source': source, 'cached': False,
                    'data': result,
                    'all': results_all if is_multi else None,
                    'count': len(distinct) if is_multi else 1})

import re as _re_mod

def _batch_row(mac: str, result: dict, cached: bool) -> dict:
    """Build a result row, picking account_id if it looks like 155XXXXX."""
    pppoe      = result.get('User_Name', '')
    account_id = str(result.get('account_id') or result.get('uid') or '')
    # Prefer account_id if it matches 155XXXXX (8-digit LK login)
    if _re_mod.match(r'^155\d{5}$', account_id):
        lk_login = account_id
    else:
        lk_login = ''
    olt  = result.get('_olt_real') or result.get('olt', '')
    port = result.get('port', '')
    llid = result.get('llid', '')
    return {
        'mac':      mac,
        'pppoe':    pppoe,
        'lk_login': lk_login,
        'login':    lk_login or pppoe,   # primary login for copy
        'olt':      olt,
        'port':     port,
        'llid':     llid,
        'found':    bool(pppoe or lk_login),
        'cached':   cached,
    }


@esb_bp.post('/batch')
@login_required
def esb_batch():
    """
    Batch MAC lookup. Body: {macs: ['aaaa.bbbb.cccc', ...]}
    Returns list of {mac, login, olt, port, llid, found}.
    """
    import re as _re
    macs = (request.json or {}).get('macs', [])
    if not macs:
        return jsonify({'error': 'macs required'}), 400
    if len(macs) > 500:
        return jsonify({'error': 'too many MACs (max 500)'}), 400

    token = _get_esb_token()
    if not token:
        return jsonify({'error': 'ESB token not configured'}), 503
    from concurrent.futures import ThreadPoolExecutor
    results = [None] * len(macs)
    todo = []   # (index, raw, norm) needing ESB
    for i, raw in enumerate(macs):
        raw = (raw or '').strip()
        if not raw:
            results[i] = None
            continue
        norm = raw.replace('.', '').replace(':', '').lower()
        if not _re.match(r'^[0-9a-f]{12}$', norm):
            results[i] = {'mac': raw, 'login': '', 'found': False, 'error': 'неверный формат'}
            continue
        cached = _cache_get(norm)
        if cached:
            results[i] = _batch_row(raw, cached, cached=True)
            continue
        if _mem_get('neg', norm):
            results[i] = {'mac': raw, 'login': '', 'found': False}
            continue
        todo.append((i, raw, norm))

    def _fetch(t):
        i, raw, norm = t
        try:
            result = _search_by_sn(norm, token)
        except EsbUnavailable as e:
            return i, {'mac': raw, 'login': '', 'found': False, 'error': str(e)}
        if not result:
            _mem_set('neg', norm, True, NEG_TTL)
            return i, {'mac': raw, 'login': '', 'found': False}
        result = _enrich_result(result)
        result['_source'] = 'sn'
        _cache_set(result)
        return i, _batch_row(raw, result, cached=False)

    if todo:
        with ThreadPoolExecutor(max_workers=8) as ex:
            for i, row in ex.map(_fetch, todo):
                results[i] = row
    results = [r for r in results if r is not None]
    return jsonify({'results': results, 'total': len(results),
                    'found': sum(1 for r in results if r['found'])})


@esb_bp.delete('/cache')
@admin_required
def cache_clear():
    """Clear entire ESB cache (admin action)."""
    try:
        from db import db_conn, execute
        with db_conn() as conn:
            execute(conn, 'DELETE FROM esb_cache')
            execute(conn, 'DELETE FROM esb_cache_list')
        with _mem_lock:
            _mem.clear()
            global _mem_epoch
            from cluster_state import bump_epoch
            epoch = bump_epoch('esb')
            if epoch is not None:
                _mem_epoch = epoch
        return jsonify({'deleted': True})
    except Exception:
        return jsonify({'error': 'Ошибка очистки кэша'}), 500


@esb_bp.delete('/cache/<path:q>')
@admin_required
def cache_invalidate(q: str):
    """Invalidate cache for specific query."""
    _cache_invalidate(q)
    return jsonify({'ok': True})
