"""Migration log routes — /api/migrations/"""
import re

from flask import Blueprint, jsonify, request
from auth import login_required, admin_required
from db import db_conn, fetchall, fetchall_in, execute
from logger import audit, get_current_user
try:
    from app import safe_error
except ImportError:
    def safe_error(e): return str(e)

mig_bp = Blueprint('migrations', __name__, url_prefix='/api/migrations')


@mig_bp.get('')
@login_required
def list_migrations():
    try:
        page = max(1, int(request.args.get('page', 1)))
        per  = min(500, max(1, int(request.args.get('per_page', 50))))
    except (TypeError, ValueError):
        page, per = 1, 50
    search = request.args.get('search', '')
    src    = request.args.get('source_olt', '')
    dst    = request.args.get('target_olt', '')
    df     = request.args.get('date_from', '')
    dt_    = request.args.get('date_to', '')

    where, params = [], []
    if search:
        where.append('(sn LIKE ? OR source_port LIKE ? OR target_port LIKE ? '
                     'OR operator LIKE ? OR notes LIKE ?)')
        params += [f'%{search}%'] * 5
    if src:
        where.append('source_olt=?'); params.append(src)
    if dst:
        where.append('target_olt=?'); params.append(dst)
    if df:
        where.append('timestamp>=?'); params.append(df)
    if dt_:
        where.append('timestamp<=?'); params.append(dt_ + ' 23:59:59')

    ws = ('WHERE ' + ' AND '.join(where)) if where else ''
    try:
        with db_conn() as db:
            total = fetchall(db, f'SELECT COUNT(*) AS n FROM migrations {ws}', params)[0]['n']
            rows  = fetchall(db,
                f'SELECT * FROM migrations {ws} ORDER BY timestamp DESC LIMIT ? OFFSET ?',
                params + [per, (page - 1) * per])
        return jsonify({'total': total, 'page': page, 'per_page': per, 'items': rows})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@mig_bp.delete('/<int:mid>')
@login_required
@admin_required
def delete_migration(mid):
    try:
        from db import db_conn
        with db_conn() as conn:
            execute(conn, 'DELETE FROM migrations WHERE id=?', (mid,))
        try:
            audit(get_current_user() or '', 'delete_migration', '', f'id={mid}')
        except Exception:
            pass
        return jsonify({'ok': True})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


def _removals_by_sn(db, serials):
    """Read the deletion/replacement audit once per lookup, including multi-ONU deletes."""
    found = {sn.upper(): [] for sn in serials}
    if not found:
        return found
    sql = ("SELECT timestamp, username, action, olt, detail FROM audit_log "
           "WHERE result='ok' AND ((action='delete_onu' AND detail LIKE ?) "
           "OR (action='reg_onu' AND detail LIKE ?))")
    args = ["%sns=%", "%replaced=%"]
    if len(found) == 1:
        sql += " AND UPPER(detail) LIKE ?"
        args.append(f"%{next(iter(found))}%")
    for row in fetchall(db, sql, args):
        detail = row["detail"].upper()
        port = re.search(r"\bPORT=(\S+)", detail)
        if row["action"] == "reg_onu":
            kind = "replaced"
            sns = re.findall(r"\bREPLACED=(\S+)", detail)
        else:
            kind = "deleted"
            pairs = re.search(r"\bSNS=(\S+)", detail)
            sns = [pair.partition(":")[2] for pair in pairs[1].split(",")] if pairs else []
        for sn in set(sns).intersection(found):
            found[sn].append({
                "timestamp": row["timestamp"], "olt": row["olt"], "operator": row["username"],
                "port": port[1].lower() if port else "", "event_type": kind,
            })
    return found


@mig_bp.get('/locate')
@login_required
def locate_by_sn():
    """
    Find current ONU location by serial number.
    Queries both registrations and migrations tables,
    returns the most recent event from either — that's where the ONU is now.

    Query: sn=ZTEGC1025A2C
    Returns: {sn, located: bool, olt, port, event_type, timestamp, history}
    """
    sn = request.args.get('sn', '').strip()
    if not sn:
        return jsonify({'error': 'sn required'}), 400

    try:
        with db_conn() as db:

            # All registration events for this SN
            regs = fetchall(db,
                'SELECT timestamp, olt, onu_iface AS port, onu_type, vlan, operator, '
                '       \'registration\' AS event_type '
                'FROM registrations WHERE UPPER(sn)=? ORDER BY timestamp DESC',
                (sn.upper(),))

            # All migration events (use target as current location)
            migs = fetchall(db,
                'SELECT timestamp, target_olt AS olt, target_port AS port, '
                '       source_olt, source_port, operator, notes, '
                '       \'migration\' AS event_type '
                'FROM migrations WHERE UPPER(sn)=? ORDER BY timestamp DESC',
                (sn.upper(),))
            removed = _removals_by_sn(db, [sn])[sn.upper()]


        # Merge and sort all events newest-first
        all_events = []
        for r in regs:
            all_events.append(dict(r))
        for m in migs:
            all_events.append(dict(m))
        all_events += removed

        all_events.sort(key=lambda e: e['timestamp'], reverse=True)

        if not all_events:
            return jsonify({'sn': sn, 'located': False, 'history': []})

        latest = all_events[0]
        return jsonify({
            'sn':        sn,
            'located':   True,
            'olt':       latest['olt'],
            'port':      latest['port'],
            'event_type': latest['event_type'],
            'timestamp': latest['timestamp'],
            'history':   all_events,
        })

    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@mig_bp.get('/reverse')
