"""ONU registration routes — /api/reg/"""
from olt_service.ownership import olt_rpc_route_enabled
import re
import os
import logging
import uuid
log = logging.getLogger(__name__)
from flask import Blueprint, jsonify, request
from auth import login_required
from olt_driver import olt_run, olt_run_write, get_olt_config, cmd as vcmd
from parsers import parse_uncfg_onus, parse_free_lead, resolve_onu_type
from db import load_settings
from logger import audit, get_current_user
from validators import (
    validated,
    parse_reg_register, parse_free_lead as _parse_free_lead,
)

reg_bp = Blueprint('reg', __name__, url_prefix='/api/reg')

# SN prefix → (line_profile_type, service_profile_hint)
# service_profile_hint is matched against actual OLT profile list

# SN prefix → keywords to search in real remote profile names
SN_PROFILE_HINTS = {
    'ZTEGC': {'line': 'ZTEG-F620G', 'keywords': ['620', 'bridge-620', 'f620']},
    'ZTEG':  {'line': 'CDATA',      'keywords': ['cdata', 'cdata-bridge']},
    'HWTC':  {'line': 'CDATA',      'keywords': ['cdata', 'cdata-bridge']},
    'GPON':  {'line': 'CDATA',      'keywords': ['cdata', 'cdata-bridge']},
}


def _detect_line_profile(sn: str) -> str:
    for prefix, h in SN_PROFILE_HINTS.items():
        if sn.upper().startswith(prefix):
            return h['line']
    return 'CDATA'


def _pick_by_keywords(profiles: list[str], keywords: list[str]) -> str:
    """Match exact (case-insensitive) profile name first, then substring in keyword order."""
    for kw in keywords:
        kw_l = kw.lower()
        for p in profiles:
            if p.lower() == kw_l:
                return p
    for kw in keywords:
        kw_l = kw.lower()
        for p in profiles:
            if kw_l in p.lower():
                return p
    return ''


def _match_service_profile(sn: str, profiles: list[str]) -> str:
    """
    Find best matching service profile from OLT list by SN prefix keywords.
    Returns matched profile name, or first profile as fallback.
    """
    if not profiles:
        return ''
    sn_up = sn.upper()
    for prefix, h in SN_PROFILE_HINTS.items():
        if sn_up.startswith(prefix):
            matched = _pick_by_keywords(profiles, h['keywords'])
            if matched:
                return matched
            # Prefix matched but no keyword match — stop searching other prefixes
            break
    # Generic fallback: CDATA, then CDATA-bridge, then any profile containing 'cdata'
    matched = _pick_by_keywords(profiles, ['cdata', 'cdata-bridge'])
    if matched:
        return matched
    # Last resort: first profile in list
    return profiles[0]


# Profile parsing moved to olt_profiles.py to avoid circular imports
from olt_profiles import (
    get_profiles_cached as _get_profiles_cached,
    usable_profile_names as _usable_profile_names,
)


def _parse_profiles(raw: str) -> list[str]:
    """Parse 'show pon onu-profile gpon remote' output."""
    profiles = []
    for line in (raw or '').splitlines():
        line = line.strip()
        if not line or line.startswith('-'):
            continue
        low = line.lower()
        if low.startswith(('%error', 'invalid input', 'error:')) or line.endswith(('#', '>')):
            continue
        m = re.match(r'^profile(?:\s+name)?\s*:\s*(\S+)$', line, re.I)
        if m:
            profiles.append(m.group(1))
            continue
        if low.startswith('profile'):
            continue
        if ' ' in line:
            if any(w in low for w in ('not found', 'ambiguous', 'unknown', 'no ', 'total')):
                continue
            profiles.append(line.split()[0])
        else:
            profiles.append(line)
    return profiles


def _get_vlan_from_profile(olt_name: str, profile: str, cfg: dict) -> str:
    """
    Fetch VLAN from profile config on OLT.
    Handles all known profile output formats:
      service INET gemport 1 vlan 1229            (CDATA, no cos)
      service INET gemport 1 cos 0 vlan 1229      (bridge)
      service internet gemport 1 iphost 1 vlan 1229  (simple-router)
      vlan port eth_0/1 mode hybrid def-vlan 1229
      vlan-filter ethuni eth_0/1 pri 0 vlan 1229
    Returns '' on any failure or if not found.
    """
    if not profile:
        return ''
    try:
        outs = olt_run(olt_name,
                       [(f'sh pon onu-profile gpon remote {profile} cfg', cfg['prompt'])], 10)
        raw = outs[0] if outs else ''
        # Try patterns in priority order — most specific first
        for pattern in [
            r'def-vlan\s+(\d+)',                                         # def-vlan N  (most reliable)
            r'service\s+\S+\s+gemport\s+\d+\s+vlan\s+(\d+)',            # gemport N vlan N (no cos)
            r'service\s+\S+\s+gemport\s+\d+\s+\S+\s+\S+\s+vlan\s+(\d+)',  # gemport N cos N vlan N or iphost N vlan N
            r'vlan-filter\s+ethuni\s+\S+\s+pri\s+\d+\s+vlan\s+(\d+)',   # vlan-filter ... vlan N
            r'\bvlan\s+(\d{2,4})\b',                                    # last resort: any 'vlan NNN'
        ]:
            m = re.search(pattern, raw, re.I)
            if m:
                v = int(m.group(1))
                if 1 <= v <= 4094:
                    return str(v)
        return ''
    except Exception:
        return ''


