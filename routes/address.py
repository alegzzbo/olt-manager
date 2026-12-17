"""Address book routes — /api/address/"""
import logging
from threading import Lock

from flask import Blueprint, jsonify, request
from auth import login_required
try:
    from app import safe_error
except ImportError:
    def safe_error(e): return str(e)
from logger import audit, get_current_user
from timeutil import utcnow

log = logging.getLogger(__name__)
address_bp = Blueprint('address', __name__, url_prefix='/api/address')
_telegram_import_lock = Lock()


@address_bp.post('/import')
@login_required
def import_telegram():
    """Upload telegram.json and parse into address book (incremental or full).
    Full import (force_full=True) is admin-only."""
    from flask import session
    _role = session.get('role', '') or ''
    if not _telegram_import_lock.acquire(blocking=False):
        return jsonify({'error': 'Импорт Telegram уже выполняется'}), 409
    from cluster_state import try_dist_lock, release_dist_lock
    dist_ok, dist_token = try_dist_lock('telegram_import', ttl_sec=600)
    if not dist_ok:
        _telegram_import_lock.release()
        return jsonify({'error': 'Импорт Telegram уже выполняется'}), 409
    try:
        force_full = request.form.get('full', '') == '1'
        # Non-admins can only do incremental import
        if force_full and _role != 'admin':
            return jsonify({'error': 'Полный сброс доступен только администратору'}), 403
        if 'file' not in request.files:
            return jsonify({'error': 'file required'}), 400
        f = request.files['file']
        if not f.filename.endswith('.json'):
            return jsonify({'error': 'json file required'}), 400

        from telegram_parser import parse_telegram, save_address_book
        from db import load_settings, save_setting_key

        # Get last imported message_id
        s = load_settings()
        since_id = 0 if force_full else int(s.get('tg_last_msg_id', 0))

        db, max_id = parse_telegram(f.stream, since_id=since_id)
        count = save_address_book(db)

        # Save only tg_last_msg_id so concurrent settings/API-key edits are never overwritten
        save_setting_key('tg_last_msg_id', max_id)

        user = get_current_user()
        audit(user, 'address_import', '',
              f'count={count} since_id={since_id} max_id={max_id} full={force_full}')
        log.info(f'address import: {count} records, max_id={max_id}')
        return jsonify({'ok': True, 'count': count,
                        'since_id': since_id, 'max_id': max_id,
                        'incremental': since_id > 0})
    except Exception as e:
        log.error(f'address import error: {e}')
        return jsonify({'error': safe_error(e)}), 500
    finally:
        release_dist_lock('telegram_import', dist_token)
        _telegram_import_lock.release()


@address_bp.post('/autofix_sn')
@login_required
def autofix_sn():
    """
    Check/fix SNs by querying BRAS for given logins.
    Body: {logins: ['15512345', ...], dry_run: true/false}
    """
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        return jsonify({'error': 'Некорректный запрос'}), 400
    raw_logins = d.get('logins', [])
    if not isinstance(raw_logins, list):
        return jsonify({'error': 'logins должен быть списком'}), 400
    logins  = [str(l).strip() for l in raw_logins if str(l).strip()]
    dry_run = bool(d.get('dry_run', True))

    if not logins:
        return jsonify({'error': 'Список логинов пуст'}), 400
    if len(logins) > 500:
        return jsonify({'error': 'Слишком много логинов (максимум 500)'}), 400

    from db import db_conn, fetchall_in, executemany
    from olt_service.ownership import olt_rpc_route_enabled
    from routes.bras import enrich_session
    from db import load_settings

    use_rpc = olt_rpc_route_enabled('OLT_RPC_ROUTING')
    if use_rpc:
        from olt_rpc.adapter import OltReadOnlyRpcAdapter
        rpc = OltReadOnlyRpcAdapter()
    else:
        from connection_manager import cm

    try:
        olts_cfg = load_settings().get('olts', [])

        # Lookup current SNs in address book for these logins
        with db_conn() as conn:
            rows = fetchall_in(conn,
                'SELECT sn, login, address FROM address_book WHERE login IN ({ph})', logins)
        by_login = {r['login']: {'sn': r['sn'], 'address': r['address']} for r in rows}

        fixes  = []
        errors = []
        not_found_bras  = []
        not_found_addr  = []

        for login in logins:
            try:
                if use_rpc:
                    res = rpc.bras_search(login)
                    sessions = res.get('sessions', [])
                else:
                    sessions, _ = cm.bras_search(login)
                for s in sessions:
                    enrich_session(s, olts_cfg)
                match = next((s for s in sessions
                              if s.get('username') == login and s.get('cpe')), None)
                if not match:
                    not_found_bras.append(login)
                    continue
                cpe = match['cpe'].upper()
                rec = by_login.get(login)
                if not rec:
                    not_found_addr.append(login)
                    continue
                if cpe != rec['sn']:
                    fixes.append({
                        'old_sn':  rec['sn'],
                        'new_sn':  cpe,
                        'login':   login,
                        'address': rec['address'],
                    })
            except Exception as e:
                errors.append(f'{login}: {e}')

        if dry_run:
            return jsonify({
                'fixes': fixes, 'errors': errors,
                'not_found_bras': not_found_bras,
                'not_found_addr': not_found_addr,
                'dry_run': True,
            })

        # Apply
        now   = utcnow().isoformat(sep=' ', timespec='seconds')
        fixed = 0
        from db import upsert_sql
        with db_conn() as conn:
            try:
                executemany(conn, 'DELETE FROM address_book WHERE sn=?',
                    [(f['old_sn'],) for f in fixes if f['old_sn'] != f['new_sn']])
                executemany(conn,
                    upsert_sql('address_book', ['sn', 'login', 'address', 'updated_at'], 'sn'),
                    [(f['new_sn'], f['login'], f['address'], now) for f in fixes])
                fixed = len(fixes)
            except Exception as e:
                errors.append(str(e))

        from logger import audit, get_current_user
        audit(get_current_user(), 'addr_autofix', '', f'fixed={fixed} logins={len(logins)}')
        return jsonify({'fixed': fixed, 'errors': errors, 'dry_run': False})

    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@address_bp.post('/autofix_progress')
