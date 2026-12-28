"""Аварии: webhook Alertmanager (/webhook/alertmanager) и UI API (/api/incidents)."""
import logging
from datetime import date

from flask import Blueprint, jsonify, request

import incidents as inc
from auth import login_required
from logger import audit, get_current_user
from validators import const_eq

log = logging.getLogger(__name__)
incidents_bp = Blueprint('incidents', __name__)


def _webhook_auth_ok() -> bool:
    """Bearer или X-API-Key из settings.api_keys (отдельно от CSRF/rate-limit /api/*)."""
    from db import load_settings
    tok = request.headers.get('X-API-Key', '').strip()
    h = request.headers.get('Authorization', '')
    if not tok and h.lower().startswith('bearer '):
        tok = h[7:].strip()
    if not tok:
        return False
    return any(k.get('enabled', True) and const_eq(k.get('key', ''), tok)
               for k in load_settings().get('api_keys', []))


@incidents_bp.post('/webhook/alertmanager')
def alertmanager_webhook():
    if not _webhook_auth_ok():
        return jsonify({'error': 'Unauthorized'}), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({'error': 'bad json'}), 400
    try:
        return jsonify({'ok': True, **inc.process_webhook(payload)})
    except Exception:
        log.exception('alertmanager webhook')
        return jsonify({'error': 'internal'}), 500


@incidents_bp.get('/api/incidents')
@login_required
def list_():
    start, end = request.args.get('from', ''), request.args.get('to', '')
    try:
        for v in (start, end):
            if v and date.fromisoformat(v).isoformat() != v:
                raise ValueError()
        if start and end and start > end:
            raise ValueError()
        offsets = {key: int(request.args[key]) for key in ('from_offset', 'to_offset') if key in request.args}
        if any(abs(value) > 14 * 60 for value in offsets.values()):
            raise ValueError()
        if start and 'from_offset' in offsets:
            inc._date_bound(start, '00:00:00', offsets['from_offset'])
        if end and 'to_offset' in offsets:
            inc._date_bound(end, '23:59:59', offsets['to_offset'])
    except (ValueError, OverflowError, OSError):
        return jsonify({'error': 'Некорректный диапазон дат'}), 400
    try:
        page = max(1, int(request.args.get('page', 1)))
        per_page = min(200, max(1, int(request.args.get('per_page', 200))))
    except ValueError:
        return jsonify({'error': 'Некорректный номер или размер страницы'}), 400
    try:
        result = inc.incident_page(
            request.args.get('archive') == '1', date_from=start, date_to=end,
            page=page, per_page=per_page, search=request.args.get('search', ''),
            login=request.args.get('login', ''), subscriber=request.args.get('subscriber', ''),
            sort=request.args.get('sort', ''), order=request.args.get('order', 'desc'),
            by_closure=request.args.get('date_field') == 'closed_at',
            **offsets,
        )
    except inc.IncidentSortError as exc:
        return jsonify({'error': str(exc)}), 400
    return jsonify(result)


@incidents_bp.get('/api/incidents/<int:iid>')
@login_required
def get_(iid):
    state = request.args.get('session_state', 'all')
    if state not in inc.SESSION_STATES or ('pending_page' in request.args and state not in ('all', 'pending')):
        return jsonify({'error': 'Некорректный фильтр абонентов'}), 400
    try:
        page = max(1, int(request.args['pending_page'])) if 'pending_page' in request.args else 0
        session_page = max(1, int(request.args.get('session_page', 1)))
        per_page = int(request.args['session_per_page']) if 'session_per_page' in request.args else None
        offset = int(request.args['session_offset']) if 'session_offset' in request.args else None
        if offset is not None and abs(offset) > 14 * 60:
            return jsonify({'error': 'Некорректное смещение времени'}), 400
    except ValueError:
        return jsonify({'error': 'Некорректный номер или размер страницы абонентов'}), 400
    d = inc.get_incident(iid, pending_page=page, login=request.args.get('login', ''),
                         subscriber=request.args.get('subscriber', ''),
                         session_state=state, session_page=session_page, session_per_page=per_page,
                         session_search=request.args.get('session_search', ''),
                         session_port=request.args.get('session_port', ''), session_offset=offset)
    return (jsonify(d), 200) if d else (jsonify({'error': 'Не найдено'}), 404)


@incidents_bp.post('/api/incidents/<int:iid>/close')
@login_required
def close_(iid):
    body = request.get_json(silent=True)
    reason = str((body if isinstance(body, dict) else {}).get('reason') or '').strip()
    if not reason:
        return jsonify({'error': 'Укажите причину закрытия аварии'}), 400
    if not inc.close_incident(iid, get_current_user() or '', reason):
        return jsonify({'error': 'Авария не найдена или уже закрыта'}), 404
    try:
        audit(get_current_user() or '', 'incident_close', '', f'#{iid} {reason}')
    except Exception:
        pass
    return jsonify({'ok': True})


@incidents_bp.post('/api/incidents/<int:iid>/refresh')
@login_required
def refresh_(iid):
    try:
        found = inc.refresh_incident(iid)
    except inc.IncidentRefreshError as exc:
        return jsonify({'error': str(exc)}), 409
    return (jsonify({'ok': True}), 200) if found else (jsonify({'error': 'Авария не найдена'}), 404)
