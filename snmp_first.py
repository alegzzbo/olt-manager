"""
SNMP-first helpers for read-only ONU data (ZTE C300/C320, C600/C620).

Every function returns None when SNMP can't be used or failed (no community, other vendor,
timeout, empty answer) — the caller then runs the Telnet command as before.
"""
from __future__ import annotations
import logging
from olt_service.singleflight import read_once

log = logging.getLogger(__name__)


def community_of(cfg: dict) -> str:
    """SNMP community of an OLT, '' if SNMP can't be used for it."""
    if cfg.get('vendor', 'zte') not in ('zte', 'zte_c620'):
        return ''
    return cfg.get('community', '') or ''


def onu_signals(cfg: dict, onu_addr: str, timeout: float = 8.0):
    """
    Signals of one ONU in parse_signals() format
    {olt_rx, onu_tx, up_atten, olt_tx, onu_rx, dn_atten}.
    {} = SNMP answered, the ONU has no optical data (offline) → no Telnet needed.
    None = SNMP unavailable → use Telnet.
    """
    comm = community_of(cfg)
    if not comm:
        return None
    try:
        from snmp import snmp_onu_signals_sync
        s = read_once(('snmp', 'signals', cfg['host'], comm, cfg.get('vendor', 'zte'), onu_addr, timeout),
                      lambda: snmp_onu_signals_sync(cfg['host'], comm, onu_addr, timeout=timeout))
    except Exception as e:
        log.debug(f'snmp signals {onu_addr}: {e}')
        return None
    if not s:
        return None                                   # nothing answered
    out = {}
    if 'onu_rx' in s or 'olt_rx' in s:
        for k in ('olt_rx', 'onu_tx', 'olt_tx', 'onu_rx'):
            if k in s:
                out[k] = s[k]
        if 'onu_tx' in s and 'olt_rx' in s:
            out['up_atten'] = round(s['onu_tx'] - s['olt_rx'], 3)
        if 'olt_tx' in s and 'onu_rx' in s:
            out['dn_atten'] = round(s['olt_tx'] - s['onu_rx'], 3)
    return out


def onu_macs(cfg: dict, onu_addr: str, timeout: float = 10.0):
    """
    MAC table of one ONU as [{mac, vlan}] (vlan as str, like parse_mac_table).
    None = SNMP unavailable or empty (FDB may be unpopulated) → use Telnet.
    """
    comm = community_of(cfg)
    if not comm:
        return None
    try:
        from snmp import snmp_onu_macs_sync
        rows = read_once(('snmp', 'macs', cfg['host'], comm, cfg.get('vendor', 'zte'), onu_addr, timeout),
                      lambda: snmp_onu_macs_sync(cfg['host'], comm, onu_addr, timeout=timeout))
    except Exception as e:
        log.debug(f'snmp macs {onu_addr}: {e}')
        return None
    if not rows:
        return None
    return [{'mac': r['mac'], 'vlan': str(r['vlan'])} for r in rows]


def port_states(cfg: dict, olt_port: str, timeout: float = 10.0, *, for_copy: bool = False):
    """States of one PON port in parse_onu_state() format, or None (→ Telnet)."""
    comm = community_of(cfg)
    if not comm:
        return None
    try:
        from snmp import get_port_states_snmp_sync
        rows = read_once(('snmp', 'port_states', cfg['host'], comm, cfg.get('vendor', 'zte'), olt_port, timeout),
                      lambda: get_port_states_snmp_sync(cfg['host'], comm, olt_port, timeout=timeout))
    except Exception as e:
        log.debug(f'snmp port states {olt_port}: {e!r}')
        return None
    if not rows:
        return None
    result = []
    for row in rows:
        item = {k: row[k] for k in ('idx', 'admin', 'omcc', 'channel', 'sn')}
        item['phase'] = ('unknown' if for_copy and not row.get('phase_known', True)
                         else row.get('phase') or 'unknown')
        result.append(item)
    return result


def olt_states(cfg: dict, timeout: float = 20.0):
    """States of all ONU of an OLT in parse_onu_state() format, or None (→ Telnet)."""
    comm = community_of(cfg)
    if not comm:
        return None
    try:
        from snmp import get_olt_states_snmp_sync
        rows = read_once(('snmp', 'olt_states', cfg['host'], comm, cfg.get('vendor', 'zte'), timeout),
                      lambda: get_olt_states_snmp_sync(cfg['host'], comm, timeout=timeout))
    except Exception as e:
        log.debug(f'snmp olt states {cfg.get("host")}: {e!r}')
        return None
    return rows or None
