"""ONU copy/migration routes — /api/copy/"""
from olt_service.ownership import olt_rpc_route_enabled
import re
import os
import logging
import datetime
import uuid
import threading
from contextlib import ExitStack

log = logging.getLogger(__name__)
from flask import Blueprint, jsonify, request
from auth import login_required
from olt_driver import (olt_run, olt_run_write, get_olt_config, cmd as vcmd,
                        iface_to_c320, iface_to_c620, onu_to_vport)
from db import load_settings, db_conn, execute
from logger import audit, get_current_user
from parsers import check_write_reply, parse_onu_state, OltOutputError
from validators import validated, parse_copy_write, parse_copy_read_by_sn

copy_bp = Blueprint('copy', __name__, url_prefix='/api/copy')

_active_ports = set()
_active_ports_lock = threading.Lock()


def _release_copy_port(port_key):
    with _active_ports_lock:
        _active_ports.remove(port_key)


# ─── Helpers ─────────────────────────────────────────────────────────────────

def _is_c620(cfg: dict) -> bool:
    return (cfg or {}).get('vendor') == 'zte_c620'


def _canon(text: str) -> str:
    """C620 Oxidized/telnet text (gpon_onu-1/1/1:1) → canonical (gpon-onu_1/1/1:1)."""
    return iface_to_c320(text or '')


def _olt_port_cmd(cfg: dict, olt_port: str) -> str:
    return vcmd(cfg, 'run_olt_port', olt_port=olt_port) if _is_c620(cfg) \
        else f'sh run interface {olt_port}'


def _normalize_copy_port(port: str) -> str:
    """Normalize target port to canonical 'gpon-olt_X/Y/Z' form.
    Accepts: 'gpon-olt_1/1/1', '1/1/1', '1/1' (expands to 1/1/1)."""
    p = (port or '').strip()
    if p.startswith('gpon-olt_'):
        return p
    # Numeric form: '1/1/1' or '1/1'
    if re.fullmatch(r'\d+/\d+(?:/\d+)?', p):
        parts = p.split('/')
        if len(parts) == 2:
            # Assume rack/shelf = 1 if only shelf/slot given
            return f'gpon-olt_1/{parts[0]}/{parts[1]}'
        return f'gpon-olt_{p}'
    return p  # Return as-is, will fail validation later


def _port_blocks(text: str, olt_port: str, *, fallback=True) -> str:
    """
    Concatenate all 'interface <olt_port>' blocks of a full OLT config
    (blocks end with '!' on C320 or '$' on C620). Falls back to the whole text.
    Needed because 'onu <id> type …' lines of different ports share the same ids.
    """
    out, take = [], False
    head = f'interface {olt_port}'
    for line in text.splitlines():
        st = line.strip()
        if st == head:
            take = True
            continue
        if take:
            if st in ('!', '$') or (st.startswith('interface ') and st != head):
                take = False
                continue
            out.append(line)
    return '\n'.join(out) if out or not fallback else text


def _parse_bind_profiles(raw: str, onu_id: str) -> dict:
    """C620: 'bind-onu <id> profile line|service <name>' → {'line': .., 'service': ..}"""
    res = {}
    for m in re.finditer(rf'^\s*bind-onu\s+{re.escape(str(onu_id))}\s+profile\s+(line|service)\s+(\S+)',
                         raw or '', re.MULTILINE):
        res[m.group(1)] = m.group(2)
    return res


def _parse_vport_lines(raw: str, vport: str) -> list[str]:
    """Lines of 'interface vport-X/X/X.N:1' (service-port …) until '$'/'!'."""
    lines, inside = [], False
    for raw_line in (raw or '').splitlines():
        line = _clean_line(raw_line)
        if line is None:
            continue
        st = line.strip()
        if st == f'interface {vport}':
            inside = True
            continue
        if not inside:
            continue
        if st in ('!', '$', 'end') or st.startswith('interface '):
            break
        lines.append(st)
    return lines


def _clean_line(raw: str) -> str | None:
    """Strip OLT prompt/noise from a config line. Returns None to skip."""
    stripped_raw = raw.strip()
    if not stripped_raw:
        return None
    # Skip hostname prompts (e.g. "OLT_Name#" or "OLT(config)#") BEFORE stripping '#'
    # so valid single-word CLI commands ('shutdown', 'disable', 'enable', 'end') are kept.
    if re.match(r'^[A-Za-z0-9_\-]+(?:\([^)]*\))?#\s*$', stripped_raw):
        return None
    line = raw.rstrip().rstrip('#').strip()
    if not line:
        return None
    if 'Building configuration' in line:
        return None
    return line


def _parse_onu_type_lines(raw: str, onu_id: str) -> list[str]:
    """Extract 'onu N type ... sn ...' block from sh run interface <olt_port>."""
    lines = []
    collecting = False
    for raw_line in raw.splitlines():
        line = _clean_line(raw_line)
        if line is None:
            continue
        stripped = line.strip()
        if stripped.startswith(f'onu {onu_id} '):
            collecting = True
            lines.append(stripped)
        elif collecting and stripped.startswith('onu '):
            break  # next ONU
        elif collecting and stripped and not stripped.startswith(' '):
            break  # left the block
        elif collecting:
            lines.append(stripped)
    return lines


def _parse_interface_lines(raw: str, onu_full: str) -> list[str]:
    """
    Extract lines from sh run interface <onu_full>.
    Skips 'Configured by profile' auto-sections and pon-onu-mng block.
    """
    lines = []
    in_iface = False
    in_auto  = False
    for raw_line in raw.splitlines():
        line = _clean_line(raw_line)
        if line is None:
            continue
        stripped = line.strip()
        if stripped == f'interface {onu_full}':          # exact: ':1' must not match ':12'
            in_iface = True
            continue
        if not in_iface:
            continue
        if '==Configured by profile:' in stripped:
            in_auto = True
            continue
        if '==End==' in stripped:
            in_auto = False
            continue
        if in_auto:
            continue
        if stripped in ('!', '$', 'end') or stripped.startswith('pon-onu-mng') \
                or stripped.startswith('interface '):
            break
        if stripped:
            lines.append(stripped)
    return lines


def _join_wrapped_lines(raw: str, width: int = 79) -> str:
    """Kept for compatibility but no-op now — terminal width is 512."""
    return raw


def _parse_pon_mng_lines(raw: str) -> list[str]:
    """
    Extract lines from sh onu running config <onu_full>.
    Skips 'Configured by profile' auto-sections.
    NOTE: only use when raw contains a single ONU's config (telnet output).
    For Oxidized full-OLT configs use _parse_pon_mng_block instead.
    """
    raw = _join_wrapped_lines(raw)
    lines = []
    in_pon = False
    in_auto = False
    for raw_line in raw.splitlines():
        line = _clean_line(raw_line)
        if line is None:
            continue
        stripped = line.strip()
        if 'pon-onu-mng' in stripped:
            in_pon = True
            continue
        if not in_pon:
            continue
        if stripped in ('!', '$'):
            break
        if '==Configured by profile:' in stripped:
            in_auto = True
            continue
        if '==End==' in stripped:
            in_auto = False
            continue
        if in_auto:
            continue
        if stripped:
            lines.append(stripped)
    return lines


