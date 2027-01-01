"""ONU diagnostics routes — /api/diag/"""
from olt_service.ownership import olt_rpc_route_enabled
from olt_service.diag_cache import (
    bypass_diag_cache,
    diag_cache,
    get_diag_cache_ttl,
    host_key,
    is_host_available,
    olt_states_key,
    port_offline_key,
    port_states_key,
    reuse_port_offline_from_olt,
    reuse_port_states_from_olt,
    reuse_telnet_offline_times,
    store_telnet_offline_times,
)
from olt_rpc.operations import validate_delete_selection
from olt_rpc.state import MAX_STATE_TIME_BATCH, olt_offline_by_idx
import os
import re
import logging
import uuid
log = logging.getLogger(__name__)

from flask import Blueprint, jsonify, request
from auth import login_required, admin_required
import snmp_first as _sf
from validators import safe_onu_iface as _safe_onu_iface, safe_olt_port as _safe_olt_port, canon_iface as _canon_iface
try:
    from app import safe_error
except ImportError:
    def safe_error(e): return str(e)
from olt_driver import olt_run, olt_run_write, get_olt_config, cmd as vcmd
from connection_manager import OltUnreachable
from parsers import (
    parse_onu_detail_info, parse_signals, parse_mac_table,
    parse_eth_interfaces, parse_onu_state, parse_port_signals, _mac_vendor,
    onu_status_from_history, OltOutputError,
)
from logger import audit, get_current_user

diag_bp = Blueprint('diag', __name__, url_prefix='/api/diag')


@diag_bp.before_request
def _fast_fail_dead_olt():
    """OLT признан dead/недоступным (TCP/23) → сразу ошибка, без SNMP-таймаутов (5–20 с)
    и telnet-попыток. Явные SNMP-инструменты (/snmp/*) не трогаем."""
    if request.method != 'POST' or '/snmp/' in request.path:
        return None
    # In service-owner mode the service owns reachability probes too. A Flask
    # preflight TCP probe would otherwise be an untracked transport bypass.
    if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
        return None
    d = request.get_json(silent=True)
    olt_name = d.get('olt') if isinstance(d, dict) else None
    if not isinstance(olt_name, str) or not olt_name.strip():
        olt_name = request.args.get('olt') or request.form.get('olt') or ''
    olt_name = olt_name.strip()
    if not olt_name:
        return None
    try:
        from connection_manager import host_is_down
        cfg = get_olt_config(olt_name)
        reason = host_is_down(cfg['host'], tcp_only=True)   # сбой логина ≠ dead
    except Exception:
        return None
    if reason:
        return jsonify({'error': f'OLT {olt_name} недоступна: {reason}'}), 503
    return None
_RE_ONU     = re.compile(r'^gpon-onu_(\d+/\d+/\d+):(\d+)$')
_RE_OLT_PORT = re.compile(r'^gpon-olt_\d+/\d+/\d+$')
_RE_IDX     = re.compile(r'^\d+/\d+/\d+:\d+$')


def _clean_idx_list(raw, max_items: int = MAX_STATE_TIME_BATCH) -> list[str]:
    if not isinstance(raw, list) or len(raw) > max_items:
        raise ValueError(f'idx_list: список до {max_items} элементов')
    out = []
    for item in raw:
        s = str(item).strip()
        if not _RE_IDX.fullmatch(s):
            raise ValueError(f'Некорректный индекс ONU: {s!r}')
        out.append(s)
    return out


def _validate_flap_ports(ports) -> list[str]:
    if (not isinstance(ports, list) or not 1 <= len(ports) <= 4 or
            any(str(p) not in {'1', '2', '3', '4'} for p in ports) or
            len({str(p) for p in ports}) != len(ports)):
        raise ValueError('ports must be a unique selection from 1, 2, 3, 4')
    return [str(p) for p in ports]


def _parse_bool_flag(val, name: str = 'flag') -> bool:
    if val is None or val == '':
        return False
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ('1', 'true', 'yes', 'on'):
            return True
        if low in ('0', 'false', 'no', 'off'):
            return False
    raise ValueError(f'{name} must be a boolean')


def _parse_eth_mode(raw_mode, raw_no_unlock=None) -> str:
    no_unlock = _parse_bool_flag(raw_no_unlock, 'no_unlock')
    if raw_mode is None or raw_mode == '':
        return 'lock' if no_unlock else 'flap'
    if not isinstance(raw_mode, str):
        raise ValueError('mode must be one of: flap, lock, unlock')
    mode = raw_mode.strip().lower()
    if mode not in ('flap', 'lock', 'unlock'):
        raise ValueError('mode must be one of: flap, lock, unlock')
    if no_unlock and mode != 'lock':
        raise ValueError('no_unlock=true conflicts with mode')
    return mode


def _no_cache_flag(data) -> bool:
    if not isinstance(data, dict):
        return False
    return _parse_bool_flag(data.get('no_cache'), 'no_cache')


def _raise_if_error(outs):
    """'ERROR:' от транспорта (OLT недоступна, обрыв) → OltOutputError."""
    bad = next((o for o in outs or [] if isinstance(o, str) and o.startswith('ERROR:')), None)
    if bad:
        raise OltOutputError(bad)


def _onu_parts(onu_addr: str):
    """Return (port_path, onu_id, olt_port) from gpon-onu_X/X/X:Y"""
    m = _RE_ONU.match(onu_addr)
    if not m:
        return None, None, None
    return m.group(1), m.group(2), f'gpon-olt_{m.group(1)}'


def _diag_rpc_error(exc: Exception, *, fallback_msg: str | None = None):
    """Map typed OLT RPC errors without masking missing ONUs as service outages."""
    from olt_rpc.adapter import OltRpcBadRequest, OltRpcNotFound, OltRpcOltUnreachable
    if isinstance(exc, OltRpcNotFound):
        return jsonify({'error': str(exc)}), 404
    if isinstance(exc, (OltRpcBadRequest, ValueError)):
        return jsonify({'error': str(exc)}), 400
    if isinstance(exc, OltRpcOltUnreachable):
        return jsonify({'error': str(exc)}), 503
    if fallback_msg is not None:
        return jsonify({'error': fallback_msg}), 503
    return jsonify({'error': safe_error(exc)}), 503