def _uncfg_list(olt_name: str):
    """Unconfigured ONU of one OLT → (onus, source). SNMP first (ZTE), telnet fallback."""
    cfg = get_olt_config(olt_name)
    vendor = cfg.get('vendor', 'zte')
    community = cfg.get('community', '')
    model_map = load_settings().get('onu_model_map', [])
    if community and vendor in ('zte', 'zte_c620'):
        try:
            from snmp import snmp_uncfg_onus_sync
            rows = snmp_uncfg_onus_sync(cfg['host'], community, timeout=15.0)
            # C620: SNMP answered without errors and the list is empty → nothing to register,
            # no Telnet session needed. (An SNMP error raises and goes to the fallback below.)
            # Other ZTE: an empty answer is verified over Telnet (their SNMP table is unreliable).
            if rows or vendor == 'zte_c620':
                onus = []
                for r in rows:
                    if not r.get('sn'):
                        continue
                    model = r.get('model', '')
                    onus.append({
                        'sn':             r['sn'],
                        'port':           f"gpon-olt_{r['pon_port']}" if r.get('pon_port') else '',
                        'lead':           0,
                        'onu_iface':      '',
                        'model':          model,
                        'version':        r.get('version', ''),
                        'suggested_type': resolve_onu_type(model, model_map, vendor),
                        'state':          'discovered',
                    })
                return onus, 'snmp'
        except Exception as e:
            log.warning(f'uncfg SNMP failed, telnet fallback: {e}')
    outs = olt_run(olt_name, [(vcmd(cfg, 'uncfg'), cfg['prompt'])], 30)
    raw = outs[0] if outs else ''
    log.info(f'uncfg telnet raw ({olt_name}): {raw[:500]!r}')
    onus = parse_uncfg_onus(raw)
    for o in onus:
        o['suggested_type'] = resolve_onu_type(o.get('model', ''), model_map, vendor)
    return onus, 'telnet'


