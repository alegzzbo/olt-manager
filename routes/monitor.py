"""Connection monitoring: OLT Telnet pools + BRAS sessions."""
from flask import Blueprint, jsonify, request, session, redirect, url_for
from auth import login_required, admin_required, csrf_protected
from db import load_settings
from olt_service.ownership import olt_rpc_route_enabled

monitor_bp = Blueprint('monitor', __name__)

def _rpc_enabled():
    # Service ownership always routes OLT monitoring and pool reset through RPC.
    return olt_rpc_route_enabled("OLT_RPC_ROUTING")


def _manager():
    from connection_manager import cm
    return cm


def _rpc():
    from olt_rpc.adapter import OltReadOnlyRpcAdapter
    return OltReadOnlyRpcAdapter()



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
    return jsonify(_rpc().monitor_snapshot(probe) if _rpc_enabled() else _manager().monitor_snapshot(olts, bras, probe))


@monitor_bp.post('/api/monitor/reset-olt')
@admin_required
@csrf_protected
def monitor_reset_olt():
    host = (request.get_json(silent=True) or {}).get('host', '')
    if host not in {o.get('host') for o in load_settings().get('olts', [])}:
        return jsonify({'error': 'unknown host'}), 404
    if _rpc_enabled():
        _rpc().monitor_reset_olt(host)
    else:
        _manager().reset_olt_pool(host, restore=True)
    return jsonify({'ok': True, 'status': 'accepted'}), 202