@diag_bp.post('/onu')
@login_required
def onu():
    d = request.json or {}
    olt_name = d.get('olt', '')
    onu_addr = d.get('onu_addr', '').strip()
    try:
        onu_addr = _safe_onu_iface(onu_addr)
        no_cache = _no_cache_flag(d)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if not olt_name or not onu_addr:
        return jsonify({'error': 'Укажите OLT и ONU'}), 400
    if not _RE_ONU.match(onu_addr):
        return jsonify({'error': f'Неверный формат: {onu_addr}  (ожидается gpon-onu_X/X/X:Y)'}), 400

    port_path, onu_id, olt_port = _onu_parts(onu_addr)
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            return jsonify(OltReadOnlyRpcAdapter(timeout=60.0).onu_aggregate(
                olt_name, onu_addr, **({'no_cache': True} if no_cache else {})))
        except Exception as e:
            return _diag_rpc_error(e)
    try:
        cfg = get_olt_config(olt_name)
        prompt   = cfg['prompt']
        host     = host_key(cfg, olt_name)[0]

        with bypass_diag_cache(no_cache), diag_cache.fetch(
            'onu',
            host,
            ('onu_aggregate', *host_key(cfg, olt_name), onu_addr),
            valid=lambda r: isinstance(r, dict) and not r.get('_not_found'),
            available=lambda: is_host_available(host),
        ) as slot:
            if slot.hit:
                payload = slot.value
            else:
                # Telnet is needed only for detail-info (auth history) and ETH link status.
                # Signals and MAC table: SNMP first, the Telnet command is added only as a fallback.
                signals   = _sf.onu_signals(cfg, onu_addr)
                snmp_macs = _sf.onu_macs(cfg, onu_addr)
                commands  = [(vcmd(cfg, 'detail_info',    onu=onu_addr), prompt),
                             (vcmd(cfg, 'eth_interfaces', onu=onu_addr), prompt)]
                if signals is None:
                    commands.append((vcmd(cfg, 'signal', onu=onu_addr), prompt))
                if snmp_macs is None:
                    commands.append((vcmd(cfg, 'mac_table', onu=onu_addr), prompt))
                outs = iter(olt_run(olt_name, commands, 30))
                detail_raw = next(outs, '')
                eth_raw    = next(outs, '')
                signal_raw = ''
                if signals is None:
                    signal_raw = next(outs, '')
                    signals    = parse_signals(signal_raw)
                if snmp_macs is not None:
                    macs = [{**m, 'vendor': _mac_vendor(m['mac']), 'source': 'snmp'} for m in snmp_macs]
                else:
                    macs = [{**m, 'vendor': _mac_vendor(m['mac']), 'source': 'telnet'}
                            for m in parse_mac_table(next(outs, ''))]

                info, history = parse_onu_detail_info(detail_raw)
                if info.get('_olt_error'):
                    payload = slot.set({'_not_found': True, 'error': f'OLT: {info["_olt_error"]}'})
                else:
                    eth_ifaces    = parse_eth_interfaces(eth_raw)
                    onu_status = onu_status_from_history(history, info)
                    offline_cause, port_summary = '', None
                    if onu_status['status'] not in ('working', 'unknown'):
                        offline_cause = onu_status['status']
                        sum_key = ('port_offline_summary', *host_key(cfg, olt_name), olt_port)
                        hit, cached_summary = diag_cache.get(
                            'port', host, sum_key, available=lambda: is_host_available(host))
                        if hit:
                            port_summary = cached_summary
                        else:
                            try:
                                from incidents import port_offline_summary
                                port_summary = port_offline_summary(
                                    cfg, olt_port, timeout=4.0, olt_name=olt_name)
                                if port_summary and get_diag_cache_ttl('port') > 0:
                                    diag_cache.put(host, sum_key, port_summary)
                            except Exception as _e:
                                log.debug(f'port_offline_summary: {_e}')
                    payload = slot.set({
                        'offline_cause': offline_cause,
                        'port_causes': port_summary,   # {total, causes, mass, ratio} | None
                        'mass_dying_gasp': bool(port_summary and port_summary.get('mass') == 'DyingGasp'),
                        'info': info, 'history': history, 'signals': signals,
                        'macs': macs, 'eth_ifaces': eth_ifaces,
                        'raw_detail': detail_raw, 'raw_signal': signal_raw,
                        'vendor': cfg['vendor'],
                        'onu_status': onu_status['status'],
                        'last_change': onu_status['last_change'],
                    })
        if payload.get('_not_found'):
            return jsonify({'error': payload['error']}), 404
        return jsonify(payload)
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/signal_poll')
@login_required
def signal_poll():
    d = request.json or {}
    olt_name = d.get('olt')
    onu_addr = d.get('onu_addr', '')
    try:
        if onu_addr:
            onu_addr = _safe_onu_iface(onu_addr)
        no_cache = _no_cache_flag(d)
    except ValueError as _e:
        return jsonify({'error': str(_e)}), 400
    if not _RE_ONU.match(onu_addr):
        return jsonify({'error': 'bad onu_addr'}), 400
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            return jsonify(OltReadOnlyRpcAdapter().signal_poll(
                olt_name, onu_addr, **({'no_cache': True} if no_cache else {})))
        except Exception as e:
            return jsonify({"error": safe_error(e)}), 503
    try:
        cfg = get_olt_config(olt_name)
        host = host_key(cfg, olt_name)[0]

        with bypass_diag_cache(no_cache), diag_cache.fetch(
            'onu',
            host,
            ('signal_poll', *host_key(cfg, olt_name), onu_addr),
            valid=lambda r: isinstance(r, dict) and bool(r.get('online') and r.get('signals')),
            available=lambda: is_host_available(host),
        ) as slot:
            if slot.hit:
                return jsonify(slot.value)
            sigs = _sf.onu_signals(cfg, onu_addr)            # SNMP first
            if sigs is not None:
                return jsonify(slot.set({'signals': sigs, 'online': bool(sigs), 'raw': ''}))
            outs = olt_run(olt_name, [(vcmd(cfg, 'signal', onu=onu_addr), cfg['prompt'])], 15)
            raw  = outs[0] if outs else ''
            sigs = parse_signals(raw)
            return jsonify(slot.set({'signals': sigs, 'online': bool(sigs), 'raw': raw}))
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/port_delete_onu')
@login_required
def port_delete_onu():
    """
    Delete one or more ONU from a PON port, or clear all.

    Body:
      olt      — OLT name
      olt_port — 'gpon-olt_1/1/2'
      onu_nums — list of ONU numbers to delete ['1','5','12']
      clear_all — bool: use 'clear' command instead of 'no onu N'
    """
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        return jsonify({'error': 'bad json'}), 400
    olt_name = d.get('olt', '')
    olt_port = d.get('olt_port', '')
    clear_all = d.get('clear_all', False)
    if not isinstance(olt_name, str) or not olt_name.strip() or not olt_port:
        return jsonify({'error': 'olt и olt_port обязательны'}), 400
    try:
        olt_port = _safe_olt_port(olt_port)      # accepts gpon-olt_ and gpon_olt-
    except ValueError:
        return jsonify({'error': 'Неверный формат olt_port'}), 400
    try:
        onu_nums = [str(n) for n in validate_delete_selection(d.get('onu_nums', []), clear_all)]
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
        operation_id = d.get('operation_id') or uuid.uuid4().hex
        if not isinstance(operation_id, str) or not re.fullmatch(
                r'[A-Za-z0-9][A-Za-z0-9_.:-]{7,95}', operation_id):
            return jsonify({'error': 'invalid operation_id'}), 400
        user = get_current_user()
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=90.0).onu_delete({
                'olt': olt_name, 'olt_port': olt_port,
                'onu_nums': onu_nums,
                'clear_all': clear_all, 'user': user,
                'operation_id': operation_id,
            })
        except Exception:
            return jsonify({'error': 'OLT service unavailable; verify ONU state before retry',
                            'operation_id': operation_id, 'state': 'uncertain'}), 503
        if result.get('state') != 'completed':
            return jsonify({'error': result.get('message', 'delete outcome is uncertain; verify OLT state'),
                            'operation_id': operation_id,
                            'state': result.get('state', 'uncertain')}), 409
        return jsonify({'ok': True, 'result': result.get('deleted'),
                        'raw': result.get('output', ''),
                        'operation_id': operation_id})

    try:
        cfg  = get_olt_config(olt_name)
        p    = cfg['prompt']
        C    = vcmd(cfg, 'conf_t')

        if clear_all:
            cmds = [
                (C,           p),
                (f'interface {olt_port}', p),
                ('clear',     p),
                ('!',         p),
                ('exit',      p),
            ]
        else:
            no_cmds = [(f'no onu {n}', p) for n in onu_nums]
            cmds = (
                [(C, p), (f'interface {olt_port}', p)]
                + no_cmds
                + [('!', p), ('exit', p)]
            )

        from snmp import deleted_sn_note
        sns = deleted_sn_note(cfg, olt_port, None if clear_all else onu_nums)
        outs = olt_run_write(olt_name, cmds, 30, checked=True)
        _raise_if_error(outs)
        raw  = '\n'.join(outs)

        user = get_current_user()
        detail = 'clear_all' if clear_all else f'onu_nums={onu_nums}'
        audit(user, 'delete_onu', olt_name, f'port={olt_port} {detail}{sns}')

        if clear_all:
            result = f'Все ONU с порта {olt_port} удалены'
        else:
            result = f'Удалено {len(onu_nums)} ONU с порта {olt_port}: {", ".join(onu_nums)}'
        return jsonify({'ok': True, 'result': result, 'raw': raw})
    except OltUnreachable as e:
        return jsonify({'error': str(e)}), 503
    except (OltOutputError, TimeoutError, ConnectionError) as e:
        log.warning(f'delete_onu {olt_name} failed: {e!r}')
        return jsonify({'error': f'OLT: {e}'}), 502
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


def _port_states_any(olt_name: str, cfg: dict, olt_port: str) -> list:
    """ONU states of a PON port: OLT cache reuse, then SNMP first, Telnet as fallback."""
    reused = reuse_port_states_from_olt(cfg, olt_port, olt_name)
    if reused is not None:
        return reused
    host = host_key(cfg, olt_name)[0]

    with diag_cache.fetch(
        'port',
        host,
        port_states_key(cfg, olt_port, olt_name),
        valid=lambda r: isinstance(r, list),
        available=lambda: is_host_available(host),
    ) as slot:
        if slot.hit:
            return slot.value
        states = _sf.port_states(cfg, olt_port)
        if states is not None:
            return slot.set(states)
        from olt_driver import cmd as _vcmd, olt_run as _olt_run

        p = cfg['prompt']
        outs = _olt_run(olt_name, [(_vcmd(cfg, 'onu_state', olt_port=olt_port), p)], 30)
        raw = outs[0] if outs else ''
        states = parse_onu_state(raw, '', strict=True)
        if not states:
            return slot.set([])
        community = _sf.community_of(cfg)
        if community:
            try:
                from snmp import get_port_onus_snmp_sync
                snmp_onus = get_port_onus_snmp_sync(cfg['host'], community, olt_port, timeout=5.0)
                sn_map = {o['lead']: o['sn'] for o in snmp_onus}
                if sn_map:
                    for s_ in states:
                        try:
                            lead = int(str(s_.get('idx', '')).rsplit(':', 1)[-1])
                            if lead in sn_map:
                                s_['sn'] = sn_map[lead]
                        except Exception:
                            pass
                    return slot.set(states)
            except Exception as e:
                log.debug(f'port_state SNMP SN: {e}')
        outs2 = _olt_run(olt_name, [(_vcmd(cfg, 'baseinfo', olt_port=olt_port), p)], 30)
        return slot.set(parse_onu_state(raw, outs2[0] if outs2 else ''))


@diag_bp.post('/port_state')
@login_required
def port_state():
    d = request.json or {}
    olt_name = d.get('olt')
    onu_addr = d.get('onu_addr', '')
    try:
        if onu_addr:
            onu_addr = _safe_onu_iface(onu_addr)
        no_cache = _no_cache_flag(d)
    except ValueError as _e:
        return jsonify({'error': str(_e)}), 400
    _, _, olt_port = _onu_parts(onu_addr)
    if not olt_port:
        return jsonify({'error': 'bad onu_addr'}), 400
    if olt_rpc_route_enabled("OLT_RPC_STATE_DIAGNOSTICS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=45.0).port_state(
                olt_name, olt_port, **({'no_cache': True} if no_cache else {}))
            return jsonify({'states': result.get('states', [])})
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        except Exception:
            log.exception("port state RPC failed")
            return jsonify({'error': 'OLT service unavailable'}), 503
    try:
        cfg = get_olt_config(olt_name)
        with bypass_diag_cache(no_cache):
            return jsonify({'states': _port_states_any(olt_name, cfg, olt_port)})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/port_signals')