@login_required
def autofix_progress():
    """SSE stream for autofix_sn progress. Accepts POST to avoid logins in URL."""
    import json as _j
    from flask import Response, stream_with_context
    d = request.json or {}
    logins  = [l.strip() for l in d.get('logins', []) if str(l).strip()][:200]
    dry_run = not d.get('apply', False)
    if not logins:
        return jsonify({'error': 'logins required'}), 400

    def _sse(data):
        return 'data: ' + _j.dumps(data) + '\n\n'

    def generate():
        from connection_manager import cm
        try:
            from routes.bras import enrich_session
        except ImportError:
            from bras import enrich_session
        from db import load_settings, db_conn, fetchall_in, executemany

        olts_cfg = load_settings().get('olts', [])
        by_login = {}
        try:
            with db_conn() as conn:
                rows = fetchall_in(conn,
                    'SELECT sn,login,address FROM address_book WHERE login IN ({ph})', logins)
            by_login = {r['login']: {'sn': r['sn'], 'address': r['address']} for r in rows}
        except Exception as e:
            yield _sse({'error': str(e)})
            return

        fixes = []; errors = []; not_bras = []; not_addr = []
        total = len(logins)

        for i, login in enumerate(logins):
            try:
                sessions, _ = cm.bras_search(login)
                for s in sessions:
                    enrich_session(s, olts_cfg)
                match = next((s for s in sessions
                              if s.get('username') == login and s.get('cpe')), None)
                if not match:
                    not_bras.append(login)
                else:
                    cpe = match['cpe'].upper()
                    rec = by_login.get(login)
                    if not rec:
                        not_addr.append(login)
                    elif cpe != rec['sn']:
                        fixes.append({'old_sn': rec['sn'], 'new_sn': cpe,
                                      'login': login, 'address': rec['address']})
            except Exception as e:
                errors.append(login + ': ' + str(e))
            yield _sse({'progress': i + 1, 'total': total, 'fixes': len(fixes)})

        if not dry_run:
            now = utcnow().isoformat(sep=' ', timespec='seconds')
            fixed = 0
            from db import upsert_sql
            with db_conn() as conn:
                try:
                    executemany(conn, 'DELETE FROM address_book WHERE sn=?',
                        [(f['old_sn'],) for f in fixes if f['old_sn'] != f['new_sn']])
                    executemany(conn,
                        upsert_sql('address_book', ['sn', 'login', 'address', 'updated_at'], 'sn'),
                        [(f['new_sn'], f['login'], f['address'], now) for f in fixes])
                    fixed = len(fixes)
                except Exception as e:
                    errors.append(str(e))
            from logger import audit, get_current_user
            audit(get_current_user(), 'addr_autofix', '', 'fixed=' + str(fixed))
            yield _sse({'done': True, 'fixed': fixed, 'errors': errors,
                        'not_bras': len(not_bras), 'not_addr': len(not_addr)})
        else:
            yield _sse({'done': True, 'dry_run': True, 'fixes': fixes,
                        'errors': errors, 'not_bras': not_bras, 'not_addr': not_addr})

    return Response(stream_with_context(generate()), mimetype='text/event-stream')