@login_required
def reverse_lookup():
    """
    Reverse lookup: given OLT + port, find all ONU that were ever
    registered there (source) or moved there (target), and where they
    ended up last.

    Query: olt=OLT_Name&port=gpon-onu_1/1/1:1
    port can also be gpon-olt_1/1/1 to search all ONUs on that port.

    Returns: list of {sn, last_olt, last_port, last_event, last_ts, history}
    """
    olt  = request.args.get('olt', '').strip()
    port = request.args.get('port', '').strip()

    if not olt and not port:
        return jsonify({'error': 'olt or port required'}), 400

    try:
        with db_conn() as db:

            # Build port match — support partial (gpon-olt_1/1/1 matches all ONUs on that port)
            # Normalize: gpon-olt_ → match gpon-onu_ prefix
            port_match = port
            if port.startswith('gpon-olt_'):
                # Match all ONUs on this port
                port_match = port.replace('gpon-olt_', 'gpon-onu_') + ':%'
                port_op = 'LIKE'
            else:
                port_op = '='

            # 1. SNs registered at this location (registrations table)
            reg_where, reg_params = [], []
            if olt:
                reg_where.append('olt=?'); reg_params.append(olt)
            if port:
                reg_where.append(f'onu_iface {port_op} ?'); reg_params.append(port_match)
            reg_ws = 'WHERE ' + ' AND '.join(reg_where) if reg_where else ''
            reg_sns = fetchall(db,
                f'SELECT DISTINCT sn FROM registrations {reg_ws}',
                reg_params)

            # 2. SNs that came FROM this location (source in migrations)
            src_where, src_params = [], []
            if olt:
                src_where.append('source_olt=?'); src_params.append(olt)
            if port:
                src_where.append(f'source_port {port_op} ?'); src_params.append(port_match)
            src_ws = 'WHERE ' + ' AND '.join(src_where) if src_where else ''
            src_sns = fetchall(db,
                f'SELECT DISTINCT sn FROM migrations {src_ws}',
                src_params)

            # 3. SNs that arrived AT this location (target in migrations)
            tgt_where, tgt_params = [], []
            if olt:
                tgt_where.append('target_olt=?'); tgt_params.append(olt)
            if port:
                tgt_where.append(f'target_port {port_op} ?'); tgt_params.append(port_match)
            tgt_ws = 'WHERE ' + ' AND '.join(tgt_where) if tgt_where else ''
            tgt_sns = fetchall(db,
                f'SELECT DISTINCT sn FROM migrations {tgt_ws}',
                tgt_params)

            # Unique SN set across all sources
            all_sns = {r['sn'] for r in reg_sns} | \
                      {r['sn'] for r in src_sns} | \
                      {r['sn'] for r in tgt_sns}

            results = []
            if all_sns:
                from collections import defaultdict
                by_sn: dict[str, list[dict]] = defaultdict(list)
                serials = sorted(all_sns)
                for r in fetchall_in(db,
                        'SELECT sn, timestamp, olt, onu_iface AS port, '
                        '       onu_type, vlan, operator, \'registration\' AS event_type '
                        'FROM registrations WHERE sn IN ({ph})',
                        serials, chunk=400):
                    d = dict(r)
                    sn = d.pop('sn')
                    by_sn[sn].append(d)
                for m in fetchall_in(db,
                        'SELECT sn, timestamp, target_olt AS olt, target_port AS port, '
                        '       source_olt, source_port, operator, notes, '
                        '       \'migration\' AS event_type '
                        'FROM migrations WHERE sn IN ({ph})',
                        serials, chunk=400):
                    d = dict(m)
                    sn = d.pop('sn')
                    by_sn[sn].append(d)

                removals = _removals_by_sn(db, serials)
                for sn in serials:
                    history = by_sn[sn] + removals[sn.upper()]
                    if not history:
                        continue
                    history.sort(key=lambda e: e['timestamp'], reverse=True)
                    latest = history[0]
                    results.append({
                        'sn':         sn,
                        'last_olt':   latest['olt'],
                        'last_port':  latest['port'],
                        'last_event': latest['event_type'],
                        'last_ts':    latest['timestamp'],
                        'history':    history,
                    })


        # Sort by last event time descending
        results.sort(key=lambda r: r['last_ts'], reverse=True)

        return jsonify({
            'olt':     olt,
            'port':    port,
            'found':   len(results),
            'results': results,
        })

    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500