@login_required
def port_signals():
    d = request.json or {}
    olt_name = d.get('olt')
    onu_addr = d.get('onu_addr', '')
    try:
        if onu_addr:
            onu_addr = _safe_onu_iface(onu_addr)
        no_cache = _no_cache_flag(d)
    except ValueError as _e:
        return jsonify({'error': str(_e)}), 400
    _, _, olt_port = _onu_parts(onu_addr)
    if not olt_port:
        return jsonify({'error': 'bad onu_addr'}), 400
    if olt_rpc_route_enabled("OLT_RPC_STATE_DIAGNOSTICS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=45.0).port_signals(
                olt_name, olt_port, **({'no_cache': True} if no_cache else {}))
            return jsonify({'entries': result.get('entries', []),
                            'source': result.get('source', '')})
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        except Exception:
            log.exception("port signals RPC failed")
            return jsonify({'error': 'OLT service unavailable'}), 503
    try:
        cfg       = get_olt_config(olt_name)
        community = cfg.get('community', '')
        host      = host_key(cfg, olt_name)[0]

        with bypass_diag_cache(no_cache), diag_cache.fetch(
            'port',
            host,
            ('port_signals', *host_key(cfg, olt_name), olt_port),
            valid=lambda r: isinstance(r, dict) and bool(r.get('entries')),
            available=lambda: is_host_available(host),
        ) as slot:
            if slot.hit:
                return jsonify(slot.value)
            # SNMP-first for ZTE
            if community and cfg.get('vendor', 'zte') in ('zte', 'zte_c620'):
                try:
                    from snmp import snmp_port_signals_sync, get_port_onus_snmp_sync
                    entries = snmp_port_signals_sync(cfg['host'], community, olt_port, timeout=20.0)
                    log.info(f'port_signals SNMP {olt_port}: {len(entries)} entries, first={entries[0] if entries else None}')
                    if entries:
                        # Enrich with SN
                        snmp_onus = get_port_onus_snmp_sync(cfg['host'], community, olt_port, timeout=5.0)
                        sn_map = {o['lead']: o['sn'] for o in snmp_onus}
                        for e in entries:
                            try:
                                lead = int(str(e.get('onu_iface', '')).rsplit(':', 1)[-1])
                                if lead in sn_map:
                                    e['sn'] = sn_map[lead]
                            except Exception:
                                pass
                        return jsonify(slot.set({'entries': entries, 'source': 'snmp'}))
                except Exception as e:
                    log.warning(f'port_signals SNMP error: {e}, falling back to telnet')

            # Telnet fallback
            outs = olt_run(olt_name, [(vcmd(cfg, 'port_signal_rx', olt_port=olt_port), cfg['prompt'])], 30)
            entries = parse_port_signals(outs[0] if outs else '')
            return jsonify(slot.set({'entries': entries, 'source': 'telnet'}))
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/port_action')
@login_required
def port_action():
    d = request.json or {}
    olt_name = d.get('olt')
    action   = d.get('action')
    onu_addr = d.get('onu_addr', '')
    if onu_addr:
        try: onu_addr = _safe_onu_iface(onu_addr)
        except ValueError as _e: return jsonify({'error': str(_e)}), 400
    ports    = d.get('ports', [])
    user     = get_current_user()

    _, onu_id, olt_port = _onu_parts(onu_addr)

    if action == 'flap' and olt_rpc_route_enabled("OLT_RPC_ROUTING"):
        if not isinstance(olt_name, str) or not olt_name.strip() or not onu_addr:
            return jsonify({'error': 'olt and onu_addr are required'}), 400
        try:
            ports = _validate_flap_ports(ports)
            mode = _parse_eth_mode(d.get('mode'), d.get('no_unlock'))
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        operation_id = (d.get('operation_id') or uuid.uuid4().hex)
        if not isinstance(operation_id, str) or not re.fullmatch(
                r'[A-Za-z0-9][A-Za-z0-9_.:-]{7,95}', operation_id):
            return jsonify({'error': 'invalid operation_id'}), 400
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=120.0).onu_flap({
                'olt': olt_name, 'onu_addr': onu_addr, 'ports': ports,
                'mode': mode,
                'user': user, 'operation_id': operation_id,
            })
        except Exception:
            return jsonify({'error': 'OLT service unavailable; verify ONU Ethernet port state',
                            'operation_id': operation_id, 'state': 'uncertain'}), 503
        if result.get('state') != 'completed':
            fallback = {
                'lock': 'eth lock outcome is uncertain',
                'unlock': 'eth unlock outcome is uncertain',
                'flap': 'flap outcome is uncertain',
            }[mode]
            return jsonify({'error': result.get('message', fallback),
                            'operation_id': operation_id,
                            'state': result.get('state', 'uncertain')}), 409
        return jsonify({'result': result.get('result', ''),
                        'operation_id': operation_id})

    if olt_rpc_route_enabled("OLT_RPC_ROUTING"):
        allowed_actions = {
            'disable_onu', 'enable_onu', 'shutdown_onu', 'no_shutdown_onu',
            'shutdown', 'enable', 'reset', 'reboot', 'delete', 'save',
        }
        if action not in allowed_actions:
            return jsonify({'error': f'Неизвестное действие: {action}'}), 400
        if not isinstance(olt_name, str) or not olt_name.strip() or not onu_addr:
            return jsonify({'error': 'olt and onu_addr are required'}), 400
        operation_id = d.get('operation_id') or uuid.uuid4().hex
        if not isinstance(operation_id, str) or not re.fullmatch(
                r'[A-Za-z0-9][A-Za-z0-9_.:-]{7,95}', operation_id):
            return jsonify({'error': 'invalid operation_id'}), 400
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter().onu_action({
                'olt': olt_name, 'onu_addr': onu_addr, 'action': action,
                'user': user, 'operation_id': operation_id,
            })
        except Exception:
            return jsonify({'error': 'OLT service unavailable; verify ONU/port state before retry',
                            'operation_id': operation_id, 'state': 'uncertain'}), 503
        if result.get('state') != 'completed':
            return jsonify({'error': result.get('message', 'action outcome is uncertain; verify OLT state'),
                            'operation_id': operation_id,
                            'state': result.get('state', 'uncertain')}), 409
        return jsonify({'result': result.get('result', ''),
                        'operation_id': operation_id})

    try:
        cfg = get_olt_config(olt_name)
        # Flap handled separately — needs server-side pause between lock/unlock
        if action == 'flap':
            if not onu_addr or not ports:
                return jsonify({'error': 'onu_addr and ports required'}), 400
            try:
                ports = _validate_flap_ports(ports)
                mode = _parse_eth_mode(d.get('mode'), d.get('no_unlock'))
            except ValueError as exc:
                return jsonify({'error': str(exc)}), 400
            result = _flap_ports(olt_name, cfg, onu_addr, ports, mode=mode)
            if mode == 'lock':
                audit(user, 'port_action:eth_lock', olt_name,
                      f'onu={onu_addr} ports={ports} mode=lock')
            elif mode == 'unlock':
                audit(user, 'port_action:eth_unlock', olt_name,
                      f'onu={onu_addr} ports={ports} mode=unlock')
            else:
                audit(user, 'port_action:flap', olt_name,
                      f'onu={onu_addr} ports={ports} pause=1s')
            return jsonify({'result': result})
        cmds = _build_action_cmds(cfg, action, onu_addr, olt_port, onu_id, ports)
        if cmds is None:
            return jsonify({'error': f'Неизвестное действие: {action}'}), 400
        # checked=True: отказ OLT («Invalid input», %Error…) и таймаут ожидания приглашения
        # поднимаются как ошибка, а не молча превращаются в «выполнено».
        log.info(f'port_action {action} {olt_name} onu={onu_addr!r} commands={len(cmds)}')
        outs = olt_run_write(olt_name, cmds, 90 if action == 'save' else 30, checked=True)
        _raise_if_error(outs)
        audit(user, f'port_action:{action}', olt_name,
              f'onu={onu_addr}' + (f' ports={ports}' if ports else ''))
        return jsonify({'result': '\n'.join(o for o in outs if o)})
    except OltUnreachable as e:
        audit(user, f'port_action:{action}', olt_name,
              f'onu={onu_addr}', result=f'error: {e}')
        return jsonify({'error': str(e)}), 503
    except (OltOutputError, TimeoutError, ConnectionError) as e:
        log.warning(f'port_action {action} {olt_name} onu={onu_addr!r} failed: {e!r}')
        audit(user, f'port_action:{action}', olt_name,
              f'onu={onu_addr}', result=f'error: {e}')
        return jsonify({'error': f'OLT: {e}'}), 502
    except Exception as e:
        log.exception(f'port_action {action} {olt_name} onu={onu_addr!r}')
        audit(user, f'port_action:{action}', olt_name,
              f'onu={onu_addr}', result=f'error: {e}')
        return jsonify({'error': safe_error(e)}), 500


def _build_action_cmds(cfg, action, onu_addr, olt_port, onu_id, ports):
    """Build command list for port actions, vendor-aware."""
    v = cfg['vendor']
    C = '(config)#' if v != 'huawei' else 'config'
    G = 'pon-onu-mng'
    p = cfg['prompt']
    if v == 'zte_c620':
        C = G = p       # C620 sub-mode prompt names unverified → generic '#'
    conf = vcmd(cfg, 'conf_t')

    if action == 'disable_onu' and onu_addr:
        # disable on gpon-onu interface (not shutdown)
        return [(conf, C), (f'interface {onu_addr}', p),
                ('disable', p), ('!', p), ('exit', p)]
    if action == 'enable_onu' and onu_addr:
        # enable on gpon-onu interface
        return [(conf, C), (f'interface {onu_addr}', p),
                ('enable', p), ('!', p), ('exit', p)]
    if action == 'shutdown_onu' and onu_addr:
        # shutdown on gpon-onu interface
        return [(conf, C), (f'interface {onu_addr}', p),
                ('shutdown', p), ('!', p), ('exit', p)]
    if action == 'no_shutdown_onu' and onu_addr:
        # no shutdown on gpon-onu interface
        return [(conf, C), (f'interface {onu_addr}', p),
                ('no shutdown', p), ('!', p), ('exit', p)]
    if action == 'shutdown' and olt_port:
        return [(conf, C), (f'interface {olt_port}', p),
                ('shutdown', p), ('!', p), ('exit', p)]
    if action == 'enable' and olt_port:
        return [(conf, C), (f'interface {olt_port}', p),
                ('no shutdown', p), ('!', p), ('exit', p)]
    if action == 'reset' and olt_port:
        return [(conf, C), (f'interface {olt_port}', p),
                ('reset', p), ('!', p), ('exit', p)]
    if action == 'reboot' and onu_addr:
        return [(conf, C), (f'pon-onu-mng {onu_addr}', G),
                ('reboot', 'yes/no'), ('yes', G), ('!', p), ('exit', p)]
    if action == 'delete' and olt_port and onu_id:
        return [(conf, C), (f'interface {olt_port}', p),
                (f'no onu {onu_id}', p), ('!', p), ('exit', p)]
    if action == 'save':
        return [(vcmd(cfg, 'write'), p)]
    return None