@reg_bp.post('/unconfigured')
@login_required
def unconfigured():
    """List unconfigured (discovered but not registered) ONU."""
    d = request.json or {}
    olt_name = d.get('olt', '')
    if not olt_name:
        return jsonify({'error': 'olt required'}), 400
    if olt_rpc_route_enabled("OLT_RPC_REG_READS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=45.0).reg_unconfigured(olt_name)
            return jsonify({'onus': result.get('onus', []),
                            'source': result.get('source', '')})
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        except Exception:
            log.exception("unconfigured ONU RPC failed")
            return jsonify({'error': 'OLT service unavailable'}), 503
    try:
        onus, source = _uncfg_list(olt_name)
        return jsonify({'onus': onus, 'source': source})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def _free_lead(olt_name: str, olt_port: str):
    """First free ONU id on a PON port → (lead, source). SNMP first, telnet fallback."""
    cfg = get_olt_config(olt_name)
    community = cfg.get('community', '')
    if community and cfg.get('vendor', 'zte') in ('zte', 'zte_c620'):
        from snmp import get_free_lead_snmp_sync
        lead = get_free_lead_snmp_sync(cfg['host'], community, olt_port, timeout=5.0)
        if lead is not None:
            return lead, 'snmp'
    outs = olt_run(olt_name, [(vcmd(cfg, 'onu_state', olt_port=olt_port), cfg['prompt'])], 15)
    return parse_free_lead(outs[0] if outs else ''), 'telnet'


@reg_bp.post('/free_lead')
@login_required
@validated(_parse_free_lead)
def free_lead(data):
    """Return first free ONU lead on given port. SNMP first, telnet fallback."""
    if olt_rpc_route_enabled("OLT_RPC_REG_READS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=30.0).reg_free_lead(
                data['olt'], data['olt_port'])
            return jsonify(result)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        except Exception:
            log.exception("free-lead RPC failed")
            return jsonify({'error': 'OLT service unavailable'}), 503
    try:
        lead, source = _free_lead(data['olt'], data['olt_port'])
        return jsonify({'lead': lead, 'source': source})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@reg_bp.post('/profiles')
@login_required
def get_profiles():
    """
    Fetch available remote service profiles.
    First tries Oxidized cache, falls back to telnet.
    """
    d = request.json or {}
    if olt_rpc_route_enabled("OLT_RPC_REG_READS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            return jsonify(OltReadOnlyRpcAdapter(timeout=45.0).reg_profiles(d.get("olt")))
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception:
            log.exception("registration profiles RPC failed")
            return jsonify({"error": "OLT service unavailable"}), 503
    try:
        cfg = get_olt_config(d['olt'])
        # Try Oxidized first
        oxd = _get_profiles_cached(d['olt'])
        oxd_profiles = _usable_profile_names(oxd, cfg['vendor'] == 'zte_c620')
        if oxd_profiles:
            return jsonify({'profiles': oxd_profiles, 'source': 'oxidized'})
        if cfg['vendor'] == 'zte_c620':
            return jsonify({'profiles': _c620_types_telnet(d['olt'], cfg), 'source': 'telnet'})
        # Fallback to telnet
        outs     = olt_run(d['olt'],
                           [('show pon onu-profile gpon remote', cfg['prompt'])], 15)
        profiles = _parse_profiles(outs[0] if outs else '')
        return jsonify({'profiles': profiles, 'source': 'telnet'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@reg_bp.post('/vlan_from_profile')
@login_required
def vlan_from_profile():
    """Get default VLAN from a service profile config. Uses Oxidized cache first."""
    d = request.get_json(silent=True) or {}
    if not isinstance(d, dict):
        return jsonify({'error': 'bad json'}), 400
    olt_name = d.get('olt')
    profile  = str(d.get('profile', '')).strip()
    if not profile:
        return jsonify({'vlan': ''})
    from cli_safe import RE_ONU_TYPE
    if not RE_ONU_TYPE.fullmatch(profile):
        return jsonify({'error': 'Некорректное имя профиля'}), 400
    if olt_rpc_route_enabled("OLT_RPC_REG_READS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            return jsonify(OltReadOnlyRpcAdapter(timeout=45.0).reg_vlan_from_profile(
                olt_name, profile))
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception:
            log.exception("registration profile VLAN RPC failed")
            return jsonify({"error": "OLT service unavailable"}), 503
    try:
        # Try Oxidized cache first
        oxd = _get_profiles_cached(olt_name)
        if profile in oxd and oxd[profile].get('vlan'):
            return jsonify({'vlan': oxd[profile]['vlan'], 'source': 'oxidized'})
        # Fallback to telnet
        cfg  = get_olt_config(olt_name)
        if cfg['vendor'] == 'zte_c620':
            v, src = _c620_vlan(olt_name)      # C620 service profiles carry no VLAN → by name from config
            return jsonify({'vlan': v, 'source': src or 'none'})
        vlan = _get_vlan_from_profile(olt_name, profile, cfg)
        return jsonify({'vlan': vlan, 'source': 'telnet'})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


def _c620_vlan(olt_name: str) -> tuple:
    """VLAN C620 по имени из конфига OLT (по умолчанию «PPPOE»): (vlan, source).
    Настройки: reg_vlan_name; c620_vlan_cmd — telnet-команда, если OLT нет в Oxidized
    (пусто = не ходить на OLT)."""
    from db import load_settings
    from olt_profiles import vlan_by_name
    s = load_settings()
    name = (s.get('reg_vlan_name') or 'PPPOE').strip()
    tcmd = s.get('c620_vlan_cmd')
    tcmd = ('show running-config-vlan', 'show vlan') if tcmd is None else str(tcmd).strip()
    return vlan_by_name(olt_name, name, tcmd)


def _detect_core(olt_name: str, sn: str) -> dict:
    """
    Auto-detect ONU type, profile and VLAN by SN prefix.
    Workflow:
      1. Detect line_profile from SN prefix (ZTEGC→ZTEG-F620G, else CDATA)
      2. Load profile list from OLT
      3. Match best service_profile from real list by SN keywords
      4. Fetch VLAN from that profile config
    All in one request to avoid multiple round-trips from the client.
    """
    line_prof = _detect_line_profile(sn)

    result = {
        'onu_type':        '',         # type comes from model map (SNMP), not SN
        'line_profile':    line_prof,
        'service_profile': '',
        'profiles':        [],
        'vlan':            '',
    }

    if not olt_name:
        return result

    try:
        cfg = get_olt_config(olt_name)

        # 1. Get profile list — Oxidized cache first, telnet fallback
        oxd = _get_profiles_cached(olt_name)
        oxd_profiles = _usable_profile_names(oxd, cfg['vendor'] == 'zte_c620')
        log.info(f'detect {olt_name}: oxd_profiles={oxd_profiles[:5] if oxd_profiles else "empty"}')
        if oxd_profiles:
            profiles = oxd_profiles
        elif cfg['vendor'] == 'zte_c620':
            profiles = _c620_types_telnet(olt_name, cfg)     # 'show onu-type', gpon only
        else:
            outs     = olt_run(olt_name,
                               [('show pon onu-profile gpon remote', cfg['prompt'])], 15)
            raw_out  = outs[0] if outs else ''
            profiles = _parse_profiles(raw_out)
            log.info(f'detect {olt_name}: telnet profiles={profiles[:5]}, raw={raw_out[:200]!r}')
            # Don't save to DB — no vlan data yet, would cause stale empty cache
        result['profiles'] = profiles

        # 2. Match service profile by SN keywords
        if cfg['vendor'] == 'zte_c620':
            # types == service profile names on C620: ZTE F620 → 4ETH-bridge, rest → 1ETH-bridge
            want = '4ETH-bridge' if sn.upper().startswith('ZTEGC') else '1ETH-bridge'
            typ  = want if (not profiles or want in profiles) else profiles[0]
            # service profile only if it REALLY exists on the OLT ('onu-profile gpon service');
            # onu-types like GPON-router / ZTE-F601 have none → no 'bind-onu … profile service'
            has_svc = bool(oxd) and (oxd.get(typ) or {}).get('kind', 'service') == 'service'
            result.update({'onu_type': typ, 'line_profile': _c620_line_profile(typ),
                           'service_profile': typ if has_svc else ''})
            try:
                v, src = _c620_vlan(olt_name)
                if v:
                    result['vlan'] = v
                    result['vlan_source'] = src
            except Exception as e:
                log.warning(f'detect {olt_name}: c620 vlan: {e}')
            return result
        service_profile = _match_service_profile(sn, profiles) if sn else ''
        result['service_profile'] = service_profile

        # 3. Fetch VLAN — Oxidized first, telnet fallback
        if service_profile:
            if oxd and service_profile in oxd and oxd[service_profile].get('vlan'):
                vlan = oxd[service_profile]['vlan']
            else:
                vlan = _get_vlan_from_profile(olt_name, service_profile, cfg)
            result['vlan'] = vlan

    except Exception as e:
        log.warning(f'detect {olt_name}: {e}')  # log but return partial result

    return result


@reg_bp.post('/detect')
@login_required
def detect_onu():
    d = request.json or {}
    if olt_rpc_route_enabled("OLT_RPC_REG_READS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            return jsonify(OltReadOnlyRpcAdapter(timeout=60.0).reg_detect(
                d.get("olt", ""), d.get("sn", "")))
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception:
            log.exception("ONU auto-detect RPC failed")
            return jsonify({"error": "OLT service unavailable"}), 503
    return jsonify(_detect_core(d.get('olt', ''), d.get('sn', '').strip()))


def _poll_onu_signals(olt_name: str, cfg: dict, onu_iface: str, timeout: int = 15) -> dict:
    """ONU signals: SNMP first, Telnet 'sh pon power attenuation' as fallback."""
    from parsers import parse_signals
    import snmp_first
    sigs = snmp_first.onu_signals(cfg, onu_iface)
    if sigs is not None:
        return sigs
    outs = olt_run(olt_name, [(vcmd(cfg, 'signal', onu=onu_iface), cfg['prompt'])], timeout)
    return parse_signals(outs[0] if outs else '')


def _start_signal_poll_bg(olt_name: str, onu_iface: str, cfg: dict, sn: str = '') -> None:
    """
    Start a background coroutine that polls for ONU signal every 10s.
    Runs up to 24 times (4 minutes total) — server-side, survives client disconnect.
    Writes signal_rx/signal_tx to registrations table when ONU comes online.
    Emits 'bad_signal' via SocketIO if attenuation > 31 dB.
    """
    import asyncio
    from connection_manager import cm
    from db import db_conn, execute as db_exec

    sn_ref = [sn]  # mutable ref for closure

    async def _poll():
        for attempt in range(1, 25):  # 24 × 10s = 4 minutes
            try:
                await asyncio.sleep(10)
                sigs = await asyncio.get_running_loop().run_in_executor(
                    None, lambda: _poll_onu_signals(olt_name, cfg, onu_iface)
                )
                rx   = sigs['onu_rx'] if sigs.get('onu_rx') is not None else sigs.get('olt_rx')
                tx   = sigs['onu_tx'] if sigs.get('onu_tx') is not None else sigs.get('olt_tx')
                if rx is not None:
                    # ONU is online — write to DB and stop
                    try:
                        with db_conn() as conn:
                            db_exec(conn,
                                'UPDATE registrations SET signal_rx=?, signal_tx=? '
                                'WHERE id=(SELECT id FROM (SELECT id FROM registrations '
                                '          WHERE onu_iface=? AND olt=? '
                                '          ORDER BY timestamp DESC LIMIT 1) AS _r)',
                                (rx, tx, onu_iface, olt_name))
                    except Exception as e:
                        import logging
                        logging.getLogger(__name__).warning(f'signal save failed: {e}')

                    import logging
                    logging.getLogger(__name__).info(
                        f'Signal saved: {onu_iface} rx={rx} tx={tx} (attempt {attempt})')

                    # Notify if attenuation > 31 dB (bad signal)
                    up_atten = sigs.get('up_atten')
                    dn_atten = sigs.get('dn_atten')
                    vals = [v for v in [up_atten, dn_atten] if v is not None]
                    atten = max(vals) if vals else None

                    if atten is not None and atten > 31:
                        try:
                            from connection_manager import cm
                            if cm._sio:
                                cm._sio.emit('bad_signal', {
                                    'olt':   olt_name,
                                    'onu':   onu_iface,
                                    'sn':    sn_ref[0],
                                    'rx':    rx,
                                    'tx':    tx,
                                    'atten': atten,
                                    'message': (
                                        f'Плохой сигнал: {olt_name} {onu_iface}\n'
                                        f'Затухание: {atten:.1f} dB'
                                        + (f' | SN: {sn_ref[0]}' if sn_ref[0] else '')
                                    ),
                                }, to='operators')
                        except Exception:
                            pass

                    return  # done — stop polling
            except Exception as e:
                import logging
                logging.getLogger(__name__).debug(f'signal poll {onu_iface} attempt {attempt}: {e}')
        import logging
        logging.getLogger(__name__).info(f'Signal poll timeout: {onu_iface} never came online')

    # Fire and forget — runs in CM's asyncio event loop
    cm._submit_bg(lambda: _poll())


def _do_register(data: dict, user: str):
    """Register ONU. Returns (body: dict, http_status: int)."""
    olt_name        = data['olt']
    olt_port        = data['olt_port']
    sn              = data['sn']
    onu_type        = data.get('type', '').strip() or data.get('onu_type', '').strip()
    vlan            = data['vlan']
    lead            = data['lead']
    line_profile    = data['line_profile']
    service_profile = data['service_profile']
    eth_vlans       = data['eth_vlans']
    gem_services    = data['gem_services']

    port_num  = olt_port.split('_')[1]
    onu_iface = f'gpon-onu_{port_num}:{lead}'
    is_4port  = (line_profile == 'ZTEG-F620G')
    replace      = data.get('replace', False)
    replace_sn   = data.get('replace_sn', '').strip()
    description  = data.get('description', '').strip()
    pon_mng_extra   = data.get('pon_mng_extra', '').strip()
    interface_extra = data.get('interface_extra', '').strip()
    # Editable textarea overrides — use directly if user edited them
    interface_cmds     = data.get('interface_cmds', '').strip()
    pon_mng_cmds       = data.get('pon_mng_cmds', '').strip()
    # If user explicitly cleared the textarea — don't fall back to defaults
    iface_cmds_edited   = data.get('iface_cmds_edited', False)
    pon_mng_cmds_edited = data.get('pon_mng_cmds_edited', False)

    try:
        cfg  = get_olt_config(olt_name)
        p    = cfg['prompt']

        # Check if SN already registered on the SAME port
        if not replace:
            check_outs = olt_run(olt_name, [(f'sh gpon onu by sn {sn}', p)], 15)
            check_raw  = check_outs[0] if check_outs else ''
            existing   = re.findall(r'gpon-onu_\d+/\d+/\d+:\d+', check_raw)
            if existing:
                same_port = [o for o in existing
                             if o.startswith(f'gpon-onu_{port_num}:')]
                if same_port:
                    return {
                        'error': f'ONU уже зарегистрирована на этом порту: {same_port[0]}'
                                 f' (admin=shutdown?)'}, 409
                # On different port — warn but allow (user may be re-registering)

        if cfg['vendor'] == 'zte_c620' and not str(vlan or '').strip():
            try:
                vlan = _c620_vlan(olt_name)[0]
            except Exception as e:
                log.warning(f'register {olt_name}: c620 vlan: {e}')
            if not vlan and not any(g.get('name') and g.get('vlan') for g in gem_services):
                return {'error': 'VLAN не указан и не найден в конфиге OLT '
                                 '(vlan N / name PPPOE) — задайте VLAN вручную'}, 400
        if not onu_type:
            onu_type = '1ETH-bridge' if cfg['vendor'] == 'zte_c620' else 'CDATA'
        if cfg['vendor'] == 'zte_c620':
            # 'bind-onu N profile service <type>' is sent when the type comes from a C620 model mapping
            if not service_profile and not data.get('simple_profile') and onu_type in _c620_mapped_types():
                service_profile = onu_type
            cmds = _build_reg_cmds_c620(cfg, olt_port, onu_iface, sn, onu_type,
                                        vlan, lead, service_profile,
                                        eth_vlans, gem_services, replace,
                                        description, pon_mng_extra, interface_extra,
                                        interface_cmds=interface_cmds,
                                        pon_mng_cmds=pon_mng_cmds,
                                        iface_cmds_edited=iface_cmds_edited,
                                        pon_mng_cmds_edited=pon_mng_cmds_edited)
        else:
          cmds = _build_reg_cmds(cfg, olt_port, onu_iface, sn, onu_type,
                                  vlan, lead, line_profile, service_profile,
                                  eth_vlans, gem_services, is_4port, replace,
                                  description, pon_mng_extra, interface_extra,
                                  interface_cmds=interface_cmds,
                                  pon_mng_cmds=pon_mng_cmds,
                                  iface_cmds_edited=iface_cmds_edited,
                                  pon_mng_cmds_edited=pon_mng_cmds_edited)
        write_cmd = vcmd(cfg, 'write')
        cmds_no_write = [c for c in cmds if c[0] != write_cmd]
        outs = olt_run_write(olt_name, cmds_no_write, 30, checked=True)
        for out in outs or []:
            if isinstance(out, str) and out.startswith('ERROR:'):
                raise RuntimeError(out)
        # write separately with larger timeout — saves config to flash
        write_outs = olt_run_write(olt_name, [(write_cmd, p)], 90, checked=True)
        for out in write_outs or []:
            if isinstance(out, str) and out.startswith('ERROR:'):
                raise RuntimeError(out)
        now = __import__('datetime').datetime.now().isoformat(sep=' ', timespec='seconds')
        # Log to registrations table
        try:
            from db import db_conn, execute as db_exec
            with db_conn() as conn:
                db_exec(conn,
                    'INSERT INTO registrations '
                    '(timestamp,sn,olt,onu_iface,onu_type,vlan,operator,description) '
                    'VALUES (?,?,?,?,?,?,?,?)',
                    (now, sn.upper(), olt_name, onu_iface, onu_type, vlan, user, description))
        except Exception as e:
            import logging; logging.getLogger(__name__).warning(f'reg db write failed: {e}')
        replace_info = f' replaced={replace_sn}' if replace and replace_sn else ''
        audit(user, 'reg_onu', olt_name,
              f'sn={sn} port={onu_iface} type={onu_type} vlan={vlan} '
              f'lp={line_profile or "simple"} sp={service_profile or "-"} '
              f'vendor={cfg["vendor"]}{replace_info}')
        # Start background signal poll — runs server-side regardless of client connection
        _start_signal_poll_bg(olt_name, onu_iface, cfg, sn)

        # Remove from unconfigured cache — ONU is now registered
        try:
            from connection_manager import cm
            from db import db_conn, execute
            with cm._rogue_lock:
                entry = cm._rogue.get(olt_name, {})
                rogues = entry.get('rogues', [])
                new_rogues = [r for r in rogues if r.get('sn','').upper() != sn.upper()]
                if len(new_rogues) != len(rogues):
                    cm._rogue[olt_name]['rogues'] = new_rogues
            with db_conn() as conn:
                execute(conn, 'DELETE FROM uncfg_cache WHERE olt_name=? AND sn=?',
                        (olt_name, sn.upper()))
            # Notify browser so Unconfigured tab updates immediately
            try:
                from connection_manager import cm as _cm
                _sio = getattr(_cm, '_sio', None)
                if _sio:
                    raw = _cm.get_rogue()
                    checked = {k: v for k, v in raw.items() if 'checked_at' in v or 'error' in v}
                    total = sum(len(v.get('rogues', [])) for v in checked.values())
                    _sio.emit('rogue_update', {'results': checked, 'total': total}, to='operators')
            except Exception:
                pass
        except Exception:
            pass

        return {
            'result': '\n'.join(o for o in outs if o),
            'onu_iface': onu_iface,
            'onu_type': onu_type,
            'olt_port': olt_port,
            'lead': lead,
            'vlan': vlan,
            'service_profile': service_profile,
            'line_profile': line_profile,
        }, 200
    except Exception as e:
        audit(user, 'reg_onu', olt_name,
              f'sn={sn} port={onu_iface}', result=f'error: {e}')
        return {'error': str(e)}, 500


@reg_bp.post('/register')
@login_required
@validated(parse_reg_register)
def register(data):
    user = get_current_user()
    if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
        # Preserve a client-supplied idempotency key when present. If the UI
        # does not yet send one, generate one and return it so an uncertain
        # result can be checked instead of blindly repeating the write.
        raw = request.get_json(silent=True) or {}
        operation_id = raw.get("operation_id") or uuid.uuid4().hex
        params = {**data, "user": user, "operation_id": operation_id}
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter, OltRpcBadRequest
            result = OltReadOnlyRpcAdapter(timeout=150.0).onu_register(params)
        except OltRpcBadRequest as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            log.exception("ONU registration RPC failed")
            return jsonify({"error": "OLT service unavailable; verify ONU state before retry",
                            "operation_id": operation_id, "state": "uncertain"}), 503

        state = result.get("state", "uncertain")
        if state != "completed":
            return jsonify({
                "error": result.get("message", "ONU registration outcome is uncertain"),
                "operation_id": operation_id,
                "state": state,
            }), 409
        body = result.get("body")
        if not isinstance(body, dict):
            return jsonify({"error": "invalid registration response",
                            "operation_id": operation_id, "state": "uncertain"}), 502
        body = dict(body)
        body["operation_id"] = operation_id
        return jsonify(body), int(result.get("http_status", 200))

    body, code = _do_register(data, user)
    return jsonify(body), code


@reg_bp.post('/operation_status')
@login_required
def registration_operation_status():
    """Check a previously returned RPC registration operation ID."""
    raw = request.get_json(silent=True) or {}
    operation_id = raw.get("operation_id")
    if not isinstance(operation_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{7,95}", operation_id):
        return jsonify({"error": "invalid operation_id"}), 400
    if not olt_rpc_route_enabled("OLT_RPC_ROUTING"):
        return jsonify({"error": "RPC routing is not enabled"}), 409
    try:
        from olt_rpc.adapter import OltReadOnlyRpcAdapter
        result = OltReadOnlyRpcAdapter().onu_operation_status(operation_id)
        return jsonify(result)
    except Exception:
        log.exception("ONU operation status RPC failed")
        return jsonify({"error": "OLT service unavailable"}), 503


def _build_reg_cmds(cfg, olt_port, onu_iface, sn, onu_type,
                     vlan, lead, line_profile, service_profile,
                     eth_vlans, gem_services, is_4port, replace=False,
                     description='', pon_mng_extra='', interface_extra='',
                     interface_cmds='', pon_mng_cmds='',
                     iface_cmds_edited=False, pon_mng_cmds_edited=False):
    p    = cfg['prompt']
    C    = '(config)#'
    G    = 'gpon-onu-mng'
    conf = vcmd(cfg, 'conf_t')
    reg_type = line_profile if line_profile else onu_type

    # ── Phase 1: interface gpon-olt (register ONU on port) ───────────────────
    cmds = [(conf, C), (f'interface {olt_port}', p)]
    if replace:
        cmds.append((f'no onu {lead}', p))
    cmds.append((f'onu {lead} type {reg_type} sn {sn}', p))
    if service_profile:
        cmds.append((f'onu {lead} profile line simple remote {service_profile}', p))
    else:
        cmds.append((f'onu {lead} profile line simple', p))
    cmds.append(('!', p))

    # ── Phase 2: interface gpon-onu (user-facing config) ─────────────────────
    if interface_cmds:
        # User has custom commands in textarea — use them directly
        cmds.append((f'interface {onu_iface}', p))
        for line in interface_cmds.splitlines():
            line = line.strip()
            if line:
                cmds.append((line, p))
        cmds.append(('!', p))
    elif iface_cmds_edited:
        # User explicitly cleared the textarea — skip interface section entirely
        pass
    else:
        # No user edits — apply defaults
        cmds.append((f'interface {onu_iface}', p))
        if description and description.strip():
            cmds.append((f'description {description.strip()}', p))
        active_gems = [g for g in gem_services if g.get('name') and g.get('vlan')]
        if active_gems and is_4port:
            for i, svc in enumerate(active_gems, 1):
                cmds.append((f"service-port {i} vport {i} user-vlan {svc['vlan']} vlan {svc['vlan']}", p))
        else:
            cmds.append((f'service-port 1 vport 1 user-vlan {vlan} vlan {vlan}', p))
        if service_profile:
            cmds += [
                ('port-identification format PPPOE vport 1', p),
                ('port-identification sub-option remote-id enable vport 1', p),
                ('pppoe-intermediate-agent enable vport 1', p),
            ]
        if interface_extra:
            for line in interface_extra.splitlines():
                line = line.strip()
                if line:
                    cmds.append((line, p))
        cmds.append(('!', p))

    # ── Phase 3: pon-onu-mng ─────────────────────────────────────────────────
    # Skip entirely if service_profile is set and no explicit pon_mng_cmds —
    # the profile already configures pon-onu-mng, adding commands would conflict.
    if pon_mng_cmds:
        # User has custom commands in textarea — use them directly
        cmds.append((f'pon-onu-mng {onu_iface}', G))
        for line in pon_mng_cmds.splitlines():
            line = line.strip()
            if line:
                cmds.append((line, G))
        cmds.append(('!', p))
    elif pon_mng_cmds_edited:
        # User explicitly cleared the textarea — skip pon-onu-mng section entirely
        pass
    elif not service_profile:
        cmds.append((f'pon-onu-mng {onu_iface}', G))
        active_gems = [g for g in gem_services if g.get('name') and g.get('vlan')]
        if is_4port and active_gems:
            for i, svc in enumerate(active_gems, 1):
                cmds.append((f"service {svc['name']} gemport {i} cos 0 vlan {svc['vlan']}", G))
            for n in range(1, 5):
                ev = eth_vlans.get(f'eth{n}', vlan) or vlan
                ep = f'eth_0/{n}'
                cmds += [
                    (f'vlan-filter ethuni {ep} pri 0 vlan {ev}', G),
                    (f'onu-vlan ethuni {ep} up-mode add up-pri 0 up-vlan {ev} down-mode untag', G),
                    (f'vlan-filter-mode ethuni {ep} tag-filter vlan-filter untag-filter transparent', G),
                ]
        else:
            if active_gems:
                for i, svc in enumerate(active_gems, 1):
                    cmds.append((f"service {svc['name']} gemport {i} vlan {svc['vlan']}", G))
                cmds.append(('loop-detect ethuni eth_0/1 enable', G))
                cmds.append(('vlan port eth_0/1 mode hybrid', G))
                all_vlans = ','.join(str(g['vlan']) for g in active_gems)
                cmds.append((f'vlan port eth_0/1 vlan {all_vlans}', G))
                for i in range(1, len(active_gems) + 1):
                    cmds.append((f'vlan gemport {i} mode hybrid', G))
            else:
                cmds += [
                    (f'service INET gemport 1 vlan {vlan}', G),
                    (f'vlan port eth_0/1 mode hybrid def-vlan {vlan}', G),
                    ('loop-detect ethuni eth_0/1 enable', G),
                ]
        if pon_mng_extra:
            for line in pon_mng_extra.splitlines():
                line = line.strip()
                if line:
                    cmds.append((line, G))
        cmds.append(('!', p))

    cmds += [('exit', p), (vcmd(cfg, 'write'), p)]
    return cmds


def _c620_types_telnet(olt_name: str, cfg: dict) -> list:
    """C620 without Oxidized cache: GPON ONU types from 'show onu-type'."""
    from olt_profiles import parse_onu_types
    outs = olt_run(olt_name, [(vcmd(cfg, 'onu_types'), cfg['prompt'])], 20)
    return sorted(parse_onu_types(outs[0] if outs else ''))


def _c620_mapped_types() -> set:
    """Types of C620 entries in settings onu_model_map (vendor=zte_c620); no built-in defaults."""
    ents = load_settings().get('onu_model_map', []) or []
    return {(e.get('type') or '').strip() for e in ents
            if (e.get('vendor') or '').lower() == 'zte_c620' and (e.get('type') or '').strip()}


def _c620_line_profile(onu_type: str) -> str:
    return 'XGPON' if (onu_type or '').upper().startswith('XGPON') else 'GPON'


def _build_reg_cmds_c620(cfg, olt_port, onu_iface, sn, onu_type,
                         vlan, lead, service_profile,
                         eth_vlans, gem_services, replace=False,
                         description='', pon_mng_extra='', interface_extra='',
                         interface_cmds='', pon_mng_cmds='',
                         iface_cmds_edited=False, pon_mng_cmds_edited=False):
    """
    ZTE C620 registration (names are canonical c320-style here; the connection
    layer converts gpon-olt_/gpon-onu_ → gpon_olt-/gpon_onu- on the wire).

      interface gpon_olt-1/2/3
        onu 12 type 1ETH-bridge sn GPON506D495D
        bind-onu 12 profile line GPON
        bind-onu 12 profile service 1ETH-bridge
      !
      interface vport-1/2/3.12:1
        service-port 1 user-vlan untagged vlan 1415
        port-identification operator-profile service-port 1 POINT
      !
    ONU type == onu-profile gpon service name (1ETH-bridge, 4ETH-bridge, ...).
    4ETH types: no bind-onu, VLANs set in pon-onu-mng (as in existing OLT config).
    Prompt names of sub-modes are not verified on C620, so '#' is used for all.
    """
    p        = cfg['prompt']
    conf     = vcmd(cfg, 'conf_t')
    port_num = olt_port.split('_')[1]                 # 1/2/3
    vport    = f'vport-{port_num}.{lead}:1'
    reg_type = onu_type
    is_4port = (onu_type or '').upper().startswith('4ETH')
    svc_prof = service_profile   # only a service profile that exists (detect sets it); '' → no bind
    active_gems = [g for g in gem_services if g.get('name') and g.get('vlan')]

    # ── Phase 1: register on PON port ────────────────────────────────────────
    cmds = [(conf, p), (f'interface {olt_port}', p)]
    if replace:
        cmds.append((f'no onu {lead}', p))
    cmds.append((f'onu {lead} type {reg_type} sn {sn}', p))
    if not is_4port:
        cmds.append((f'bind-onu {lead} profile line {_c620_line_profile(onu_type)}', p))
        if svc_prof:
            cmds.append((f'bind-onu {lead} profile service {svc_prof}', p))
    cmds.append(('!', p))

    # ── Phase 2: vport (service-port) ────────────────────────────────────────
    if interface_cmds:
        cmds.append((f'interface {vport}', p))
        cmds += [(l.strip(), p) for l in interface_cmds.splitlines() if l.strip()]
        cmds.append(('!', p))
    elif not iface_cmds_edited:
        cmds.append((f'interface {vport}', p))
        if active_gems:
            for i, g in enumerate(active_gems, 1):
                cmds.append((f"service-port {i} user-vlan {g['vlan']} vlan {g['vlan']}", p))
        elif is_4port:
            cmds.append((f'service-port 1 user-vlan {vlan} vlan {vlan}', p))
        else:
            cmds.append((f'service-port 1 user-vlan untagged vlan {vlan}', p))
            cmds.append(('port-identification operator-profile service-port 1 POINT', p))
        if interface_extra:
            cmds += [(l.strip(), p) for l in interface_extra.splitlines() if l.strip()]
        cmds.append(('!', p))

    # ── Phase 3: pon-onu-mng (only 4ETH / gem services / explicit) ───────────
    pon_lines = []
    if pon_mng_cmds:
        pon_lines = [l.strip() for l in pon_mng_cmds.splitlines() if l.strip()]
    elif not pon_mng_cmds_edited and (is_4port or active_gems):
        if active_gems:
            pon_lines += [f"service {g['name']} gemport {i} vlan {g['vlan']}"
                          for i, g in enumerate(active_gems, 1)]
        else:
            pon_lines.append(f'service INET gemport 1 vlan {vlan}')
        for n in range(1, 5 if is_4port else 2):
            ev = eth_vlans.get(f'eth{n}', vlan) or vlan
            pon_lines.append(f'vlan port eth_0/{n} mode hybrid def-vlan {ev}')
        if pon_mng_extra:
            pon_lines += [l.strip() for l in pon_mng_extra.splitlines() if l.strip()]
    if pon_lines:
        cmds.append((f'pon-onu-mng {onu_iface}', p))
        cmds += [(l, p) for l in pon_lines]
        cmds.append(('!', p))

    cmds += [('exit', p), (vcmd(cfg, 'write'), p)]
    return cmds


@reg_bp.post('/check_replace')
@login_required
def check_replace():
    """
    Search old ONU by SN, get its config, extract VLANs, compare with target VLAN.
    Used for the Replace workflow.

    Returns:
      found: list of gpon-onu_ addresses
      onu_config: raw config of first/selected ONU
      config_vlans: list of VLANs found in config
      vlan_match: bool — do all config VLANs match target_vlan?
    """
    d = request.json or {}
    olt_name     = d.get('olt')
    replace_sn   = d.get('replace_sn', '').strip()
    target_vlan  = d.get('target_vlan', '').strip()
    selected_port = d.get('selected_port', '')  # e.g. gpon-olt_1/1/3 — filter to this port

    if not replace_sn:
        return jsonify({'error': 'replace_sn required'}), 400

    try:
        from validators import safe_sn
        replace_sn = safe_sn(replace_sn)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    if olt_rpc_route_enabled("OLT_RPC_REG_READS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=60.0).reg_check_replace(
                olt_name, replace_sn, target_vlan, selected_port)
            return jsonify(result)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        except Exception:
            log.exception("check-replace RPC failed")
            return jsonify({'error': 'OLT service unavailable'}), 503

    try:
        cfg  = get_olt_config(olt_name)
        p    = cfg['prompt']

        # 1. Find old ONU by SN
        outs = olt_run(olt_name, [(f'sh gpon onu by sn {replace_sn}', p)], 15)
        raw  = outs[0] if outs else ''
        found = list(dict.fromkeys(re.findall(r'gpon-onu_\d+/\d+/\d+:\d+', raw)))

        if not found:
            return jsonify({'found': [], 'config_vlans': [], 'vlan_match': True})

        # Filter to same port if selected_port given
        port_prefix = selected_port.replace('gpon-olt_', '').replace('gpon-onu_', '').split(':')[0]
        same_port = [o for o in found if o.startswith(f'gpon-onu_{port_prefix}:')] \
                    if port_prefix else []
        candidates = same_port if same_port else found

        # 2. Read config of first candidate (target_onu from our own regex — already safe)
        target_onu = candidates[0]
        if cfg['vendor'] == 'zte_c620':
            # gpon_onu + pon-onu-mng ('$'-terminated) + vport (service-port) of the old ONU
            outs2 = olt_run(olt_name, [(vcmd(cfg, 'run_onu',   onu=target_onu), p),
                                       (vcmd(cfg, 'run_vport', onu=target_onu), p)], 20)
            cfg_raw = '\n'.join(o for o in outs2 if o and o.strip())
        else:
            outs2 = olt_run(olt_name, [(f'sh onu running config {target_onu}', p)], 15)
            cfg_raw = outs2[0] if outs2 else ''

        # 3. Extract VLANs from config
        config_vlans = list(dict.fromkeys(
            re.findall(r'(?:service|vlan)\s+\S+\s+gemport\s+\d+\s+(?:cos\s+\d+\s+)?vlan\s+(\d+)', cfg_raw) +
            re.findall(r'vlan-filter\s+ethuni\s+\S+\s+pri\s+\d+\s+vlan\s+(\d+)', cfg_raw) +
            re.findall(r'onu-vlan\s+ethuni\s+\S+\s+up-mode\s+add\s+up-pri\s+\d+\s+up-vlan\s+(\d+)', cfg_raw) +
            re.findall(r'service-port\s+\d+\s+vport\s+\d+\s+user-vlan\s+(\d+)', cfg_raw) +
            # C620: 'service-port 1 user-vlan [untagged|N] vlan N' (no 'vport N')
            re.findall(r'service-port\s+\d+\s+user-vlan\s+(?:\S+\s+)?vlan\s+(\d+)', cfg_raw) +
            re.findall(r'def-vlan\s+(\d+)', cfg_raw)
        ))

        vlan_match = (not config_vlans) or (not target_vlan) or \
                     all(v == target_vlan for v in config_vlans)

        return jsonify({
            'found':        found,
            'same_port':    same_port,
            'target_onu':   target_onu,
            'config_raw':   cfg_raw,
            'config_vlans': config_vlans,
            'vlan_match':   vlan_match,
        })

    except Exception as e:
        return jsonify({'error': str(e)}), 500


@reg_bp.get('/lookup')
@login_required
def lookup_by_sn():
    """
    Look up where an ONU is registered by serial number.
    Query: sn=ZTEGC1025A2C
    Returns all registration records for that SN, newest first.
    """
    sn = request.args.get('sn', '').strip()
    if not sn:
        return jsonify({'error': 'sn required'}), 400
    try:
        from db import db_conn, fetchall
        with db_conn() as db:
            rows = fetchall(db,
                'SELECT * FROM registrations WHERE UPPER(sn)=? ORDER BY timestamp DESC',
                (sn.upper(),))
        return jsonify({'sn': sn, 'registrations': [dict(r) for r in rows]})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@reg_bp.get('/registered')
@login_required
def registered_list():
    """
    List registrations with filters: sn, olt, date range, signal quality.
    Query: sn, olt, date_from, date_to, signal (ok|warn|bad|no), page, per_page
    """
    sn        = request.args.get('sn', '').strip()
    olt       = request.args.get('olt', '').strip()
    date_from = request.args.get('date_from', '').strip()
    date_to   = request.args.get('date_to', '').strip()
    signal    = request.args.get('signal', '').strip()  # ok|warn|bad|no
    try:
        page = max(1, int(request.args.get('page', 1)))
        per  = min(200, max(1, int(request.args.get('per_page', 50))))
    except (ValueError, TypeError):
        page, per = 1, 50

    where, params = [], []
    if sn:        where.append('sn LIKE ?');          params.append(f'%{sn}%')
    if olt:       where.append('olt = ?');             params.append(olt)
    if date_from: where.append('timestamp >= ?');      params.append(date_from)
    if date_to:   where.append('timestamp <= ?');      params.append(date_to + ' 23:59:59')

    # Signal quality filter based on up_atten (worst = max of up/dn)
    # We stored olt_rx in signal_rx — but atten isn't stored yet.
    # Filter on signal_rx proxy: ok < -15, warn -15..-20, bad > -20, no = NULL
    # Actually use stored signal_rx level:
    # good signal: signal_rx IS NOT NULL AND signal_rx > -28
    # warn:        signal_rx IS NOT NULL AND signal_rx BETWEEN -31 AND -28
    # bad:         signal_rx IS NOT NULL AND signal_rx < -31
    # no:          signal_rx IS NULL
    if signal == 'ok':
        where.append('signal_rx IS NOT NULL AND signal_rx > -28')
    elif signal == 'warn':
        where.append('signal_rx IS NOT NULL AND signal_rx <= -28 AND signal_rx >= -31')
    elif signal == 'bad':
        where.append('signal_rx IS NOT NULL AND signal_rx < -31')
    elif signal == 'no':
        where.append('signal_rx IS NULL')

    ws = ('WHERE ' + ' AND '.join(where)) if where else ''

    try:
        from db import db_conn, fetchall
        with db_conn() as db:
            total = fetchall(db, f'SELECT COUNT(*) AS n FROM registrations {ws}', params)[0]['n']
            rows  = fetchall(db,
                f'SELECT * FROM registrations {ws} ORDER BY timestamp DESC LIMIT ? OFFSET ?',
                params + [per, (page - 1) * per])
        return jsonify({'rows': [dict(r) for r in rows], 'total': total, 'page': page, 'per_page': per})
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@reg_bp.post('/save_signal')
@login_required
def save_signal():
    """
    Called by frontend when ONU comes online after registration.
    Updates the registrations row with signal levels.
    Body: {olt, onu_iface, sn}
    """
    d = request.get_json(silent=True) or {}
    if not isinstance(d, dict):
        return jsonify({'error': 'bad json'}), 400
    olt_name  = d.get('olt', '')
    onu_iface = d.get('onu_iface', '')
    # 'sn' field accepted in request body for API compatibility but not used internally
    d.get('sn', '')

    if not olt_name or not onu_iface:
        return jsonify({'error': 'olt and onu_iface required'}), 400
    try:
        from validators import safe_onu_iface
        onu_iface = safe_onu_iface(onu_iface)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400

    try:
        if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA"):
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=30.0).signal_poll(olt_name, onu_iface)
            sigs = result.get('signals') or {}
        else:
            cfg = get_olt_config(olt_name)
            sigs = _poll_onu_signals(olt_name, cfg, onu_iface)

        rx = sigs['onu_rx'] if sigs.get('onu_rx') is not None else sigs.get('olt_rx')
        tx = sigs['onu_tx'] if sigs.get('onu_tx') is not None else sigs.get('olt_tx')

        if rx is not None or tx is not None:
            from db import db_conn, execute as db_exec
            with db_conn() as conn:
                # Update most recent registration row for this ONU
                db_exec(conn,
                    'UPDATE registrations SET signal_rx=?, signal_tx=? '
                    'WHERE id=(SELECT id FROM (SELECT id FROM registrations '
                    '          WHERE onu_iface=? AND olt=? '
                    '          ORDER BY timestamp DESC LIMIT 1) AS _r)',
                    (rx, tx, onu_iface, olt_name))

        return jsonify({'ok': True, 'signals': sigs, 'rx': rx, 'tx': tx})
    except ValueError as e:
        if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA"):
            return jsonify({'error': str(e)}), 400
        return jsonify({'error': str(e)}), 500
    except Exception as e:
        if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA"):
            log.exception("save-signal RPC failed")
            return jsonify({'error': 'OLT service unavailable'}), 503
        return jsonify({'error': str(e)}), 500