def _parse_pon_mng_block(raw: str, onu_full: str) -> list[str]:
    """
    Extract pon-onu-mng block for a SPECIFIC ONU from a full OLT config.
    (Oxidized stores all ONU in one file — need exact match.)
    Looks for 'pon-onu-mng <onu_full>' and reads until next '!'.
    """
    raw = _join_wrapped_lines(raw)
    lines = []
    in_block = False
    in_auto  = False
    for raw_line in raw.splitlines():
        line = _clean_line(raw_line)
        if line is None:
            continue
        stripped = line.strip()
        # Start: exact match of our ONU
        if stripped == f'pon-onu-mng {onu_full}':
            in_block = True
            continue
        # End at next pon-onu-mng (different ONU) or !
        if in_block:
            if stripped in ('!', '$') or (stripped.startswith('pon-onu-mng ') and stripped != f'pon-onu-mng {onu_full}'):
                break
            if '==Configured by profile:' in stripped:
                in_auto = True
                continue
            if '==End==' in stripped:
                in_auto = False
                continue
            if in_auto:
                continue
            if stripped:
                lines.append(stripped)
    return lines


def _get_onu_full_config(olt_name: str, cfg: dict, olt_port: str,
                          onu_id: str, sn: str, profile: str,
                          olt_port_raw: str) -> dict | None:
    """
    Read full ONU config using 3 commands (same as original copyonu.py).
    olt_port_raw: already-fetched sh run interface <olt_port> output (reuse)
    """
    p = cfg['prompt']
    onu_full = f"gpon-onu_{olt_port.split('_')[1]}:{onu_id}"

    # 1. onu type lines — from already-fetched port config
    onu_type_lines = _parse_onu_type_lines(olt_port_raw, onu_id)

    vport_lines, bind = [], {}
    if _is_c620(cfg):
        # one session: 'show running-config-interface gpon_onu-…' (interface + pon-onu-mng,
        # '$'-terminated) and '… vport-…' (service-port)
        vport = onu_to_vport(onu_full)
        outs = olt_run(olt_name, [(vcmd(cfg, 'run_onu',   onu=onu_full), p),
                                  (vcmd(cfg, 'run_vport', onu=onu_full), p)], 40)
        raw_onu   = outs[0] if len(outs) > 0 else ''
        raw_vport = outs[1] if len(outs) > 1 else ''
        iface_lines = _parse_interface_lines(raw_onu, onu_full)
        pon_lines   = _parse_pon_mng_lines(raw_onu)
        vport_lines = _parse_vport_lines(raw_vport, vport)
        bind        = _parse_bind_profiles(olt_port_raw, onu_id)
    else:
        # 2. interface lines
        outs = olt_run(olt_name, [(f'sh run interface {onu_full}', p)], 30)
        iface_lines = _parse_interface_lines(outs[0] if outs else '', onu_full)

        # 3. pon-onu-mng lines
        outs2 = olt_run(olt_name, [(f'sh onu running config {onu_full}', p)], 30)
        pon_lines = _parse_pon_mng_lines(outs2[0] if outs2 else '')

    total = len(onu_type_lines) + len(iface_lines) + len(pon_lines) + len(vport_lines)
    if total == 0:
        return None

    return {
        'onu_id':          onu_id,
        'sn':              sn,
        'type':            next((m.group(1) for m in
                                 re.finditer(r'onu\s+\d+\s+type\s+(\S+)', '\n'.join(onu_type_lines))), ''),
        'profile':         profile,
        'olt_port':        olt_port,
        'onu_port':        onu_full,
        'source_olt':      olt_name,
        'onu_type_lines':  onu_type_lines,
        'interface_lines': iface_lines,
        'pon_mng_lines':   pon_lines,
        'vport_lines':     vport_lines,      # C620 only
        'bind':            bind,             # C620 only: {'line': 'GPON', 'service': '1ETH-bridge'}
    }


# ─── Routes ──────────────────────────────────────────────────────────────────

@copy_bp.post('/read_by_sn')
@login_required
@validated(parse_copy_read_by_sn)
def read_by_sn(data):
    """
    Read ONU configs by list of serial numbers.
    For each SN: sh gpon onu by sn <sn> → find address → read 3 configs.
    Body: {olt, sns: ['ZTEGC...', ...], _force_iface: 'gpon-onu_1/1/1:5' (optional)}
    """
    olt_name    = data['olt']
    sns         = data['sns']
    force_iface = request.json.get('_force_iface', '') if request.json else ''

    # Delta 4D4A: opt-in routing keeps the legacy path available until the
    # service owner and RPC socket are deployed and integration-tested.
    import os
    if olt_rpc_route_enabled("OLT_RPC_COPY_READ"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=180.0).onu_read_by_sn(
                olt_name, sns, force_iface)
            if not isinstance(result, dict) or not all(
                    isinstance(result.get(key), list) for key in ("onus", "errors", "conflicts")):
                return jsonify({"error": "invalid OLT service response"}), 502
            return jsonify({
                "onus": result["onus"], "errors": result["errors"],
                "conflicts": result["conflicts"],
            })
        except Exception as exc:
            log.exception("ONU read-by-SN RPC failed")
            return jsonify({"error": "OLT service unavailable; legacy route remains disabled"}), 503

    try:
        cfg = get_olt_config(olt_name)
        p   = cfg['prompt']
    except Exception as e:
        return jsonify({'error': str(e)}), 500

    onus      = []
    errors    = []
    conflicts = []

    for sn in sns:
        try:
            outs = olt_run(olt_name, [(f'sh gpon onu by sn {sn}', p)], 15)
            raw  = outs[0] if outs else ''
            matches = list(dict.fromkeys(re.findall(r'gpon-onu_\d+/\d+/\d+:\d+', raw)))
            if not matches:
                errors.append(f'{sn}: не найден на {olt_name}')
                continue

            if len(matches) > 1:
                # If user already chose — use that iface directly
                if force_iface and force_iface in matches:
                    matches = [force_iface]
                else:
                    conflicts.append({
                        'sn':      sn,
                        'olt':     olt_name,
                        'matches': matches,
                        'reason':  f'найден на {len(matches)} портах: {", ".join(matches)}',
                    })
                    continue

            onu_full = matches[0]
            olt_port = 'gpon-olt_' + onu_full.replace('gpon-onu_', '').rsplit(':', 1)[0]
            onu_id   = onu_full.split(':')[-1]

            outs_port = olt_run(olt_name, [(_olt_port_cmd(cfg, olt_port), p)], 30)
            port_raw  = outs_port[0] if outs_port else ''
            prof_m    = re.search(rf'(?<![\w-])onu\s+{onu_id}\s+profile\s+(.+)', port_raw)
            profile   = prof_m.group(1).strip() if prof_m else 'line simple'

            config = _get_onu_full_config(olt_name, cfg, olt_port, onu_id, sn, profile, port_raw)
            if config:
                onus.append(config)
            else:
                errors.append(f'{sn}: конфиг пустой')
        except Exception as e:
            errors.append(f'{sn}: {e}')

    return jsonify({'onus': onus, 'errors': errors, 'conflicts': conflicts})