def _flap_ports(olt_name: str, cfg: dict, onu_addr: str, ports: list,
                pause: int = 1, no_unlock: bool = False,
                mode: str | None = None) -> str:
    """Manage ETH port state: 'flap' (lock->1s->unlock), 'lock', or 'unlock'."""
    import time as _time
    effective_mode = mode if mode is not None else ('lock' if no_unlock else 'flap')
    if effective_mode not in ('flap', 'lock', 'unlock'):
        raise ValueError('mode must be one of: flap, lock, unlock')
    v = cfg['vendor']
    C = '(config)#' if v != 'huawei' else 'config'
    G = 'pon-onu-mng'
    p = cfg['prompt']
    if v == 'zte_c620':
        C = G = p
    conf = vcmd(cfg, 'conf_t')

    lock_cmds = [(conf, C), (f'pon-onu-mng {onu_addr}', G)]
    for port in ports:
        lock_cmds.append((f'interface eth eth_0/{port} state lock', G))
    lock_cmds += [('!', p), ('exit', p)]

    unlock_cmds = [(conf, C), (f'pon-onu-mng {onu_addr}', G)]
    for port in ports:
        unlock_cmds.append((f'interface eth eth_0/{port} state unlock', G))
    unlock_cmds += [('!', p), ('exit', p)]

    out1, lock_err = [], None
    if effective_mode != 'unlock':
        log.info(f'{effective_mode} {onu_addr} ports={ports}: locking...')
        try:
            out1 = olt_run_write(olt_name, lock_cmds, 30, checked=True)
            _raise_if_error(out1)
        except (OltOutputError, TimeoutError, ConnectionError) as e:
            if effective_mode == 'lock':
                log.warning(f'eth lock {onu_addr} failed: {e!r}')
                raise
            lock_err = e        # lock мог примениться частично — unlock выполняем всё равно
            log.warning(f'flap {onu_addr} lock failed: {e!r}')
        log.info(f'{effective_mode} {onu_addr} lock result: {str(out1)[:200]}')
        if effective_mode == 'lock':
            return '\n'.join(o for o in (out1 or []) if o)
        _time.sleep(1)

    out2 = olt_run_write(olt_name, unlock_cmds, 30, checked=True)
    _raise_if_error(out2)
    log.info(f'{effective_mode} {onu_addr} unlock result: {str(out2)[:200]}')
    if lock_err:
        raise lock_err
    return '\n'.join(o for o in (out1 or []) + (out2 or []) if o)


@diag_bp.post('/onu_interface')
@login_required
def onu_interface():
    """sh interface <onu> — rates/bandwidth for ONU interface"""
    d = request.json or {}
    olt_name = d.get('olt'); onu_addr = d.get('onu_addr', '')
    try:
        if onu_addr:
            onu_addr = _safe_onu_iface(onu_addr)
        no_cache = _no_cache_flag(d)
    except ValueError as _e:
        return jsonify({'error': str(_e)}), 400
    onu_addr = _canon_iface(onu_addr)
    if not _RE_ONU.match(onu_addr): return jsonify({'error': 'bad onu_addr'}), 400
    if olt_rpc_route_enabled("OLT_RPC_STATE_DIAGNOSTICS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=30.0).onu_interface(
                olt_name, onu_addr, **({'no_cache': True} if no_cache else {}))
            raw = result.get('raw', '')
            return jsonify({'raw': raw, 'stats': _parse_interface_stats(raw)})
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        except Exception:
            log.exception("ONU interface RPC failed")
            return jsonify({'error': 'OLT service unavailable'}), 503
    try:
        cfg  = get_olt_config(olt_name)
        host = host_key(cfg, olt_name)[0]

        with bypass_diag_cache(no_cache), diag_cache.fetch(
            'onu',
            host,
            ('interface', *host_key(cfg, olt_name), onu_addr),
            valid=lambda r: bool(r.get('raw')) and not str(r.get('raw', '')).startswith('ERROR:'),
            available=lambda: is_host_available(host),
        ) as slot:
            if slot.hit:
                res = slot.value
            else:
                outs = olt_run(olt_name, [(f'sh interface {onu_addr}', cfg['prompt'])], 20)
                res = slot.set({'raw': outs[0] if outs else ''})
        raw = res.get('raw', '')
        return jsonify({'raw': raw, 'stats': _parse_interface_stats(raw)})
    except Exception as e: return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/port_interface')
@login_required
def port_interface():
    """
    OLT port interface stats via telnet (sh interface gpon-olt_X/X/X).
    Telnet gives rates, peaks, drops — richer than SNMP counters.
    """
    d = request.json or {}
    olt_name = d.get('olt'); onu_addr = d.get('onu_addr', '')
    try:
        if onu_addr:
            onu_addr = _safe_onu_iface(onu_addr)
        no_cache = _no_cache_flag(d)
    except ValueError as _e:
        return jsonify({'error': str(_e)}), 400
    _, _, olt_port = _onu_parts(onu_addr)
    if not olt_port:
        return jsonify({'error': 'bad onu_addr'}), 400
    if olt_rpc_route_enabled("OLT_RPC_STATE_DIAGNOSTICS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=30.0).port_interface(
                olt_name, olt_port, **({'no_cache': True} if no_cache else {}))
            raw = result.get('raw', '')
            return jsonify({'raw': raw, 'stats': _parse_interface_stats(raw, port=True),
                            'source': 'telnet'})
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        except Exception:
            log.exception("OLT port interface RPC failed")
            return jsonify({'error': 'OLT service unavailable'}), 503
    try:
        cfg  = get_olt_config(olt_name)
        host = host_key(cfg, olt_name)[0]

        with bypass_diag_cache(no_cache), diag_cache.fetch(
            'port',
            host,
            ('interface', *host_key(cfg, olt_name), olt_port),
            valid=lambda r: bool(r.get('raw')) and not str(r.get('raw', '')).startswith('ERROR:'),
            available=lambda: is_host_available(host),
        ) as slot:
            if slot.hit:
                res = slot.value
            else:
                outs = olt_run(olt_name, [(f'sh interface {olt_port}', cfg['prompt'])], 20)
                res = slot.set({'raw': outs[0] if outs else ''})
        raw  = res.get('raw', '')
        return jsonify({'raw': raw,
                        'stats': _parse_interface_stats(raw, port=True),
                        'source': 'telnet'})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


def _parse_vport_idx(raw_val) -> int:
    """Validate optional vport index (1..64, default 1)."""
    if raw_val in (None, ''):
        return 1
    idx = int(raw_val)
    if not (1 <= idx <= 64):
        raise ValueError('vport_idx должен быть от 1 до 64')
    return idx


@diag_bp.post('/onu_config')
@login_required
def onu_config():
    """sh onu running config <onu> (and vport config for ZTE C620)."""
    import olt_driver as _od

    d = request.json or {}
    olt_name = d.get('olt'); onu_addr = d.get('onu_addr', '')
    try:
        if onu_addr:
            onu_addr = _safe_onu_iface(onu_addr)
        no_cache = _no_cache_flag(d)
    except ValueError as _e:
        return jsonify({'error': str(_e)}), 400
    onu_addr = _canon_iface(onu_addr)
    if not _RE_ONU.match(onu_addr): return jsonify({'error': 'bad onu_addr'}), 400
    try:
        vport_idx = _parse_vport_idx(d.get('vport_idx'))
    except (TypeError, ValueError):
        return jsonify({'error': 'Некорректный vport_idx (ожидается 1..64)'}), 400
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            return jsonify(OltReadOnlyRpcAdapter().onu_config(
                olt_name, onu_addr, vport_idx, **({'no_cache': True} if no_cache else {})))
        except Exception as e:
            return jsonify({"error": safe_error(e)}), 503
    try:
        cfg = _od.get_olt_config(olt_name)
        host = host_key(cfg, olt_name)[0]

        with bypass_diag_cache(no_cache), diag_cache.fetch(
            'onu',
            host,
            ('onu_config', *host_key(cfg, olt_name), onu_addr, vport_idx),
            valid=lambda r: bool(r.get('raw')) and not str(r.get('raw', '')).startswith('ERROR:'),
            available=lambda: is_host_available(host),
        ) as slot:
            if slot.hit:
                return jsonify(slot.value)
            if cfg['vendor'] == 'zte_c620':
                vport = _od.onu_to_vport(onu_addr, vport_idx)
                # interface gpon_onu + pon-onu-mng ('$'-terminated) and vport (service-port)
                outs = _od.olt_run(
                    olt_name,
                    [
                        (_od.cmd(cfg, 'run_onu', onu=onu_addr), cfg['prompt']),
                        (_od.cmd(cfg, 'run_vport', onu=onu_addr, vport_idx=vport_idx), cfg['prompt']),
                    ],
                    20,
                )
                raw = '\n'.join(o for o in outs if o and o.strip())
                return jsonify(slot.set({'raw': raw, 'vport': vport, 'vport_idx': vport_idx, 'is_c620': True}))
            outs = _od.olt_run(olt_name, [(f'sh onu running config {onu_addr}', cfg['prompt'])], 15)
            return jsonify(slot.set({'raw': outs[0] if outs else '', 'is_c620': False}))
    except Exception as e: return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/iface_config')
@login_required
def iface_config():
    """sh running interface <onu>"""
    d = request.json or {}
    olt_name = d.get('olt'); onu_addr = d.get('onu_addr', '')
    try:
        if onu_addr:
            onu_addr = _safe_onu_iface(onu_addr)
        no_cache = _no_cache_flag(d)
    except ValueError as _e:
        return jsonify({'error': str(_e)}), 400
    onu_addr = _canon_iface(onu_addr)
    if not _RE_ONU.match(onu_addr): return jsonify({'error': 'bad onu_addr'}), 400
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            return jsonify(OltReadOnlyRpcAdapter().iface_config(
                olt_name, onu_addr, **({'no_cache': True} if no_cache else {})))
        except Exception as e:
            return jsonify({"error": safe_error(e)}), 503
    try:
        cfg  = get_olt_config(olt_name)
        host = host_key(cfg, olt_name)[0]

        with bypass_diag_cache(no_cache), diag_cache.fetch(
            'onu',
            host,
            ('iface_config', *host_key(cfg, olt_name), onu_addr),
            valid=lambda r: bool(r.get('raw')) and not str(r.get('raw', '')).startswith('ERROR:'),
            available=lambda: is_host_available(host),
        ) as slot:
            if slot.hit:
                return jsonify(slot.value)
            if cfg['vendor'] == 'zte_c620':
                outs = olt_run(olt_name, [(vcmd(cfg, 'run_onu', onu=onu_addr), cfg['prompt'])], 15)
            else:
                outs = olt_run(olt_name, [(f'sh running interface {onu_addr}', cfg['prompt'])], 15)
            return jsonify(slot.set({'raw': outs[0] if outs else ''}))
    except Exception as e: return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/apply_cfg')