@address_bp.get('/by_login')
@login_required
def by_login():
    """Lookup address book by login. ?login=15512345"""
    login = request.args.get('login', '').strip()
    if not login:
        return jsonify({'results': []})
    from db import db_conn, fetchall
    try:
        with db_conn() as conn:
            rows = fetchall(conn,
                'SELECT sn, login, address FROM address_book WHERE login=? LIMIT 10',
                (login,))
        return jsonify({'results': [
            {'sn': r['sn'], 'login': r['login'], 'address': r['address']} for r in rows
        ]})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@address_bp.post('/update')
@login_required
def update():
    """Update or add a record. Body: {sn, login, address}"""
    d = request.json or {}
    sn      = d.get('sn', '').strip().upper()
    login   = d.get('login', '').strip()
    address = d.get('address', '').strip()
    if not sn:
        return jsonify({'error': 'sn required'}), 400
    from db import db_conn, execute, upsert_sql
    now = utcnow().isoformat(sep=' ', timespec='seconds')
    try:
        with db_conn() as conn:
            execute(conn,
                upsert_sql('address_book', ['sn', 'login', 'address', 'updated_at'], 'sn'),
                (sn, login, address, now))
        from logger import audit, get_current_user
        audit(get_current_user(), 'addr_update', '', f'sn={sn}')
        return jsonify({'ok': True, 'sn': sn})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@address_bp.post('/delete')
@login_required
def delete():
    """Delete a record. Body: {sn}"""
    d = request.json or {}
    sn = d.get('sn', '').strip().upper()
    if not sn:
        return jsonify({'error': 'sn required'}), 400
    from db import db_conn, execute
    try:
        with db_conn() as conn:
            execute(conn, 'DELETE FROM address_book WHERE sn=?', (sn,))
        from logger import audit, get_current_user
        audit(get_current_user(), 'addr_delete', '', f'sn={sn}')
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@address_bp.get('/list')
@login_required
def list_records():
    """List first N records. ?limit=50"""
    try:
        limit = min(int(request.args.get('limit', 50)), 500)
    except (ValueError, TypeError):
        limit = 50
    from db import db_conn, fetchall
    try:
        with db_conn() as conn:
            rows = fetchall(conn,
                'SELECT sn, login, address FROM address_book '
                'ORDER BY updated_at DESC LIMIT ?', (limit,))
        return jsonify({'results': [
            {'sn': r['sn'], 'login': r['login'], 'address': r['address']} for r in rows
        ]})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@address_bp.post('/lookup')
@login_required
def lookup():
    """Bulk SN lookup. Body: {sns: [...]}. Returns {sn: {login, address}}."""
    d = request.json or {}
    sns = d.get('sns', [])[:500]  # max 500 SNs per request
    if not sns:
        return jsonify({})
    from telegram_parser import lookup_addresses
    return jsonify(lookup_addresses(sns))


@address_bp.get('/stats')
@login_required
def stats():
    from db import db_conn, fetchone, load_settings
    try:
        with db_conn() as conn:
            row   = fetchone(conn, 'SELECT COUNT(*) AS n FROM address_book')
            total = row['n'] if row else 0
            last  = fetchone(conn, 'SELECT MAX(updated_at) AS ts FROM address_book')
            updated = last['ts'] if last else None
        s = load_settings()
        last_msg_id = int(s.get('tg_last_msg_id', 0))
        return jsonify({'total': total, 'updated_at': updated, 'last_msg_id': last_msg_id})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@address_bp.get('/search')
@login_required
def search():
    """Search address book by SN or login or address fragment."""
    q = request.args.get('q', '').strip()
    if len(q) < 1:
        return jsonify({'results': []})
    from db import db_conn, fetchall
    try:
        with db_conn() as conn:
            terms = [t.strip() for t in q.replace(';', ',').split(',') if len(t.strip()) >= 1]
            if len(terms) > 1:
                ph   = ' OR '.join(['sn LIKE ?'] * len(terms))
                rows = fetchall(conn,
                    f'SELECT sn, login, address FROM address_book WHERE {ph} LIMIT 200',
                    [t + '%' for t in terms])
            else:
                rows = fetchall(conn,
                    'SELECT sn, login, address FROM address_book '
                    'WHERE sn LIKE ? OR login LIKE ? OR address LIKE ? LIMIT 100',
                    (f'%{q}%', f'%{q}%', f'%{q}%'))
        return jsonify({'results': [
            {'sn': r['sn'], 'login': r['login'], 'address': r['address']} for r in rows
        ]})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500
