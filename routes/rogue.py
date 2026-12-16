"""
Unconfigured ONU routes — /api/rogue/
'Rogue' в интерфейсе = ONU которые обнаружены OLT но не зарегистрированы
(sh gpon onu uncfg), а не rogue-передатчики (sh pon rogue-onu).
"""
from olt_service.ownership import olt_rpc_route_enabled
from flask import Blueprint, jsonify
from auth import login_required
import os
from olt_driver import get_olt_config, cmd as vcmd
from db import load_settings

rogue_bp = Blueprint('rogue', __name__, url_prefix='/api/rogue')


@rogue_bp.get('/status')
@login_required
def status():
    """
    Return uncfg ONU results, filtered:
    - OLT без данных (ещё не проверялся) — не включается
    - OLT с пустым списком и без ошибки — включается только если checked_at есть
    - Результат сортируется: сначала OLT с ONU, потом чистые
    """
    if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
        from olt_rpc.adapter import OltReadOnlyRpcAdapter
        raw = OltReadOnlyRpcAdapter().uncfg_status()
    else:
        from connection_manager import cm
        raw = cm.get_rogue()
    # Only OLTs that have been checked
    checked = {
        olt: data for olt, data in raw.items()
        if 'checked_at' in data or 'error' in data
    }
    # Deduplicate: if same SN appears in multiple OLT entries (e.g. renamed OLT),
    # keep only the most recent entry per SN
    seen_sns: set = set()
    deduped = {}
    # Process in order: entries with rogues first, then by checked_at desc
    for olt, data in sorted(checked.items(),
                            key=lambda x: (
                                -len(x[1].get('rogues', [])),
                                x[1].get('checked_at', '')
                            ), reverse=False):
        rogues = data.get('rogues', [])
        fresh_rogues = [r for r in rogues if r.get('sn') not in seen_sns]
        for r in fresh_rogues:
            if r.get('sn'):
                seen_sns.add(r['sn'])
        if fresh_rogues or not rogues:
            deduped[olt] = {**data, 'rogues': fresh_rogues}
    # Sort: OLTs with uncfg ONU first
    sorted_result = dict(sorted(
        deduped.items(),
        key=lambda x: (-len(x[1].get('rogues', [])), x[0])
    ))
    total = sum(len(v.get('rogues', [])) for v in sorted_result.values())
    return jsonify({'results': sorted_result, 'total': total})


@rogue_bp.post('/check_now')
@login_required
def check_now():
    """
    Trigger uncfg ONU check on all configured OLTs.
    Uses 'sh gpon onu uncfg' (vendor-aware via VENDOR_CMDS['uncfg']).
    """
    if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
        from olt_rpc.adapter import OltReadOnlyRpcAdapter
        result = OltReadOnlyRpcAdapter().uncfg_check()
        return jsonify(result)
    from connection_manager import cm
    s = load_settings()
    olt_tasks = []
    for olt in s.get('olts', []):
        try:
            cfg = get_olt_config(olt['name'])
            olt_tasks.append({
                'name':             cfg['name'],
                'host':             cfg['host'],
                'community':        cfg.get('community', ''),
                'vendor':           cfg.get('vendor', 'zte'),
                'username':         cfg['username'],
                'password':         cfg['password'],
                'prompt':           cfg['prompt'],
                'username_prompt':  cfg['username_prompt'],
                'password_prompt':  cfg['password_prompt'],
                'uncfg_cmd':        vcmd(cfg, 'uncfg'),
            })
        except Exception:
            pass
    cm.check_uncfg_tasks(olt_tasks)
    return jsonify({'ok': True, 'olts': len(olt_tasks)})