@copy_bp.post('/read')
@login_required
def read():
    """
    Read all ONU configs from a port. Streams progress via Socket.IO.
    Body: {olt, olt_port, phase_filter: 'all'|'not_working'}
    """
    d = request.json or {}
    olt_name = d.get('olt', '')
    olt_port = d.get('olt_port', '')
    phase_filter = d.get('phase_filter', 'all')
    task_id = str(uuid.uuid4())[:8]

    try:
        from validators import safe_olt_port
        olt_port = safe_olt_port(olt_port)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if not olt_name:
        return jsonify({'error': 'olt required'}), 400
    if phase_filter not in ('all', 'not_working'):
        return jsonify({'error': 'invalid phase_filter'}), 400

    # Delta 4D4B: Flask only dispatches a typed RPC request. The service owns
    # SNMP/Telnet access and publishes copy_read_progress through Redis.
    import os
    port_raw: str | None = None
    if olt_rpc_route_enabled("OLT_RPC_COPY_READ_PORT"):
        user = get_current_user()
        from flask import current_app
        app_obj = current_app._get_current_object()
        sio = app_obj.extensions.get("socketio")
        def _rpc_read_port():
            room = f"user:{user}" if user else "no-recipient"
            try:
                from olt_rpc.adapter import OltReadOnlyRpcAdapter
                result = OltReadOnlyRpcAdapter(timeout=600.0).onu_read_port(
                    olt_name, olt_port, phase_filter, user=user or "", task_id=task_id)
                if not isinstance(result, dict):
                    raise RuntimeError("invalid OLT service response")
                payload = {
                    "task_id": task_id,
                    "msg": f"✅ Прочитано {len(result.get('onus', []))} ONU"
                           + (f", ошибок: {len(result.get('errors', []))}"
                              if result.get("errors") else ""),
                    "done": True,
                    "error": result.get("error", ""),
                    "onus": result.get("onus", []),
                    "errors": result.get("errors", []),
                }
                if sio:
                    sio.emit("copy_read_progress", payload, to=room)
            except Exception as exc:
                log.exception("ONU port read RPC failed")
                if sio:
                    sio.emit("copy_read_progress", {
                        "task_id": task_id, "msg": "OLT service unavailable",
                        "done": True, "error": "OLT service unavailable",
                    }, to=room)
        threading.Thread(target=_rpc_read_port, name=f"olt-copy-read-{task_id}",
                         daemon=True).start()
        return jsonify({"task_id": task_id})

    from connection_manager import cm
    user = get_current_user()
    sio_kw = {'to': f'user:{user}'} if user and user not in ('unknown', 'system') else {'to': 'no-recipient'}

    def _emit(msg, done=False, error='', onus=None, errors=None):
        payload = {'task_id': task_id, 'msg': msg, 'done': done, 'error': error}
        if onus is not None: payload['onus'] = onus
        if errors is not None: payload['errors'] = errors
        try:
            cm._sio.emit('copy_read_progress', payload, **sio_kw)
        except Exception:
            pass

    async def _run_read():
        import asyncio as _asyncio

        async def _run(commands, timeout=30):
            """Run olt_run in executor to avoid blocking the event loop."""
            loop = _asyncio.get_running_loop()
            return await loop.run_in_executor(
                None, lambda: olt_run(olt_name, commands, timeout))

        try:
            cfg = get_olt_config(olt_name)
            p   = cfg['prompt']

            _emit(f'📡 Чтение состояния порта {olt_port} (SNMP)...')
            # Use SNMP for ONU list + state (faster than telnet)
            import snmp_first
            snmp_state_map = {}  # lead -> {sn, oper}
            port_states = snmp_first.port_states(cfg, olt_port)   # one port, not the whole OLT
            for st in (port_states or []):
                try:
                    lead = int(st['idx'].rsplit(':', 1)[-1])
                    snmp_state_map[lead] = {
                        'sn':   st.get('sn', ''),
                        'oper': 'up' if st.get('phase') == 'working' else 'down',
                    }
                except Exception:
                    pass

            _emit('📋 Чтение конфигурации порта...')
            outs_port = await _run([(_olt_port_cmd(cfg, olt_port), p)], 120)
            port_raw  = outs_port[0] if outs_port else ''
            log.info(f'copy /read port_raw ({olt_port}) len={len(port_raw)}')

            sn_map   = {m.group(1): {'type': m.group(2), 'sn': m.group(3)}
                        for m in re.finditer(r'onu\s+(\d+)\s+type\s+(\S+)\s+sn\s+(\S+)', port_raw)}
            prof_map = {m.group(1): m.group(2).strip()
                        for m in re.finditer(r'(?<![\w-])onu\s+(\d+)\s+profile\s+(.+)', port_raw)}
            default_type = '1ETH-bridge' if _is_c620(cfg) else 'CDATA'

            # Enrich sn_map with SNMP serial numbers
            if snmp_state_map:
                for lead, s in snmp_state_map.items():
                    lid = str(lead)
                    if lid not in sn_map and s.get('sn'):
                        sn_map[lid] = {'type': default_type, 'sn': s['sn']}
                    elif lid in sn_map and s.get('sn'):
                        sn_map[lid]['sn'] = s['sn']  # prefer SNMP SN

            # Build allowed_ids from SNMP state or fallback to telnet
            allowed_ids: set = set()
            has_state_data = False

            if snmp_state_map:
                has_state_data = True
                for lead, s in snmp_state_map.items():
                    oper = s.get('oper', 'down')       # snmp returns 'up' / 'down'
                    phase = 'working' if str(oper).lower() in ('up', '1') else 'OffLine'
                    if phase_filter == 'all' or (phase_filter == 'not_working' and phase != 'working'):
                        allowed_ids.add(str(lead))
            else:
                # Fallback: telnet sh gpon onu state
                outs_state = await _run([(f'sh gpon onu state {olt_port}', p)], 30)
                state_raw  = outs_state[0] if outs_state else ''
                for line in state_raw.splitlines():
                    m = re.match(r'\s*\d+/\d+/\d+:(\d+)\s+\S+\s+\S+\s+(\S+)', line)
                    if not m: continue
                    has_state_data = True
                    onu_id = m.group(1)
                    phase  = m.group(2).lower()
                    if phase_filter == 'all' or (phase_filter == 'not_working' and phase != 'working'):
                        allowed_ids.add(onu_id)

            if not allowed_ids and (phase_filter == 'all' or not has_state_data):
                allowed_ids = set(sn_map.keys())

            total  = len([k for k in sn_map if k in allowed_ids])
            onus   = []
            errors = []
            _emit(f'🔍 Читаем конфиги {total} ONU...')

            for i, (onu_id, info) in enumerate(
                    [(k, v) for k, v in sn_map.items() if k in allowed_ids], 1):
                _emit(f'[{i}/{total}] {info["sn"]}...')
                profile = prof_map.get(onu_id, 'line simple')
                loop = _asyncio.get_running_loop()
                config = await loop.run_in_executor(
                    None, lambda oid=onu_id, inf=info, pr=profile:
                        _get_onu_full_config(olt_name, cfg, olt_port, oid,
                                             inf['sn'], pr, port_raw)
                )
                if config:
                    onus.append(config)
                else:
                    errors.append(f"onu {onu_id} sn {info['sn']}: конфиг пустой")
                await _asyncio.sleep(0)

            _emit(f'✅ Прочитано {len(onus)} ONU' + (f', ошибок: {len(errors)}' if errors else ''),
                  done=True, onus=onus, errors=errors)

        except Exception as e:
            import traceback
            log.error(f'copy /read error: {traceback.format_exc()}')
            _emit(f'❌ Ошибка: {e}', done=True, error=str(e))

    cm._submit_bg(lambda: _run_read())
    return jsonify({'task_id': task_id})