@login_required
def apply_cfg():
    """Apply interface, vport (ZTE C620), and/or pon-onu-mng commands to an ONU.

    Body:
      olt, onu_addr,
      iface_cmds   — newline-separated lines for 'interface <onu>' section
      vport_cmds   — newline-separated lines for 'interface vport-X/X/X.N:<vport_idx>' (C620)
      vport_idx    — optional vport index (1..64, default 1)
      pon_mng_cmds — newline-separated lines for 'pon-onu-mng <onu>' section
      do_write     — bool, whether to run 'write' after applying
    """
    import olt_driver as _od

    d = request.json or {}
    olt_name = (d.get('olt') or '').strip()
    onu_addr = (d.get('onu_addr') or '').strip()
    iface_lines   = [l.strip() for l in (d.get('iface_cmds') or '').splitlines() if l.strip()]
    vport_lines   = [l.strip() for l in (d.get('vport_cmds') or '').splitlines() if l.strip()]
    pon_mng_lines = [l.strip() for l in (d.get('pon_mng_cmds') or '').splitlines() if l.strip()]
    do_write = bool(d.get('do_write', False))

    if not olt_name or not onu_addr:
        return jsonify({'error': 'olt and onu_addr required'}), 400
    if not iface_lines and not vport_lines and not pon_mng_lines:
        return jsonify({'error': 'Нет команд для применения'}), 400
    try:        # управляющие символы и команды управления устройством (reload, username, ...)
        from cli_safe import check_cli_line
        iface_lines   = [check_cli_line(l, 'iface_cmds')   for l in iface_lines]
        vport_lines   = [check_cli_line(l, 'vport_cmds')   for l in vport_lines]
        pon_mng_lines = [check_cli_line(l, 'pon_mng_cmds') for l in pon_mng_lines]
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    try:
        vport_idx = _parse_vport_idx(d.get('vport_idx'))
    except (TypeError, ValueError):
        return jsonify({'error': 'Некорректный vport_idx (ожидается 1..64)'}), 400
    try:
        onu_addr = _safe_onu_iface(onu_addr)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if not _RE_ONU.match(onu_addr):
        return jsonify({'error': 'bad onu_addr'}), 400

    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=120.0).apply_cfg({
                "olt": olt_name, "onu": onu_addr,
                "iface_cmds": "\n".join(iface_lines),
                "vport_cmds": "\n".join(vport_lines),
                "pon_mng_cmds": "\n".join(pon_mng_lines),
                "vport_idx": vport_idx, "do_write": do_write,
            })
            from logger import audit, get_current_user
            audit(get_current_user(), 'apply_cfg', olt_name,
                  f'{onu_addr} iface={len(iface_lines)} vport={len(vport_lines)} pon={len(pon_mng_lines)} write={do_write}')
            return jsonify(result)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        except Exception as e:
            return jsonify({"error": safe_error(e)}), 503

    try:
        cfg  = _od.get_olt_config(olt_name)
        if vport_lines and cfg['vendor'] != 'zte_c620':
            return jsonify({'error': 'Редактирование vport поддерживается только для ZTE C620'}), 400
        p    = cfg['prompt']
        C    = '(config)#'
        G    = 'pon-onu-mng'
        if cfg['vendor'] == 'zte_c620':
            C = G = p

        cmds = [(_od.cmd(cfg, 'conf_t') or 'conf t', C)]

        if iface_lines:
            cmds.append((f'interface {onu_addr}', p))
            for line in iface_lines:
                cmds.append((line, p))
            cmds.append(('!', p))

        vport = ''
        if vport_lines:
            vport = _od.onu_to_vport(onu_addr, vport_idx)
            cmds.append((f'interface {vport}', p))
            for line in vport_lines:
                cmds.append((line, p))
            cmds.append(('!', p))

        if pon_mng_lines:
            cmds.append((f'pon-onu-mng {onu_addr}', G))
            for line in pon_mng_lines:
                cmds.append((line, G))
            cmds.append(('!', p))

        cmds.append(('exit', p))

        if do_write:
            write_cmd = _od.cmd(cfg, 'write')
            cmds.append((write_cmd, p))
        outs = _od.olt_run_write(olt_name, cmds, 90 if do_write else 30, checked=True)
        _raise_if_error(outs)

        from logger import audit, get_current_user
        audit(get_current_user(), 'apply_cfg', olt_name,
              f'{onu_addr} iface={len(iface_lines)} vport={len(vport_lines)} pon={len(pon_mng_lines)} write={do_write}')

        return jsonify({'raw': '\n'.join(o for o in outs if o), 'ok': True, 'vport': vport})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/olt_clock')
@login_required
def olt_clock():
    """show clock + set clock to current time"""
    d = request.json or {}
    olt_name = d.get('olt'); action = d.get('action', 'show')
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            return jsonify(OltReadOnlyRpcAdapter().olt_clock(olt_name, action))
        except Exception as e:
            return jsonify({"error": safe_error(e)}), 503
    try:
        cfg = get_olt_config(olt_name); p = cfg['prompt']
        if action == 'set':
            import time as _time, datetime as _dt
            lt = _time.localtime()
            now = _dt.datetime(lt.tm_year, lt.tm_mon, lt.tm_mday,
                               lt.tm_hour, lt.tm_min, lt.tm_sec)
            ts = now.strftime('%H:%M:%S %b ') + str(now.day) + now.strftime(' %Y')
            log.info(f'clock set requested for {olt_name}')
            with diag_cache.barrier(host_key(cfg, olt_name)[0]):
                outs = olt_run(olt_name, [(f'clock set {ts}', p)], 10)
        else:
            outs = olt_run(olt_name, [('show clock', p)], 10)
        return jsonify({'raw': outs[0] if outs else ''})
    except Exception as e: return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/olt_vlan')
@login_required
def olt_vlan():
    from validators import safe_vlan_id
    d = request.get_json(silent=True)
    if not isinstance(d, dict) or not isinstance(d.get('olt'), str) or not d['olt'].strip():
        return jsonify({'error': 'Выберите OLT'}), 400
    name = d['olt'].strip()
    try:
        vlan = safe_vlan_id(d.get('vlan'))
        no_cache = _no_cache_flag(d)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            return jsonify(OltReadOnlyRpcAdapter().olt_vlan(
                name, vlan, **({'no_cache': True} if no_cache else {})))
        except Exception as exc:
            return _diag_rpc_error(exc)
    try:
        from olt_driver import read_olt_vlan
        with bypass_diag_cache(no_cache):
            return jsonify(read_olt_vlan(name, vlan))
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    except OltOutputError as exc:
        return jsonify({'error': str(exc)}), 502
    except Exception as exc:
        return jsonify({'error': safe_error(exc)}), 503


@diag_bp.post('/olt_uptime')
@login_required
def olt_uptime():
    """
    OLT uptime — SNMP first (sysUpTime, single GET, fast),
    falls back to telnet 'sh system-group' if SNMP fails or community missing.
    """
    d = request.json or {}
    olt_name = d.get('olt')
    try:
        no_cache = _no_cache_flag(d)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            return jsonify(OltReadOnlyRpcAdapter().olt_uptime(
                olt_name, **({'no_cache': True} if no_cache else {})))
        except Exception as e:
            return jsonify({"error": safe_error(e)}), 503
    try:
        cfg = get_olt_config(olt_name)
        host = host_key(cfg, olt_name)[0]

        with bypass_diag_cache(no_cache), diag_cache.fetch(
            'olt',
            host,
            ('olt_uptime', *host_key(cfg, olt_name)),
            valid=lambda r: isinstance(r, dict) and r.get('uptime') not in (None, '', 'N/A'),
            available=lambda: is_host_available(host),
        ) as slot:
            if slot.hit:
                return jsonify(slot.value)
            community = cfg.get('community', '')
            if community:
                from snmp import snmp_uptime_sync
                result = snmp_uptime_sync(cfg['host'], community, timeout=5.0)
                if 'error' not in result:
                    return jsonify(slot.set({'raw': result['uptime_str'],
                                             'uptime': result['uptime_str'],
                                             'source': 'snmp'}))
            # Telnet fallback
            outs = olt_run(olt_name, [('sh system-group', cfg['prompt'])], 10)
            raw  = outs[0] if outs else ''
            import re as _re
            m = _re.search(r'Started before:\s*(.+)', raw)
            return jsonify(slot.set({'raw': raw,
                                     'uptime': m.group(1).strip() if m else 'N/A',
                                     'source': 'telnet'}))
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/olt_signals')
@login_required
def olt_signals_all():
    """OLT TX signals for all active GPON ports (like diag.py olt_signals)"""
    import re as _re
    _RE_CARD = _re.compile(
        r'^\s*(\d+)\s+(\d+)\s+(\d+)\s+(\S+)\s+\S*\s+(\d+)\s+.*?(INSERVICE)', _re.M)
    _RE_POWER = _re.compile(r'(-?\d+\.?\d*)\(dbm\)')
    d = request.json or {}
    olt_name = d.get('olt')
    try:
        no_cache = _no_cache_flag(d)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            return jsonify(OltReadOnlyRpcAdapter(timeout=90.0).olt_signals_all(
                olt_name, **({'no_cache': True} if no_cache else {})))
        except Exception as e:
            return jsonify({"error": safe_error(e)}), 503
    try:
        cfg  = get_olt_config(olt_name); p = cfg['prompt']
        host = host_key(cfg, olt_name)[0]

        with bypass_diag_cache(no_cache), diag_cache.fetch(
            'olt',
            host,
            ('olt_signals', *host_key(cfg, olt_name)),
            valid=lambda r: isinstance(r, dict) and bool(r.get('signals')),
            available=lambda: is_host_available(host),
        ) as slot:
            if slot.hit:
                return jsonify(slot.value)
            community = _sf.community_of(cfg)
            if community:                                    # SNMP first: one bulk walk, no Telnet
                try:
                    from snmp import get_olt_tx_signals_snmp_sync
                    rows = get_olt_tx_signals_snmp_sync(cfg['host'], community, timeout=10.0)
                    if rows:
                        return jsonify(slot.set({'signals': rows}))
                except Exception as e:
                    log.debug(f'olt_signals SNMP: {e}')
            outs = olt_run(olt_name, [('sh card', p)], 15)
            card_raw = outs[0] if outs else ''
            slots = []
            for rack,shelf,slot_n,cfg_name,ports,_ in _RE_CARD.findall(card_raw):
                # C300: GTGH/GTGO…; C620/C600: GFBH/GFCL… (add-card … GFBH in OLT config)
                gpon_prefix = ('GT', 'GF') if cfg['vendor'] == 'zte_c620' else ('GT',)
                if int(ports) > 0 and cfg_name.startswith(gpon_prefix):
                    slots.append((shelf, slot_n, int(ports)))
            cmds = []
            ifaces = []
            for shelf, slot_n, port_count in slots:
                for x in range(1, port_count + 1):
                    iface = f'gpon-olt_{shelf}/{slot_n}/{x}'
                    cmds.append((f'sh pon power olt-tx {iface}', p))
                    ifaces.append(iface)
            results = []
            if cmds:
                outs2 = olt_run(olt_name, cmds, 30)
                for iface, out in zip(ifaces, outs2):
                    m = _RE_POWER.search(out)
                    results.append({'iface': iface, 'power': m.group(1) if m else 'N/A'})
            return jsonify(slot.set({'signals': results}))
    except Exception as e: return jsonify({'error': safe_error(e)}), 500


