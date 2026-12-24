"""
Zabbix import — /api/zabbix/
Matches OLTs by exact model substring in sysDescr.
Uses system.descr item key (not display name — avoids locale/underscore issues).
OLT name taken from System_name item if available, else host technical name.
"""
from flask import Blueprint, jsonify, request
from auth import login_required, admin_required
from db import load_settings, save_settings, settings_write_lock
try:
    from app import safe_error
except ImportError:
    def safe_error(e): return str(e)
import re as _re

zabbix_bp = Blueprint('zabbix', __name__, url_prefix='/api/zabbix')

MODEL_VENDOR_MAP = {
    'C300': 'zte', 'C320': 'zte', 'C620': 'zte_c620', 'C600': 'zte', 'C650': 'zte',
    'MA5800': 'huawei', 'MA5600': 'huawei', 'MA5603': 'huawei',
    'P3310': 'bdcom', 'P3608': 'bdcom',
}


def _match_model(desc: str, models: list) -> tuple:
    """Word-boundary match of model keyword in sysDescr."""
    desc_up = desc.upper()
    for m in models:
        pattern = r'(?<![A-Z0-9])' + _re.escape(m.upper()) + r'(?![A-Z0-9])'
        if _re.search(pattern, desc_up):
            return MODEL_VENDOR_MAP.get(m.upper(), 'zte'), m
    return '', ''


@zabbix_bp.post('/preview')
@login_required
@admin_required
def preview():
    d = request.get_json(silent=True) or {}
    if not isinstance(d, dict):
        return jsonify({'error': 'Некорректный запрос'}), 400
    s = load_settings()
    zbx_cfg = s.get('zabbix', {})

    url    = str(d.get('url', '')).strip()    or zbx_cfg.get('url', '')
    token  = str(d.get('token', '')).strip()  or zbx_cfg.get('token', '')
    models = d.get('models', [])         or zbx_cfg.get('models', ['C320'])

    if not url:
        return jsonify({'error': 'Укажите Zabbix URL в настройках'}), 400
    if not token:
        return jsonify({'error': 'Укажите Zabbix API Token в настройках'}), 400
    if not models:
        return jsonify({'error': 'Укажите хотя бы одну модель (например: C320)'}), 400
    try:
        from urlguard import validate_url
        validate_url(url)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    try:
        from zabbix_utils import ZabbixAPI
        zapi = ZabbixAPI(url=url, token=token)

        # ── 1. All hosts: hostid → technical hostname ─────────────────────────
        hosts = zapi.host.get(output=['hostid', 'host'])
        host_map = {h['hostid']: h['host'] for h in hosts}

        # ── 2. Primary interfaces: hostid → IP ───────────────────────────────
        ifaces = zapi.hostinterface.get(
            output=['hostid', 'ip', 'main'],
            filter={'main': 1})
        ip_map = {i['hostid']: i['ip'] for i in ifaces}

        # ── 3. sysDescr by key_ (locale-independent) ─────────────────────────
        # key_ = system.descr[sysDescr.0] — always this regardless of item display name
        descr_items = zapi.item.get(
            output=['hostid', 'lastvalue'],
            filter={'key_': 'system.descr[sysDescr.0]'})
        descr_map = {i['hostid']: i['lastvalue'] for i in descr_items}

        # ── 4. System_name item → friendly OLT name ──────────────────────────
        # key_ = system.name — the SNMP sysName value
        sysname_items = zapi.item.get(
            output=['hostid', 'lastvalue'],
            filter={'key_': 'system.name'})
        sysname_map = {i['hostid']: i['lastvalue'] for i in sysname_items}

        # ── 5. Match and build candidates ────────────────────────────────────
        # Build existing IP set from current settings for dedup
        existing_olts  = {o['name'].strip(): o for o in s.get('olts', []) if o.get('name')}
        existing_ips   = {o['host'].strip() for o in s.get('olts', []) if o.get('host')}
        existing_names = set(existing_olts.keys())

        candidates = []
        for hostid, tech_host in host_map.items():
            desc = descr_map.get(hostid, '')
            if not desc:
                continue
            vendor, model = _match_model(desc, models)
            if not model:
                continue

            ip = ip_map.get(hostid, '')
            # Prefer SNMP sysName, fall back to Zabbix technical hostname
            olt_name = sysname_map.get(hostid, '').strip() or tech_host

            dup_ip   = ip   in existing_ips
            dup_name = olt_name in existing_names
            # Current IP of existing OLT with same name (for display)
            dup_current_ip = existing_olts.get(olt_name, {}).get('host', '') if dup_name else ''

            candidates.append({
                'hostid':         hostid,
                'name':           olt_name,
                'host':           ip,
                'vendor':         vendor,
                'model':          model,
                'tech_host':      tech_host,
                'sysdescr':       desc[:150],
                'dup_ip':         dup_ip,
                'dup_name':       dup_name,
                'dup_current_ip': dup_current_ip,  # old IP shown in UI
            })

        candidates.sort(key=lambda c: (c['model'], c['name']))
        return jsonify({'candidates': candidates, 'total': len(candidates)})

    except ImportError:
        return jsonify({'error': 'pip install zabbix-utils'}), 500
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@zabbix_bp.post('/import')
@login_required
@admin_required
def do_import():
    d = request.get_json(silent=True) or {}
    if not isinstance(d, dict):
        return jsonify({'error': 'Некорректный запрос'}), 400
    candidates = d.get('candidates', [])
    if not isinstance(candidates, list):
        return jsonify({'error': 'candidates must be a list'}), 400
    mode       = d.get('mode', 'add_or_update')

    with settings_write_lock():
        s    = load_settings()
        olts = s.get('olts', [])
        name_map = {o['name']: i for i, o in enumerate(olts)}
        ip_map   = {o['host'].strip(): i for i, o in enumerate(olts) if o.get('host')}

        added = updated = skipped = 0
        dup_ip_skipped = 0

        for c in candidates:
            if not isinstance(c, dict):
                skipped += 1
                continue
            name = str(c.get('name', '')).strip()
            ip   = str(c.get('host', '')).strip()
            if not name or not ip:
                skipped += 1
                continue

            # Skip if this IP already belongs to a *different* OLT entry
            if ip in ip_map and olts[ip_map[ip]]['name'] != name:
                dup_ip_skipped += 1
                continue

            if name in name_map:
                if mode in ('update_ip', 'add_or_update'):
                    old_ip = olts[name_map[name]]['host']
                    olts[name_map[name]]['host'] = ip
                    # Keep ip_map consistent
                    if old_ip in ip_map:
                        del ip_map[old_ip]
                    ip_map[ip] = name_map[name]
                    updated += 1
                else:
                    skipped += 1
            else:
                if mode in ('add_new', 'add_or_update'):
                    olts.append({
                        'name':      name,
                        'host':      ip,
                        'vendor':    c.get('vendor', 'zte'),
                        'aliases':   [],
                        'username':  '',
                        'password':  '',
                        'community': '',
                    })
                    idx = len(olts) - 1
                    name_map[name] = idx
                    ip_map[ip]     = idx
                    added += 1
                else:
                    skipped += 1

        s['olts'] = olts
        save_settings(s)

    return jsonify({
        'ok': True, 'added': added, 'updated': updated,
        'skipped': skipped, 'dup_ip_skipped': dup_ip_skipped,
        'total_olts': len(olts),
    })