_VLAN_COMMAND = re.compile(
    r'^\s*(?:no\s+)?(?:service-port|service|vlan(?:-filter)?|onu-vlan|switchport)(?=\s|$)',
    re.IGNORECASE,
)
_VLAN_FIELD = re.compile(
    r'''"[^"]*"|'[^']*'|(?<!\S)description\b.*$|'''
    r'(?<!\S)(?P<field>(?:(?:user-|def-|up-|down-|inner-|outer-|[sc]-?)?vlan)\s+)'
    r'(?P<values>[0-9]+(?:\s*[-,]\s*[0-9]+)*)(?!\S)',
    re.IGNORECASE,
)
_VLAN_LIST_ITEM = re.compile(r'((?:^|,)\s*)([0-9]+)(?=\s*(?:,|$))')
_VLAN_SECTIONS = ('interface_lines', 'pon_mng_lines', 'vport_lines')


def _apply_vlan_rules(lines: list[str], rules: list[dict]) -> list[str]:
    if not rules:
        return lines
    mapping = {}
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        source = str(rule.get('from_vlan', '')).strip()
        target = str(rule.get('to_vlan', '')).strip()
        if (re.fullmatch(r'[0-9]{1,4}', source) and re.fullmatch(r'[0-9]{1,4}', target)
                and 1 <= int(source) <= 4094 and 1 <= int(target) <= 4094 and source != target):
            mapping.setdefault(source, target)
    if not mapping:
        return lines

    def replace_field(match: re.Match) -> str:
        field = match['field']
        if field is None:
            return match[0]

        def replace_item(item: re.Match) -> str:
            original = item[2]
            return item[1] + mapping.get(original, original)

        # A range covers multiple VLANs, so replacing its endpoints changes its meaning.
        return field + _VLAN_LIST_ITEM.sub(replace_item, match['values'])

    return [_VLAN_FIELD.sub(replace_field, line) if _VLAN_COMMAND.match(line) else line
            for line in lines]


def _remap_onu_vlans(onu: dict, rules: list[dict]) -> dict:
    if not rules:
        return onu
    return {**onu, **{section: _apply_vlan_rules(onu.get(section, []), rules)
                      for section in _VLAN_SECTIONS}}


def _vlan_signature(onu: dict, sections: tuple[str, ...]) -> list[tuple[str, str, str]]:
    fields = []
    for section in sections:
        for line in onu.get(section, []):
            if not _VLAN_COMMAND.match(line):
                continue
            for match in _VLAN_FIELD.finditer(line):
                if match['field'] is None:
                    continue
                name = match['field'].strip().lower()
                for value in match['values'].split(','):
                    # Keep ranges intact and ignore spacing and leading zeroes.
                    normalized = '-'.join(part.strip().lstrip('0') or '0' for part in value.split('-'))
                    fields.append((section, name, normalized))
    return fields