def _parse_interface_stats(raw: str, port: bool = False) -> dict:
    import re as _re
    r = {}

    # ── Input/Output rate — ZTE format: "Input rate : 12345 Bps 67 pps"
    for key, pat in [
        ('input_rate_bps',  r'Input\s+rate\s*:\s*(\d+)\s+Bps\s+(\d+)\s+pps'),
        ('output_rate_bps', r'Output\s+rate\s*:\s*(\d+)\s+Bps\s+(\d+)\s+pps'),
        ('input_peak_bps',  r'Input\s+peak\s+rate\s*:\s*(\d+)\s+Bps\s+(\d+)\s+pps'),
        ('output_peak_bps', r'Output\s+peak\s+rate\s*:\s*(\d+)\s+Bps\s+(\d+)\s+pps'),
    ]:
        m = _re.search(pat, raw, _re.IGNORECASE)
        if m:
            r[key] = int(m.group(1))
            r[key.replace('_bps', '_pps')] = int(m.group(2))

    # ── Alternative format: "X bits/sec, Y packets/sec" (BDCOM/CDATA/Huawei)
    if 'input_rate_bps' not in r:
        m = _re.search(r'input.*?(\d+)\s+bits/sec.*?(\d+)\s+packets/sec', raw, _re.IGNORECASE)
        if m:
            r['input_rate_bps'] = int(m.group(1)) // 8  # bits→bytes
            r['input_rate_pps'] = int(m.group(2))
    if 'output_rate_bps' not in r:
        m = _re.search(r'output.*?(\d+)\s+bits/sec.*?(\d+)\s+packets/sec', raw, _re.IGNORECASE)
        if m:
            r['output_rate_bps'] = int(m.group(1)) // 8
            r['output_rate_pps'] = int(m.group(2))

    # ── Alternative: "X Kbps / Y Kbps" 
    if 'input_rate_bps' not in r:
        m = _re.search(r'(\d+)\s*[Kk]bps.*?(\d+)\s*[Kk]bps', raw)
        if m:
            r['input_rate_bps']  = int(m.group(1)) * 1000 // 8
            r['output_rate_bps'] = int(m.group(2)) * 1000 // 8

    if port:
        # ── Bandwidth throughput (ZTE)
        for key, pat in [
            ('input_bw_inst',  r'Input\s+Instantaneous\s+bandwidth\s+throughput\s*:\s*([\d.]+%)'),
            ('output_bw_inst', r'Output\s+Instantaneous\s+bandwidth\s+throughput\s*:\s*([\d.]+%)'),
            ('input_bw_avg',   r'Input\s+Average\s+bandwidth\s+throughput\s*:\s*([\d.]+%)'),
            ('output_bw_avg',  r'Output\s+Average\s+bandwidth\s+throughput\s*:\s*([\d.]+%)'),
        ]:
            m = _re.search(pat, raw, _re.IGNORECASE)
            if m:
                r[key] = m.group(1)

        # ── Drop packets
        drops = _re.findall(r'DropPackets\s*:\s*(\d+)', raw)
        if drops:
            r['input_drops']  = int(drops[0])
            r['output_drops'] = int(drops[1]) if len(drops) >= 2 else 0

        # ── Multicast
        m = _re.search(r'Output\s+Multicast\s+Instantaneous\s+rate\s*:\s*(\d+)\s+Bps\s+(\d+)\s+pps', raw, _re.IGNORECASE)
        if m:
            r['multicast_bps'] = int(m.group(1))
            r['multicast_pps'] = int(m.group(2))

        # ── Error counters (universal)
        m = _re.search(r'Input\s+errors\s*:\s*(\d+)', raw, _re.IGNORECASE)
        if m: r['input_errors'] = int(m.group(1))
        m = _re.search(r'Output\s+errors\s*:\s*(\d+)', raw, _re.IGNORECASE)
        if m: r['output_errors'] = int(m.group(1))

    return r


@diag_bp.post('/port_state_time')
@login_required
def port_state_time():
    """
    Get last offline time for offline ONU via SNMP (single walk).
    Falls back to telnet detail-info if SNMP not available.
    Body: {olt, onu_addr, idx_list: ['1/1/3:1', ...]}
    """
    d = request.json or {}
    olt_name = d.get('olt')
    onu_addr = d.get('onu_addr', '')
    try:
        if onu_addr:
            onu_addr = _safe_onu_iface(onu_addr)
        no_cache = _no_cache_flag(d)
    except ValueError as _e:
        return jsonify({'error': str(_e)}), 400
    try:
        idx_list = _clean_idx_list(d.get('idx_list', []))
    except ValueError as _e:
        return jsonify({'error': str(_e)}), 400
    _, _, olt_port = _onu_parts(onu_addr)
    if not olt_port:
        return jsonify({'error': 'bad onu_addr'}), 400
    if olt_rpc_route_enabled("OLT_RPC_STATE_DIAGNOSTICS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=180.0).port_state_time(
                olt_name, olt_port, idx_list, **({'no_cache': True} if no_cache else {}))
            return jsonify(result)
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        except Exception:
            log.exception("port state-time RPC failed")
            return jsonify({'error': 'OLT service unavailable'}), 503
    try:
        if not idx_list:
            return jsonify({'times': {}})
        cfg = get_olt_config(olt_name)
        community = cfg.get('community', '')
        host, vendor, _ = host_key(cfg, olt_name)

        with bypass_diag_cache(no_cache):
            reused = reuse_port_offline_from_olt(cfg, community, idx_list, olt_name)
            if reused is not None:
                return jsonify(reused)

            # Try SNMP first — one walk for entire port
            if community and vendor in ('zte', 'zte_c620'):
                from snmp import get_port_offline_info_snmp_sync
                offline_map = diag_cache.read(
                    'port',
                    host,
                    port_offline_key(cfg, olt_port, olt_name),
                    lambda: get_port_offline_info_snmp_sync(
                        cfg['host'], community, olt_port, timeout=10.0),
                    valid=bool,
                    available=lambda: is_host_available(host),
                )
                if offline_map is not None:
                    times = {}
                    for idx in idx_list:
                        try:
                            lead = int(str(idx).rsplit(':', 1)[-1])
                            info = offline_map.get(lead, {})
                            t     = info.get('time', '')
                            cause = info.get('cause', '')
                            times[idx] = {'time': t or 'N/A', 'cause': cause}
                        except Exception:
                            times[idx] = {'time': 'N/A', 'cause': ''}
                    return jsonify({'times': times, 'source': 'snmp'})

            # Fallback: telnet sh gpon onu detail-info per ONU
            times = reuse_telnet_offline_times(cfg, idx_list, olt_name, scopes=('olt', 'port'))
            missing = [idx for idx in idx_list if idx not in times]
            if missing:
                p = cfg['prompt']
                cmds = [(f'sh gpon onu detail-info gpon-onu_{idx}', p) for idx in missing]
                outs = olt_run(olt_name, cmds, 15)
                fetched = {}
                for idx, raw in zip(missing, outs):
                    _, history = parse_onu_detail_info(raw)
                    offline_times = [
                        h['OfflineTime'] for h in history
                        if h['OfflineTime'] != '0000-00-00 00:00:00'
                    ]
                    fetched[idx] = max(offline_times) if offline_times else 'N/A'
                store_telnet_offline_times(cfg, fetched, olt_name, scope='port')
                times.update(fetched)
            return jsonify({'times': {idx: times[idx] for idx in idx_list if idx in times},
                            'source': 'telnet'})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


def _olt_states_any(olt_name: str, cfg: dict) -> list:
    """
    States of ALL ONU on an OLT: SNMP (phase+admin+SN tables) first, Telnet 'sh gpon onu state'
    as fallback. SN/type are completed from the Oxidized cache / SNMP SN table.
    """
    import re as _re
    host = host_key(cfg, olt_name)[0]

    with diag_cache.fetch(
        'olt',
        host,
        olt_states_key(cfg, olt_name),
        valid=lambda r: isinstance(r, dict) and bool(r.get('states')),
        available=lambda: is_host_available(host),
    ) as slot:
        if slot.hit:
            res = slot.value
        else:
            states = _sf.olt_states(cfg)
            from_snmp = states is not None
            if not from_snmp:
                outs = olt_run(olt_name, [(vcmd(cfg, 'onu_state', olt_port='').strip(), cfg['prompt'])], 60)
                states = parse_onu_state(outs[0] if outs else '', '')

            _re_idx = _re.compile(r'^\d+/(\d+)/(\d+):(\d+)$')
            def _key(s_):
                m = _re_idx.match(s_.get('idx', ''))
                return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None

            try:                                    # Oxidized cache: type (+ SN for the Telnet path)
                from olt_profiles import get_cached_sn_map, get_cached_type_map
                sn_cache   = {} if from_snmp else get_cached_sn_map(olt_name)
                type_cache = get_cached_type_map(olt_name)
                for s_ in states:
                    k = _key(s_)
                    if k and k in sn_cache:
                        s_['sn'] = sn_cache[k]
                    if k and k in type_cache:
                        s_['type'] = type_cache[k]
            except Exception as e:
                log.debug(f'olt_state_all oxidized cache: {e}')

            community = _sf.community_of(cfg)
            if community and any(not s_.get('sn') for s_ in states):
                try:
                    from snmp import get_all_onus_snmp_sync
                    sn_map = get_all_onus_snmp_sync(cfg['host'], community, timeout=10.0)
                    for s_ in states:
                        if not s_.get('sn'):
                            k = _key(s_)
                            if k and k in sn_map:
                                s_['sn'] = sn_map[k]
                except Exception as e:
                    log.debug(f'olt_state_all SNMP SN enrichment: {e}')
            res = slot.set({'states': states})
    return res.get('states', []) if isinstance(res, dict) else res


def _states_summary(states: list) -> dict:
    return {
        'total':    len(states),
        'working':  sum(1 for s in states if s['phase'] == 'working'),
        'los':      sum(1 for s in states if s['phase'] == 'LOS'),
        'dying':    sum(1 for s in states if s['phase'] == 'DyingGasp'),
        'offline':  sum(1 for s in states if s['phase'] == 'OffLine'),
        'disabled': sum(1 for s in states if s['admin'].lower() == 'disable'),
    }


