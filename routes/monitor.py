"""Connection monitoring: OLT Telnet pools + BRAS sessions."""
from flask import Blueprint, jsonify, request, session, redirect, url_for
from auth import login_required, admin_required, csrf_protected
from db import load_settings
from connection_manager import cm

monitor_bp = Blueprint('monitor', __name__)


@monitor_bp.get('/monitor')
@login_required
def monitor_page():
    if session.get('role') == 'installer':
        return redirect(url_for('pages.installer'))
    return redirect('/?module=mon')


@monitor_bp.get('/api/monitor/connections')
@login_required
def monitor_connections():
    if session.get('role') == 'installer':
        return jsonify({'error': 'Forbidden'}), 403
    s = load_settings()
    olts = [o for o in s.get('olts', []) if o.get('host')]
    bras = [b for b in s.get('bras', []) if b.get('host')]
    probe = request.args.get('probe') == '1'
    return jsonify(cm.monitor_snapshot(olts, bras, probe))


@monitor_bp.post('/api/monitor/reset-olt')
@admin_required
@csrf_protected
def monitor_reset_olt():
    host = (request.get_json(silent=True) or {}).get('host', '')
    if host not in {o.get('host') for o in load_settings().get('olts', [])}:
        return jsonify({'error': 'unknown host'}), 404
    cm.reset_olt_pool(host, restore=True)
    return jsonify({'ok': True, 'status': 'accepted'}), 202