@copy_bp.post('/write')
@login_required
@validated(parse_copy_write)
def write(data):
    # Delta 4D5C-B: the connection service owns discovery, ID allocation,
    # command construction and every equipment write. Flask only submits
    # validated business data; it never sends CLI command arrays over RPC.
    if olt_rpc_route_enabled("OLT_RPC_COPY_WRITE"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            user = get_current_user()
            if not isinstance(user, str) or not user or user in ("unknown", "system"):
                return jsonify({"error": "Authenticated operator identity is required"}), 403
            raw = request.json or {}
            operation_id = raw.get("operation_id")
            if operation_id in (None, ""):
                operation_id = uuid.uuid4().hex
            params = {
                **data,
                "operation_id": operation_id,
                "user": user,
            }
            result = OltReadOnlyRpcAdapter(timeout=30.0).onu_migrate_start(params)
            task_id = result.get("task_id") or result.get("operation_id")
            if not task_id:
                return jsonify({"error": "OLT service did not return a task identifier"}), 502
            return jsonify({
                "task_id": task_id,
                "operation_id": result.get("operation_id", task_id),
                "count": len(data.get("onus", [])),
                "state": result.get("state", "queued"),
                "deduplicated": bool(result.get("deduplicated", False)),
            }), 200
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception:
            log.exception("copy/write RPC start failed")
            return jsonify({"error": "OLT service unavailable"}), 503

    try:
        cfg = get_olt_config(data['olt'])
    except Exception as e:
        return jsonify({'error': f'Не удалось получить настройки OLT: {e}'}), 502

    # Normalize target port to canonical form
    data['target_port'] = _normalize_copy_port(data.get('target_port', ''))

    # Reserve the physical port before discovery. OLT aliases share this key.
    slot = tuple(map(int, data['target_port'].removeprefix('gpon-olt_').split('/')))
    port_key = (cfg['host'].strip().lower(), slot)
    with _active_ports_lock:
        if port_key in _active_ports:
            return jsonify({'error': 'На этом порту уже выполняется перенос ONU'}), 409
        _active_ports.add(port_key)
    with ExitStack() as cleanup:
        cleanup.callback(_release_copy_port, port_key)
        return _start_copy(data, cfg, port_key, cleanup)


def _verify_registered(olt_name, cfg, tgt_port, assigned):
    replies = olt_run(olt_name, [(_olt_port_cmd(cfg, tgt_port), cfg['prompt'])], 120, cfg=cfg)
    raw = _canon(replies[0]) if replies else ''
    check_write_reply(raw)
    if re.search(r'^\s*interface\s+', raw, re.M):
        raw = _port_blocks(raw, tgt_port, fallback=False)
    registered = {int(idx): sn.upper() for idx, sn in re.findall(
        r'^\s*onu\s+(\d+)\s+(?:type\s+\S+\s+)?sn\s+(\S+)', raw, re.I | re.M)}
    for onu in assigned:
        if registered.get(int(onu['new_id'])) != onu['sn'].upper():
            raise OltOutputError(f"OLT не подтвердила привязку {onu['sn']} к {onu['new_port']}")


def _start_copy(data, cfg, port_key, cleanup):
    olt_name   = data['olt']
    tgt_port   = data['target_port']
    onus       = data['onus']
    operator   = data['operator']
    notes      = data['notes']
    vlan_rules = data['vlan_rules']
    port_num   = tgt_port.replace('gpon-olt_', '')
    user       = get_current_user()
    task_id    = str(uuid.uuid4())[:8]

    onus = [_remap_onu_vlans(onu, vlan_rules) for onu in onus]

    try:
        community = cfg.get('community', '')
        occupied: set = set()
        if community and cfg.get('vendor', 'zte') in ('zte', 'zte_c620'):
            from snmp import get_occupied_leads_snmp_sync
            occupied = get_occupied_leads_snmp_sync(cfg['host'], community, tgt_port)
        if not occupied:
            p = cfg['prompt']
            outs_state = olt_run(olt_name, [(f'sh gpon onu state {tgt_port}', p)], 15, cfg=cfg)
            raw_state = outs_state[0] if outs_state else ''
            # Some firmware prefixes the first table column with the interface type.
            raw_state = re.sub(r'(?im)^(\s*)gpon(?:-onu_|_onu-)(?=\d+/)', r'\1', raw_state)
            states = parse_onu_state(raw_state, strict=True)
            occupied = {int(row['idx'].rsplit(':', 1)[1]) for row in states}
    except Exception as e:
        log.warning(f'copy_onu occupied leads failed: {e}')
        return jsonify({'error': f'Не удалось определить занятые ONU ID: {e}'}), 502

    assigned = []
    nid = 1
    for onu in onus:
        while nid in occupied:
            nid += 1
        if nid > 128:
            return jsonify({
                'error': f'Недостаточно свободных лидов на порту {tgt_port}. '
                         f'Загружено {len(onus)} ONU, свободно только {128 - len(occupied)}.'
            }), 409
        new_port = f'gpon-onu_{port_num}:{nid}'
        assigned.append({**onu, 'new_id': str(nid), 'new_port': new_port})
        occupied.add(nid)
        nid += 1

    # Return task_id immediately — execution streams via Socket.IO
    from connection_manager import cm
    sio_kw = {'to': f'user:{user}'} if user and user not in ('unknown', 'system') else {'to': 'no-recipient'}

    def _emit(msg: str, done: bool = False, error: str = ''):
        try:
            from connection_manager import cm as _cm
            _cm._sio.emit('copy_progress', {
                'task_id': task_id, 'msg': msg, 'done': done, 'error': error
            }, **sio_kw)
        except Exception:
            pass

    async def _run_copy():
        import asyncio
        loop = asyncio.get_running_loop()

        async def _run_write(commands, timeout=30):
            return await loop.run_in_executor(
                None, lambda: olt_run_write(olt_name, commands, timeout, checked=True, cfg=cfg))

        try:
            _emit(f'▶ Начинаем перенос {len(assigned)} ONU на {tgt_port}')

            # Execute commands one by one with progress
            total = len(assigned)

            # Phase 1: register all on port
            _emit(f'📋 Регистрация на порту {tgt_port}...')
            reg_cmds = _build_reg_phase(tgt_port, assigned, cfg)
            await _run_write(reg_cmds, 15)
            await asyncio.to_thread(_verify_registered, olt_name, cfg, tgt_port, assigned)

            # Phase 2: configure each ONU individually with progress
            for i, a in enumerate(assigned, 1):
                _emit(f'[{i}/{total}] {a["sn"]} → {a["new_port"]}...')
                iface_cmds = _build_iface_phase(a, cfg)
                if iface_cmds:
                    await _run_write(iface_cmds, 15)
                vport_cmds = _build_vport_phase(a, cfg)       # C620 only
                if vport_cmds:
                    await _run_write(vport_cmds, 15)
                mng_cmds = _build_mng_phase(a, cfg)
                if mng_cmds:
                    await _run_write(mng_cmds, 15)
                _emit(f'  ✅ {a["sn"]} → {a["new_port"]}')
                await asyncio.sleep(0)  # yield to event loop

            # Phase 3: write
            _emit('💾 Сохранение конфигурации...')
            await _run_write([(vcmd(cfg, 'write'), cfg['prompt'])], 90)

            # Log to DB
            now = datetime.datetime.now().isoformat(sep=' ', timespec='seconds')
            with db_conn() as conn:
                for a in assigned:
                    execute(conn,
                        'INSERT INTO migrations '
                        '(timestamp,sn,source_olt,source_port,target_olt,target_port,operator,notes) '
                        'VALUES (?,?,?,?,?,?,?,?)',
                        (now, a['sn'], a.get('source_olt',''), a.get('onu_port',''),
                         olt_name, a['new_port'], operator, notes))

            log_lines = [
                f"{a['sn']}: {a.get('source_olt','')} {a.get('onu_port','')} → {olt_name} {a['new_port']}"
                for a in assigned]
            audit(user, 'copy_onu', olt_name,
                  f'target={tgt_port} count={len(assigned)} operator={operator!r}'
                  + (f' vlan_rules={vlan_rules}' if vlan_rules else '')
                  + '; '.join(log_lines))

            _emit(f'✅ Перенос завершён: {len(assigned)} ONU', done=True)

        except Exception as e:
            log.error(f'copy_onu write error: {e}')
            audit(user, 'copy_onu', olt_name, f'target={tgt_port}', result=f'error: {e}')
            _emit(f'❌ Ошибка: {e}', done=True, error=str(e))
        finally:
            _release_copy_port(port_key)

    cm._submit_bg(lambda: _run_copy())
    cleanup.pop_all()  # the submitted job now owns the reservation
    return jsonify({'task_id': task_id, 'count': len(assigned),
                    'assigned': [{'sn': a['sn'], 'new_port': a['new_port']} for a in assigned]})


# NOTE: _build_write_cmds and _build_write_cmds_per_onu are no longer called
# (copy logic now uses _build_reg_phase + per-ONU progress loop).
# Kept for reference / potential future use.
def _build_write_cmds(tgt_port, assigned):
    C   = '(config)#'
    H   = '#'
    MNG = 'pon-onu-mng'
    cmds = [('conf t', C), (f'interface {tgt_port}', H)]
    for a in assigned:
        cmds.append((f"onu {a['new_id']} type {a['type']} sn {a['sn']}", H))
        cmds.append((f"onu {a['new_id']} profile {a.get('profile','line simple')}", H))
    cmds.append(('!', H))
    for a in assigned:
        if a.get('interface_lines'):
            cmds.append((f"interface {a['new_port']}", H))
            for l in a['interface_lines']:
                if l: cmds.append((l, H))
            cmds.append(('!', H))
    for a in assigned:
        if a.get('pon_mng_lines'):
            cmds.append((f"pon-onu-mng {a['new_port']}", MNG))
            for l in a['pon_mng_lines']:
                if l: cmds.append((l, MNG))
            cmds.append(('!', H))
    cmds += [('exit', H)]
    return cmds


def _build_reg_phase(tgt_port, assigned, cfg=None):
    """Phase 1: register all ONUs on port."""
    if _is_c620(cfg):
        p = cfg['prompt']
        cmds = [('conf t', p), (f'interface {tgt_port}', p)]
        for a in assigned:
            cmds.append((f"onu {a['new_id']} type {a['type']} sn {a['sn']}", p))
            # bind exactly what the source ONU had (4ETH ONUs have no bind-onu;
            # never invent a service profile that may not exist on the OLT)
            b = a.get('bind') or {}
            if b.get('line'):
                cmds.append((f"bind-onu {a['new_id']} profile line {b['line']}", p))
            if b.get('service'):
                cmds.append((f"bind-onu {a['new_id']} profile service {b['service']}", p))
        cmds += [('!', p), ('exit', p)]
        return cmds
    C = '(config)#'; H = '#'
    cmds = [('conf t', C), (f'interface {tgt_port}', H)]
    for a in assigned:
        cmds.append((f"onu {a['new_id']} type {a['type']} sn {a['sn']}", H))
        cmds.append((f"onu {a['new_id']} profile {a.get('profile','line simple')}", H))
    cmds += [('!', H), ('exit', H)]
    return cmds


def _build_iface_phase(a, cfg=None):
    """Phase 2a: configure gpon-onu interface for one ONU."""
    if not a.get('interface_lines'):
        return []
    H = '#'; C = '(config)#'
    if _is_c620(cfg):
        C = H = cfg['prompt']
    cmds = [('conf t', C), (f"interface {a['new_port']}", H)]
    for l in a['interface_lines']:
        if l: cmds.append((l, H))
    cmds += [('!', H), ('exit', H)]
    return cmds


def _build_vport_phase(a, cfg=None):
    """Phase 2b (C620 only): vport service-port lines for one ONU."""
    if not _is_c620(cfg) or not a.get('vport_lines'):
        return []
    p = cfg['prompt']
    cmds = [('conf t', p), (f"interface {onu_to_vport(a['new_port'])}", p)]
    cmds += [(l, p) for l in a['vport_lines'] if l]
    cmds += [('!', p), ('exit', p)]
    return cmds


def _build_mng_phase(a, cfg=None):
    """Phase 2c: configure pon-onu-mng for one ONU."""
    if not a.get('pon_mng_lines'):
        return []
    H = '#'; C = '(config)#'; MNG = 'pon-onu-mng'
    if _is_c620(cfg):
        C = H = MNG = cfg['prompt']      # C620 sub-mode prompt unverified → generic
    cmds = [('conf t', C), (f"pon-onu-mng {a['new_port']}", MNG)]
    for l in a['pon_mng_lines']:
        if l: cmds.append((l, MNG))
    cmds += [('!', H), ('exit', H)]
    return cmds


def _build_write_cmds_per_onu(tgt_port, assigned):
    return assigned  # placeholder — used for type hints


@copy_bp.post('/generate')
@login_required
def generate():
    d          = request.json or {}
    tgt_port   = _normalize_copy_port(d.get('target_port', ''))
    onus       = d.get('onus', [])
    vlan_rules = d.get('vlan_rules', [])
    port_num   = tgt_port.replace('gpon-olt_', '')
    try:
        cfg = get_olt_config(d['olt']) if d.get('olt') else None
    except Exception:
        cfg = None

    originals = d.get('original_vlan_configs')
    onus = [_remap_onu_vlans(onu, vlan_rules) for onu in onus]
    if originals is not None:
        if (not isinstance(originals, list) or len(originals) != len(onus)
                or not all(isinstance(original, dict) for original in originals)):
            return jsonify({'error': 'Не удалось сопоставить исходные настройки VLAN'}), 400
        sections = _VLAN_SECTIONS if _is_c620(cfg) else _VLAN_SECTIONS[:-1]
        unchanged = []
        for original, onu in zip(originals, onus):
            current = _vlan_signature(onu, sections)
            if not current or current == _vlan_signature(original, sections):
                unchanged.append(onu.get('sn') or onu.get('onu_port') or 'ONU')
        return jsonify({'unchanged_vlan_onus': unchanged})

    if _is_c620(cfg):
        # same sequence the write phase sends (names shown in canonical form)
        assigned = [{**o, 'new_id': str(i), 'new_port': f'gpon-onu_{port_num}:{i}'}
                    for i, o in enumerate(onus, 1)]
        cl = [c for c, _ in _build_reg_phase(tgt_port, assigned, cfg)]
        for a in assigned:
            for ph in (_build_iface_phase(a, cfg), _build_vport_phase(a, cfg), _build_mng_phase(a, cfg)):
                cl += [c for c, _ in ph]
        cl.append(vcmd(cfg, 'write'))
        return jsonify({'commands': '\n'.join(iface_to_c620(c) for c in cl)})

    lines = ['conf t', f'interface {tgt_port}']
    for i, o in enumerate(onus, 1):
        lines.append(f"onu {i} type {o.get('type','')} sn {o['sn']}")
        lines.append(f"onu {i} profile {o.get('profile','line simple')}")
    lines.append('!')
    for i, o in enumerate(onus, 1):
        il = [l for l in o.get('interface_lines', []) if l]
        if il:
            lines.append(f'interface gpon-onu_{port_num}:{i}')
            lines.extend(il)
            lines.append('!')
    for i, o in enumerate(onus, 1):
        pl = [l for l in o.get('pon_mng_lines', []) if l]
        if pl:
            lines.append(f'pon-onu-mng gpon-onu_{port_num}:{i}')
            lines.extend(pl)
            lines.append('!')
    lines += ['exit', 'write all']
    return jsonify({'commands': '\n'.join(lines)})


@copy_bp.post('/read_by_sn_oxidized')
@login_required
def read_by_sn_oxidized():
    """
    Read ONU configs from Oxidized cache instead of live telnet.
    For each SN:
      1. Find OLT + onu_iface in oxidized_cache
      2. Fetch full OLT config from Oxidized API
      3. Parse the same 3 blocks as telnet-based read_by_sn
    Much faster — no telnet connections.
    Requires Oxidized URL configured in settings.

    Body: {sns: ['ZTEGC...', ...]}
    """
    d   = request.json or {}
    sns = [s.strip().upper() for s in d.get('sns', []) if s.strip()]
    if not sns:
        return jsonify({'error': 'sns required'}), 400

    from db import db_conn, fetchall_in
    from routes.oxidized import _oxidized_get

    s      = load_settings()
    oxd_url = s.get('oxidized', {}).get('url', '').strip()
    if not oxd_url:
        return jsonify({'error': 'Oxidized URL не настроен (Настройки → Oxidized)'}), 400

    # 1. Look up all SNs in cache in batched query — ALL locations (may be multiple OLTs)
    sn_locations: dict[str, list[dict]] = {}
    with db_conn() as db:
        rows = fetchall_in(db,
            'SELECT sn, olt_name, onu_iface, onu_type FROM oxidized_cache WHERE sn IN ({ph})',
            list(dict.fromkeys(sns)))
    for r in rows:
        key = str(r['sn']).upper()
        sn_locations.setdefault(key, []).append(dict(r))

    # 2. Fetch Oxidized configs — group by OLT to avoid duplicate fetches
    olt_configs: dict[str, str] = {}
    olt_groups: dict[str, list[str]] = {}
    for sn, locs in sn_locations.items():
        for olt_name in {l['olt_name'] for l in locs}:
            olt_groups.setdefault(olt_name, []).append(sn)

    # Get OLT group/name mapping from Oxidized nodes
    try:
        nodes_r = _oxidized_get(oxd_url, '/nodes.json', 30)
        nodes   = {n['name']: n.get('group', '') for n in nodes_r.json()}
    except Exception as e:
        return jsonify({'error': f'Oxidized недоступен: {e}'}), 500

    for olt_name in olt_groups:
        if olt_name in olt_configs:
            continue
        group = nodes.get(olt_name, '')
        path  = f'/node/fetch/{group}/{olt_name}' if group else f'/node/fetch/{olt_name}'
        try:
            r = _oxidized_get(oxd_url, path, 30)
            # Canonicalize once per OLT instead of once per SN (C620: gpon_onu- -> gpon-onu_)
            olt_configs[olt_name] = _canon(r.text)
        except Exception:
            olt_configs[olt_name] = ''  # will result in empty config error per ONU

    # 3. Parse each ONU from its OLT config
    onus      = []
    errors    = []
    conflicts = []  # SNs found on multiple OLTs — user must choose

    for sn in sns:
        locs = sn_locations.get(sn)
        if not locs:
            errors.append(f'{sn}: не найден в кэше Oxidized — выполните синхронизацию')
            continue

        if len(locs) > 1:
            # Duplicate SN across multiple OLTs — cannot auto-resolve
            conflicts.append({
                'sn':      sn,
                'matches': [{'olt': l['olt_name'], 'onu_iface': l['onu_iface']} for l in locs],
                'reason':  f'найден на {len(locs)} OLT: ' +
                           ', '.join(f'{l["olt_name"]} {l["onu_iface"]}' for l in locs),
            })
            continue

        loc       = locs[0]
        olt_name  = loc['olt_name']
        onu_full  = loc['onu_iface']
        onu_id    = onu_full.split(':')[-1]
        olt_port  = 'gpon-olt_' + onu_full.replace('gpon-onu_', '').rsplit(':', 1)[0]
        config_text = olt_configs.get(olt_name, '')

        if not config_text:
            errors.append(f'{sn}: не удалось получить конфиг {olt_name} из Oxidized')
            continue

        # Parse blocks — use onu_full for precise matching
        port_text      = _port_blocks(config_text, olt_port)   # ids repeat on every port
        onu_type_lines = _parse_onu_type_lines(port_text, onu_id)
        iface_lines    = _parse_interface_lines(config_text, onu_full)
        # pon-onu-mng: search specifically for this ONU's block
        pon_lines      = _parse_pon_mng_block(config_text, onu_full)
        vport_lines    = _parse_vport_lines(config_text, onu_to_vport(onu_full))   # C620
        bind           = _parse_bind_profiles(port_text, onu_id)                   # C620

        onu_type = loc.get('onu_type', '')
        prof_m   = re.search(rf'(?<![\w-])onu\s+{onu_id}\s+profile\s+(.+)', port_text)
        profile  = prof_m.group(1).strip() if prof_m else 'line simple'

        if not onu_type_lines and not iface_lines and not pon_lines and not vport_lines:
            errors.append(f'{sn}: конфиг найден в Oxidized но блоки пустые (кэш устарел?)')
            continue

        onus.append({
            'onu_id':          onu_id,
            'sn':              sn,
            'type':            onu_type,
            'profile':         profile,
            'olt_port':        olt_port,
            'onu_port':        onu_full,
            'source_olt':      olt_name,
            'onu_type_lines':  onu_type_lines,
            'interface_lines': iface_lines,
            'pon_mng_lines':   pon_lines,
            'vport_lines':     vport_lines,
            'bind':            bind,
            'source':          'oxidized',
        })

    return jsonify({'onus': onus, 'errors': errors, 'conflicts': conflicts, 'source': 'oxidized'})


@copy_bp.post('/read_port_oxidized')
@login_required
def read_port_oxidized():
    """
    Hybrid: get ONU list from live OLT (sh gpon onu state — for phase filter),
    then fetch configs from Oxidized instead of 3 telnet commands per ONU.
    Faster than pure telnet for large ports.

    Body: {olt, olt_port, phase_filter: 'all'|'not_working'}
    """
    d = request.json or {}
    olt_name     = d.get('olt', '')
    olt_port     = _normalize_copy_port(d.get('olt_port', ''))
    phase_filter = d.get('phase_filter', 'all')

    if not olt_name or not olt_port:
        return jsonify({'error': 'olt and olt_port required'}), 400
    try:
        from validators import safe_olt_port
        olt_port = safe_olt_port(olt_port)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if phase_filter not in ("all", "not_working"):
        return jsonify({"error": "invalid phase_filter"}), 400

    # Delta 4D5C-C: live phase discovery and Oxidized parsing both execute
    # inside the connection service. When enabled, RPC failure is terminal;
    # never open a second OLT session from the Flask/Gunicorn process.
    if olt_rpc_route_enabled("OLT_RPC_COPY_READ_PORT_OXIDIZED"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=150.0).onu_read_port_oxidized(
                olt_name, olt_port, phase_filter)
            if (not isinstance(result, dict)
                    or not isinstance(result.get("onus"), list)
                    or not isinstance(result.get("errors"), list)):
                return jsonify({"error": "invalid OLT service response"}), 502
            return jsonify(result)
        except Exception:
            log.exception("ONU Oxidized port read RPC failed")
            return jsonify({"error": "OLT service unavailable"}), 503

    from routes.oxidized import _oxidized_get
    from db import load_settings as _ls

    s       = _ls()
    oxd_url = s.get('oxidized', {}).get('url', '').strip()
    if not oxd_url:
        return jsonify({'error': 'Oxidized URL не настроен'}), 400

    import os
    port_raw: str | None = None
    if olt_rpc_route_enabled("OLT_RPC_COPY_READ_PORT"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            metadata = OltReadOnlyRpcAdapter(timeout=90.0).onu_copy_discover_oxidized_port(
                olt_name, olt_port, phase_filter)
            if not isinstance(metadata, dict) or not all(
                    isinstance(metadata.get(key), expected)
                    for key, expected in (("sn_map", dict), ("profile_map", dict),
                                          ("allowed_ids", list))):
                return jsonify({"error": "invalid OLT service response"}), 502
            sn_map = metadata["sn_map"]
            prof_map = metadata["profile_map"]
            allowed_ids = set(metadata["allowed_ids"])
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception:
            log.exception("Oxidized copy-port discovery RPC failed")
            return jsonify({"error": "OLT service unavailable"}), 503
    else:
        try:
            cfg = get_olt_config(olt_name)
            p   = cfg['prompt']

            # 1. ONU phases of the port: SNMP first, Telnet fallback.
            import snmp_first
            port_states = snmp_first.port_states(cfg, olt_port)
            state_raw   = ''
            if port_states is None:
                outs_state = olt_run(olt_name, [(f'sh gpon onu state {olt_port}', p)], 30)
                state_raw  = outs_state[0] if outs_state else ''

            # 2. Get port running config for onu_type + profile lines.
            outs_port = olt_run(olt_name, [(_olt_port_cmd(cfg, olt_port), p)], 60)
            port_raw  = outs_port[0] if outs_port else ''

            sn_map   = {m.group(1): {'type': m.group(2), 'sn': m.group(3)}
                        for m in re.finditer(r'onu\s+(\d+)\s+type\s+(\S+)\s+sn\s+(\S+)', port_raw)}
            prof_map = {m.group(1): m.group(2).strip()
                        for m in re.finditer(r'(?<![\w-])onu\s+(\d+)\s+profile\s+(.+)', port_raw)}

            allowed_ids: set[str] = set()
            if port_states is not None:
                pairs = [(st['idx'].rsplit(':', 1)[-1], st['phase'].lower()) for st in port_states]
            else:
                pairs = []
                for line in state_raw.splitlines():
                    m = re.match(r'\s*\d+/\d+/\d+:(\d+)\s+\S+\s+\S+\s+(\S+)', line)
                    if m:
                        pairs.append((m.group(1), m.group(2).lower()))
            for onu_id, phase in pairs:
                if phase_filter == 'all' or phase != 'working':
                    allowed_ids.add(onu_id)
            if not allowed_ids and (phase_filter == 'all' or not pairs):
                allowed_ids = set(sn_map.keys())

        except Exception as e:
            return jsonify({'error': f'Ошибка подключения к OLT: {e}'}), 500

    # 3. Fetch Oxidized config for this OLT
    try:
        nodes_r = _oxidized_get(oxd_url, '/nodes.json', 30)
        nodes   = {n['name']: n.get('group', '') for n in nodes_r.json()}
        group   = nodes.get(olt_name, '')
        path    = f'/node/fetch/{group}/{olt_name}' if group else f'/node/fetch/{olt_name}'
        oxd_cfg = _canon(_oxidized_get(oxd_url, path, 30).text)
    except Exception as e:
        return jsonify({'error': f'Oxidized недоступен: {e}'}), 500

    port_num = olt_port.replace('gpon-olt_', '')
    port_text = port_raw if port_raw is not None else _port_blocks(oxd_cfg, olt_port)
    onus     = []
    errors   = []

    for onu_id, info in sn_map.items():
        if onu_id not in allowed_ids:
            continue
        onu_full = f'gpon-onu_{port_num}:{onu_id}'
        profile  = prof_map.get(onu_id, 'line simple')

        # Parse from Oxidized config text
        onu_type_lines = _parse_onu_type_lines(port_text, onu_id)
        iface_lines    = _parse_interface_lines(oxd_cfg, onu_full)
        pon_lines      = _parse_pon_mng_block(oxd_cfg, onu_full)
        vport_lines    = _parse_vport_lines(oxd_cfg, onu_to_vport(onu_full))
        bind           = _parse_bind_profiles(port_text, onu_id)

        if not onu_type_lines and not iface_lines and not pon_lines and not vport_lines:
            errors.append(f'onu {onu_id} sn {info["sn"]}: нет данных в Oxidized')
            continue

        onus.append({
            'onu_id':          onu_id,
            'sn':              info['sn'],
            'type':            info['type'],
            'profile':         profile,
            'olt_port':        olt_port,
            'onu_port':        onu_full,
            'source_olt':      olt_name,
            'onu_type_lines':  onu_type_lines,
            'interface_lines': iface_lines,
            'pon_mng_lines':   pon_lines,
            'vport_lines':     vport_lines,
            'bind':            bind,
            'source':          'oxidized',
        })

    return jsonify({'onus': onus, 'errors': errors, 'source': 'oxidized'})


@copy_bp.post('/preview_conflict')
@login_required
def preview_conflict():
    """
    Fetch and return parsed configs for all locations of a conflicting SN.
    Used to show side-by-side comparison in the conflict resolution modal.

    Body: {sn, matches: [{olt_name, onu_iface}, ...]}
    Returns: {previews: [{olt_name, onu_iface, vlan, profile, iface_lines, pon_lines, raw}]}
    """
    d       = request.json or {}
    sn      = d.get('sn', '').strip().upper()
    matches = d.get('matches', [])  # [{olt_name, onu_iface}] from Oxidized cache

    if not sn or not matches:
        return jsonify({'error': 'sn and matches required'}), 400

    from routes.oxidized import _oxidized_get
    s       = load_settings()
    oxd_url = s.get('oxidized', {}).get('url', '').strip()
    if not oxd_url:
        return jsonify({'error': 'Oxidized URL не настроен'}), 400

    try:
        nodes_r = _oxidized_get(oxd_url, '/nodes.json', 30)
        nodes   = {n['name']: n.get('group', '') for n in nodes_r.json()}
    except Exception as e:
        return jsonify({'error': f'Oxidized недоступен: {e}'}), 500

    # Cache OLT configs — one fetch per OLT
    from urllib.parse import quote as _url_quote
    olt_configs: dict[str, str] = {}
    for m in matches:
        if not isinstance(m, dict):
            continue
        olt_name = str(m.get('olt_name', '')).strip()
        if not olt_name or olt_name in olt_configs:
            continue
        if olt_name not in nodes:
            return jsonify({'error': f'Неизвестный узел Oxidized: {olt_name}'}), 400
        group = nodes[olt_name]
        enc_name = _url_quote(olt_name, safe='')
        path = (f'/node/fetch/{_url_quote(group, safe="")}/{enc_name}'
                if group else f'/node/fetch/{enc_name}')
        try:
            olt_configs[olt_name] = _canon(_oxidized_get(oxd_url, path, 30).text)
        except Exception as e:
            log.debug(f'copy_onu: oxidized config {olt_name}: {e}')
            olt_configs[olt_name] = ''

    previews = []
    for m in matches:
        olt_name = m.get('olt_name', '')
        onu_full = m.get('onu_iface', '')
        onu_id   = onu_full.split(':')[-1] if ':' in onu_full else ''
        config_text = olt_configs.get(olt_name, '')

        iface_lines = _parse_interface_lines(config_text, onu_full) if config_text else []
        pon_lines   = _parse_pon_mng_block(config_text, onu_full)   if config_text else []
        port_text   = _port_blocks(config_text, 'gpon-olt_' + onu_full.replace('gpon-onu_', '').rsplit(':', 1)[0]) \
                      if (config_text and ':' in onu_full) else config_text
        onu_lines   = _parse_onu_type_lines(port_text, onu_id)      if config_text else []
        vport_lines = _parse_vport_lines(config_text, onu_to_vport(onu_full)) if config_text else []

        # Extract VLAN — first match from any line
        all_lines = iface_lines + pon_lines + vport_lines
        vlan = ''
        for line in all_lines:
            for pattern in [
                r'def-vlan\s+(\d+)',
                r'user-vlan\s+(\d+)',
                r'user-vlan\s+\S+\s+vlan\s+(\d+)',      # C620: user-vlan untagged vlan 1415
                r'\bvlan\s+(\d{2,4})\b',
            ]:
                mv = re.search(pattern, line, re.I)
                if mv:
                    v = int(mv.group(1))
                    if 1 <= v <= 4094:
                        vlan = str(v)
                        break
            if vlan:
                break

        # Profile
        prof_m  = re.search(rf'(?<![\w-])onu\s+{onu_id}\s+profile\s+(.+)', port_text) if config_text else None
        profile = prof_m.group(1).strip() if prof_m else 'line simple'

        previews.append({
            'olt_name':    olt_name,
            'onu_iface':   onu_full,
            'vlan':        vlan,
            'profile':     profile,
            'onu_lines':   onu_lines,
            'iface_lines': iface_lines,
            'pon_lines':   pon_lines,
            'vport_lines': vport_lines,
        })

    return jsonify({'sn': sn, 'previews': previews})