@diag_bp.post('/olt_state_all')
@login_required
def olt_state_all():
    """All ONU on OLT: SNMP first, Telnet 'sh gpon onu state' fallback."""
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        return jsonify({'error': 'bad json'}), 400
    olt_name = d.get('olt')
    if not isinstance(olt_name, str) or not olt_name.strip():
        return jsonify({'error': 'olt required'}), 400
    olt_name = olt_name.strip()
    try:
        no_cache = _no_cache_flag(d)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if olt_rpc_route_enabled("OLT_RPC_STATE_DIAGNOSTICS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=90.0).state_all(
                olt_name, **({'no_cache': True} if no_cache else {}))
            states = result.get('states', [])
            return jsonify({'states': states, 'summary': _states_summary(states)})
        except Exception as e:
            return _diag_rpc_error(e)
    try:
        cfg = get_olt_config(olt_name)
    except ValueError as e:
        return jsonify({'error': str(e)}), 404
    try:
        with bypass_diag_cache(no_cache):
            states = _olt_states_any(olt_name, cfg)
        return jsonify({'states': states, 'summary': _states_summary(states)})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/olt_state_time')
@login_required
def olt_state_time():
    """
    Last offline time for a list of ONU indices (whole OLT, not per-port).
    Body: {olt, idx_list: ['1/1/2:5', ...]}  — only offline ONU passed.
    SNMP (one bulk read for the whole OLT) first; Telnet detail-info only for the rest.
    """
    d = request.get_json(silent=True) or {}
    if not isinstance(d, dict):
        return jsonify({'error': 'bad json'}), 400
    olt_name = d.get('olt')
    try:
        idx_list = _clean_idx_list(d.get('idx_list', []))
        no_cache = _no_cache_flag(d)
    except ValueError as _e:
        return jsonify({'error': str(_e)}), 400
    if not idx_list:
        return jsonify({'times': {}})
    if olt_rpc_route_enabled("OLT_RPC_STATE_DIAGNOSTICS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            return jsonify(OltReadOnlyRpcAdapter(timeout=180.0).olt_state_time(
                olt_name, idx_list, **({'no_cache': True} if no_cache else {})))
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        except Exception:
            log.exception("OLT state-time RPC failed")
            return jsonify({'error': 'OLT service unavailable'}), 503
    try:
        cfg  = get_olt_config(olt_name)
        p    = cfg['prompt']
        times = {}
        community = _sf.community_of(cfg)
        with bypass_diag_cache(no_cache):
            if community:
                try:
                    by_idx = olt_offline_by_idx(cfg, community)
                    times = {idx: by_idx[idx] for idx in idx_list if idx in by_idx}
                except Exception as e:
                    log.debug(f'olt_state_time SNMP: {e}')
            rest = [i_ for i_ in idx_list if i_ not in times]
            if rest:
                reused = reuse_telnet_offline_times(cfg, rest, olt_name, scopes=('olt',))
                times.update(reused)
                missing = [i_ for i_ in rest if i_ not in times]
                if missing:
                    cmds = [(f'sh gpon onu detail-info gpon-onu_{idx}', p) for idx in missing]
                    outs = olt_run(olt_name, cmds, max(30, len(cmds) * 3))
                    fetched = {}
                    for idx, raw in zip(missing, outs):
                        _, history = parse_onu_detail_info(raw)
                        offline_times = [
                            h['OfflineTime'] for h in history
                            if h.get('OfflineTime', '0000-00-00 00:00:00') != '0000-00-00 00:00:00'
                        ]
                        fetched[idx] = max(offline_times) if offline_times else 'N/A'
                    store_telnet_offline_times(cfg, fetched, olt_name, scope='olt')
                    times.update(fetched)
        return jsonify({'times': times})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/search_by_sn')
@login_required
def search_by_sn():
    """sh gpon onu by sn <sn> — find ONU interface(s) across OLT."""
    d = request.json or {}
    olt_name = d.get('olt')
    sn_raw = d.get('sn', '').strip()
    if not sn_raw:
        return jsonify({'error': 'sn required'}), 400
    try:
        from validators import safe_sn
        sn = safe_sn(sn_raw)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_SEARCH"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=30.0).search_by_sn(olt_name, sn)
            return jsonify({'found': result.get('found', []), 'raw': result.get('raw', '')})
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        except Exception:
            log.exception("ONU search-by-SN RPC failed")
            return jsonify({'error': 'OLT service unavailable'}), 503
    try:
        cfg  = get_olt_config(olt_name)
        outs = olt_run(olt_name, [(f'sh gpon onu by sn {sn}', cfg['prompt'])], 20)
        raw  = outs[0] if outs else ''
        import re as _re
        found = _re.findall(r'gpon-onu_\d+/\d+/\d+:\d+', raw)
        return jsonify({'found': list(dict.fromkeys(found)), 'raw': raw})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/search_by_mac')
@login_required
def search_by_mac():
    """Find ONU by MAC (any format: aa:bb.., aabb.., aa-bb.., plain) — SNMP MAC table walk."""
    d = request.json or {}
    olt_name = d.get('olt')
    import re as _re
    mac = _re.sub(r'[^0-9a-fA-F]', '', d.get('mac', '') or '').lower()
    if len(mac) != 12:
        return jsonify({'error': 'bad mac: нужно 12 hex-символов'}), 400
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_SEARCH"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=75.0).search_by_mac(olt_name, mac)
            return jsonify({'found': result.get('found', []),
                            'rows': result.get('rows', []),
                            'mac': result.get('mac', f'{mac[:4]}.{mac[4:8]}.{mac[8:]}' )})
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        except Exception:
            log.exception("ONU search-by-MAC RPC failed")
            return jsonify({'error': 'OLT service unavailable'}), 503
    try:
        cfg = get_olt_config(olt_name)
        community = cfg.get('community', '')
        if not community or cfg.get('vendor', 'zte') not in ('zte', 'zte_c620'):
            return jsonify({'error': 'Поиск по MAC доступен только для ZTE с SNMP'}), 400
        from snmp import find_onu_by_mac_sync
        rows = find_onu_by_mac_sync(cfg['host'], community, mac, timeout=60.0)
        found = list(dict.fromkeys(r['onu_iface'] for r in rows))
        return jsonify({'found': found, 'rows': rows, 'mac': f'{mac[:4]}.{mac[4:8]}.{mac[8:]}'})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


# ─── Per-card refresh endpoints ───────────────────────────────────────────────

@diag_bp.post('/card/signal')
@login_required
def card_signal():
    """Refresh signal only — sh pon power attenuation <onu>"""
    d = request.json or {}
    olt_name, onu_addr = d.get('olt'), d.get('onu_addr', '')
    onu_addr = _canon_iface(onu_addr)
    if not _RE_ONU.match(onu_addr): return jsonify({'error': 'bad onu_addr'}), 400
    try:
        no_cache = _no_cache_flag(d)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_CARDS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=30.0).optical(
                olt_name, onu_addr, **({'no_cache': True} if no_cache else {}))
            return jsonify({'signals': result.get('signals', {}),
                            'raw_signal': '', 'source': result.get('source', 'rpc')})
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        except Exception:
            log.exception("ONU card signal RPC failed")
            return jsonify({'error': 'OLT service unavailable'}), 503
    try:
        cfg  = get_olt_config(olt_name)
        host = host_key(cfg, olt_name)[0]

        with bypass_diag_cache(no_cache), diag_cache.fetch(
            'onu',
            host,
            ('onu_optical', *host_key(cfg, olt_name), onu_addr),
            valid=lambda r: isinstance(r, dict) and bool(r.get('signals')),
            available=lambda: is_host_available(host),
        ) as slot:
            if slot.hit:
                return jsonify(slot.value)
            sigs = _sf.onu_signals(cfg, onu_addr)            # SNMP first
            if sigs is not None:
                return jsonify(slot.set({'signals': sigs, 'raw_signal': ''}))
            outs = olt_run(olt_name, [(vcmd(cfg, 'signal', onu=onu_addr), cfg['prompt'])], 15)
            raw  = outs[0] if outs else ''
            return jsonify(slot.set({'signals': parse_signals(raw), 'raw_signal': raw}))
    except Exception as e: return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/card/mac')
@login_required
def card_mac():
    """Refresh MACs — SNMP-first (ZTE), telnet fallback."""
    d = request.json or {}
    olt_name, onu_addr = d.get('olt'), d.get('onu_addr', '')
    onu_addr = _canon_iface(onu_addr)
    if not _RE_ONU.match(onu_addr): return jsonify({'error': 'bad onu_addr'}), 400
    try:
        no_cache = _no_cache_flag(d)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_CARDS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=30.0).mac(
                olt_name, onu_addr, **({'no_cache': True} if no_cache else {}))
            return jsonify({'macs': result.get('macs', []),
                            'source': result.get('source', 'rpc')})
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        except Exception:
            log.exception("ONU card MAC RPC failed")
            return jsonify({'error': 'OLT service unavailable'}), 503
    try:
        cfg       = get_olt_config(olt_name)
        community = cfg.get('community', '')
        host      = host_key(cfg, olt_name)[0]

        with bypass_diag_cache(no_cache), diag_cache.fetch(
            'onu',
            host,
            ('onu_mac', *host_key(cfg, olt_name), onu_addr),
            valid=lambda r: isinstance(r, dict) and isinstance(r.get('macs'), list),
            available=lambda: is_host_available(host),
        ) as slot:
            if slot.hit:
                return jsonify(slot.value)
            # SNMP: ZTE private MIB MAC table (fast, structured)
            if community and cfg.get('vendor', 'zte') in ('zte', 'zte_c620'):
                try:
                    from snmp import snmp_onu_macs_sync
                    snmp_macs = snmp_onu_macs_sync(cfg['host'], community, onu_addr, timeout=10.0)
                    if snmp_macs:
                        macs = [{
                            'mac':    m['mac'],
                            'vlan':   str(m['vlan']),
                            'vendor': _mac_vendor(m.get('mac_std', m['mac'])),
                            'source': 'snmp',
                        } for m in snmp_macs]
                        return jsonify(slot.set({'macs': macs, 'source': 'snmp'}))
                    # SNMP empty — fall through to telnet
                except Exception as e:
                    import logging as _log
                    _log.getLogger(__name__).debug(f'card_mac SNMP failed, telnet fallback: {e}')

            # Telnet fallback
            outs = olt_run(olt_name, [(vcmd(cfg, 'mac_table', onu=onu_addr), cfg['prompt'])], 20)
            raw  = outs[0] if outs else ''
            macs = [{**m, 'vendor': _mac_vendor(m['mac']), 'source': 'telnet'}
                    for m in parse_mac_table(raw)]
            return jsonify(slot.set({'macs': macs, 'source': 'telnet'}))
    except Exception as e: return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/card/eth')
@login_required
def card_eth():
    """Refresh ETH interfaces only — sh gpon remote-onu interface eth <onu>"""
    d = request.json or {}
    olt_name, onu_addr = d.get('olt'), d.get('onu_addr', '')
    onu_addr = _canon_iface(onu_addr)
    if not _RE_ONU.match(onu_addr): return jsonify({'error': 'bad onu_addr'}), 400
    try:
        no_cache = _no_cache_flag(d)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_CARDS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=30.0).eth(
                olt_name, onu_addr, **({'no_cache': True} if no_cache else {}))
            return jsonify({'eth_ifaces': result.get('eth_ifaces', [])})
        except ValueError as exc:
            return jsonify({'error': str(exc)}), 400
        except Exception:
            log.exception("ONU card Ethernet RPC failed")
            return jsonify({'error': 'OLT service unavailable'}), 503
    try:
        cfg  = get_olt_config(olt_name)
        host = host_key(cfg, olt_name)[0]

        with bypass_diag_cache(no_cache), diag_cache.fetch(
            'onu',
            host,
            ('onu_eth', *host_key(cfg, olt_name), onu_addr),
            valid=lambda r: bool(r.get('raw')) and not str(r.get('raw', '')).startswith('ERROR:'),
            available=lambda: is_host_available(host),
        ) as slot:
            if slot.hit:
                res = slot.value
            else:
                outs = olt_run(olt_name, [(vcmd(cfg, 'eth_interfaces', onu=onu_addr), cfg['prompt'])], 15)
                raw  = outs[0] if outs else ''
                res = slot.set({'eth_ifaces': parse_eth_interfaces(raw), 'raw': raw})
        return jsonify({'eth_ifaces': res.get('eth_ifaces', [])})
    except Exception as e: return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/card/info')
@login_required
def card_info():
    """Refresh detail-info + history only — sh gpon onu detail-info <onu>"""
    d = request.json or {}
    olt_name, onu_addr = d.get('olt'), d.get('onu_addr', '')
    onu_addr = _canon_iface(onu_addr)
    if not _RE_ONU.match(onu_addr): return jsonify({'error': 'bad onu_addr'}), 400
    try:
        no_cache = _no_cache_flag(d)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    from parsers import onu_status_from_history
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_CARDS"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            result = OltReadOnlyRpcAdapter(timeout=60.0).detail(
                olt_name, onu_addr, **({'no_cache': True} if no_cache else {}))
            status = onu_status_from_history(result.get('history', []),
                                             result.get('info', {}))
            return jsonify({'info': result.get('info', {}),
                            'history': result.get('history', []),
                            'raw_detail': result.get('raw_detail', ''),
                            'onu_status': status.get('status', 'unknown'),
                            'last_change': status.get('last_change', '')})
        except Exception as exc:
            from olt_rpc.adapter import OltRpcBadRequest, OltRpcNotFound, OltRpcOltUnreachable
            if not isinstance(exc, (OltRpcNotFound, OltRpcBadRequest, ValueError, OltRpcOltUnreachable)):
                log.exception("ONU card info RPC failed")
            return _diag_rpc_error(exc, fallback_msg='OLT service unavailable')
    try:
        cfg  = get_olt_config(olt_name)
        host = host_key(cfg, olt_name)[0]

        with bypass_diag_cache(no_cache), diag_cache.fetch(
            'onu',
            host,
            ('onu_card_info', *host_key(cfg, olt_name), onu_addr),
            valid=lambda r: isinstance(r, dict) and not (r.get('info') or {}).get('_olt_error'),
            available=lambda: is_host_available(host),
        ) as slot:
            if slot.hit:
                return jsonify(slot.value)
            outs = olt_run(olt_name, [(vcmd(cfg, 'detail_info', onu=onu_addr), cfg['prompt'])], 15)
            raw  = outs[0] if outs else ''
            info, history = parse_onu_detail_info(raw)
            onu_status = onu_status_from_history(history, info)
            return jsonify(slot.set({'info': info, 'history': history, 'raw_detail': raw,
                                     'onu_status': onu_status['status'], 'last_change': onu_status['last_change']}))
    except Exception as e:
        log.exception("ONU card info legacy path failed")
        return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/snmp/port_admin')
@login_required
def snmp_port_admin():
    d = request.get_json(silent=True)
    if not isinstance(d, dict) or not isinstance(d.get('olt'), str) or not d['olt'].strip():
        return jsonify(error='Укажите OLT'), 400
    olt_name = d['olt'].strip()
    try:
        no_cache = _no_cache_flag(d)
        if d.get('all_ports') is True:
            if 'olt_port' in d:
                return jsonify(error='Укажите один порт или все порты'), 400
            olt_port = None
        else:
            olt_port = _safe_olt_port(d.get('olt_port'))
        if olt_rpc_route_enabled("OLT_RPC_STATE_DIAGNOSTICS"):
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            return jsonify(OltReadOnlyRpcAdapter().port_admin(
                olt_name, olt_port, **({'no_cache': True} if no_cache else {})))
        from olt_rpc.port_reads import read_port_admin
        with bypass_diag_cache(no_cache):
            return jsonify(read_port_admin(olt_name, olt_port))
    except Exception as exc:
        return _diag_rpc_error(exc, fallback_msg='Не удалось прочитать ifAdminStatus')


@diag_bp.post('/snmp/sysinfo')
@login_required
def snmp_sysinfo():
    """
    Fetch OLT system info via SNMP (sysName, sysDescr, uptime).
    Body: {olt}  — looks up host+community from settings
    """
    d = request.json or {}
    olt_name = d.get('olt', '')
    try:
        no_cache = _no_cache_flag(d)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            return jsonify(OltReadOnlyRpcAdapter().snmp_sysinfo(
                olt_name, **({'no_cache': True} if no_cache else {})))
        except Exception as e:
            return jsonify({"error": safe_error(e)}), 503
    try:
        cfg = get_olt_config(olt_name)
        host = host_key(cfg, olt_name)[0]
        from snmp import snmp_sys_info_sync
        with bypass_diag_cache(no_cache):
            info = diag_cache.read(
                'olt',
                host,
                ('snmp_sysinfo', *host_key(cfg, olt_name)),
                lambda: snmp_sys_info_sync(cfg['host'], cfg['community']),
                valid=lambda r: isinstance(r, dict) and 'error' not in r,
                available=lambda: is_host_available(host),
            )
        return jsonify(info)
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/snmp/interfaces')
@login_required
def snmp_interfaces():
    """
    Combined: interface metadata + two-poll traffic measurement.
    Body: {olt, interval}  — interval in seconds (3-30, default 5)
    Returns interfaces sorted by ifName with in_bps/out_bps/in_pct/out_pct.
    """
    d = request.json or {}
    olt_name = d.get('olt', '')
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            interval = max(3.0, min(30.0, float(d.get('interval', 5))))
            return jsonify(OltReadOnlyRpcAdapter(timeout=90.0).snmp_interfaces(olt_name, interval))
        except Exception as e:
            return jsonify({"error": safe_error(e)}), 503
    try:
        interval = max(3.0, min(30.0, float(d.get('interval', 5))))
        cfg = get_olt_config(olt_name)
        community = cfg.get('community', '')
        if not community:
            return jsonify({'error': 'SNMP community не настроен для этого OLT'}), 400
        from snmp import snmp_interfaces_with_traffic_sync
        ifaces = snmp_interfaces_with_traffic_sync(cfg['host'], community, interval)
        return jsonify({'interfaces': ifaces, 'total': len(ifaces), 'interval': interval})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500


@diag_bp.post('/snmp/walk_debug')
@login_required
@admin_required
def snmp_walk_debug():
    """
    Debug: walk any OID and return raw results.
    Body: {olt, oid}
    """
    d = request.get_json(silent=True)
    if not isinstance(d, dict):
        return jsonify({'error': 'bad json'}), 400
    olt_name = d.get('olt', '')
    oid      = str(d.get('oid', '')).strip()
    if not oid:
        return jsonify({'error': 'oid required'}), 400
    if olt_rpc_route_enabled("OLT_RPC_DIAGNOSTICS_EXTRA"):
        try:
            from olt_rpc.adapter import OltReadOnlyRpcAdapter
            return jsonify(OltReadOnlyRpcAdapter(timeout=60.0).snmp_walk_debug(olt_name, oid))
        except Exception as e:
            return jsonify({"error": safe_error(e)}), 503
    # Basic OID format check
    import re as _re
    if len(oid) > 512 or not _re.match(r'^[\d.]+$', oid):
        return jsonify({'error': 'invalid OID format'}), 400
    try:
        # This debug endpoint constructs SnmpSession directly instead of using
        # snmp._session(); enforce the same owner boundary explicitly.
        from olt_service.ownership import assert_flask_direct_olt_access_allowed
        assert_flask_direct_olt_access_allowed()
        cfg = get_olt_config(olt_name)
        community = cfg.get('community', '')
        if not community:
            return jsonify({'error': 'community not configured'}), 400

        import asyncio
        from gufo.snmp.aio import SnmpSession

        async def _walk():
            results = []
            async with SnmpSession(addr=cfg['host'], community=community, timeout=15.0) as s:
                async for full_oid, val in s.getnext(oid):
                    # Stop if walked out of subtree
                    if full_oid != oid and not full_oid.startswith(oid + '.'):
                        break
                    suffix = full_oid[len(oid)+1:] if full_oid.startswith(oid+'.') else full_oid
                    # Decode value for display
                    if isinstance(val, (bytes, bytearray)):
                        hex_str = val.hex(' ').upper()
                        try:
                            ascii_str = val.decode('ascii', errors='replace')
                        except Exception:
                            ascii_str = ''
                        display = f'Hex-STRING: {hex_str}'
                        if ascii_str.strip():
                            display += f'  (ASCII: {ascii_str!r})'
                    else:
                        display = str(val)
                    results.append({'oid': full_oid, 'suffix': suffix, 'value': display, 'raw_type': type(val).__name__})
                    if len(results) >= 1000:
                        break
            return results

        rows = asyncio.run(_walk())
        return jsonify({'oid': oid, 'host': cfg['host'], 'rows': rows, 'count': len(rows)})
    except Exception as e:
        return jsonify({'error': safe_error(e)}), 500
