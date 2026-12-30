"""
OLT Driver — vendor-aware command sets + credential resolution.

Each OLT in settings has:
  name, host, vendor ('zte'|'huawei'|'bdcom'|'custom'), aliases,
  username, password, community   ← per-OLT, override global if set
  login_prompt, password_prompt, prompt  ← for 'custom' vendor

Supported vendors:
  zte     — ZTE C300/C600/C320 (default, all commands we use)
  zte_c620 — ZTE C620 (gpon_onu-X/X/X:Y naming, converted automatically)
  huawei  — Huawei MA5800/MA5600 (different diag commands)
  bdcom   — BDCOM P3310/P3608
  custom  — user-defined login sequence and command templates
"""
from __future__ import annotations
from db import load_settings, load_settings_with_version, settings_version
from connection_manager import cm
import logging
import threading as _threading

log = logging.getLogger(__name__)

# ─── INTERFACE NAME NORMALIZATION ─────────────────────────────────────────────
# Internal canonical form (DB, API, UI) = C320 style: gpon-olt_1/1/1, gpon-onu_1/1/1:1
# C620 style:                                         gpon_olt-1/1/1, gpon_onu-1/1/1:1
# Conversion happens only at the OLT boundary (commands out, output in) and
# when parsing C620 configs from Oxidized.
import re as _re
_RE_TO_C620  = _re.compile(r'(?<![\w-])([a-z]*pon)-(olt|onu)_(?=\d)', _re.I)
_RE_TO_C320  = _re.compile(r'(?<![\w-])([a-z]*pon)_(olt|onu)-(?=\d)', _re.I)

C620_VENDORS = {'zte_c620'}


def iface_to_c620(text: str) -> str:
    """gpon-onu_1/1/1:1 → gpon_onu-1/1/1:1 (and gpon-olt → gpon_olt-)."""
    return _RE_TO_C620.sub(lambda m: f'{m.group(1)}_{m.group(2)}-', text) if text else text


def iface_to_c320(text: str) -> str:
    """gpon_onu-1/1/1:1 → gpon-onu_1/1/1:1 (and gpon_olt- → gpon-olt_)."""
    return _RE_TO_C320.sub(lambda m: f'{m.group(1)}-{m.group(2)}_', text) if text else text


def iface_for_vendor(text: str, vendor: str) -> str:
    """Canonical (c320) text → device style for vendor."""
    return iface_to_c620(text) if (vendor or '').lower() in C620_VENDORS else iface_to_c320(text)


def iface_canonical(text: str) -> str:
    """Any style → canonical (c320)."""
    return iface_to_c320(text)


def norm_olt_name(s: str) -> str:
    """OLT_Gubernsky_MKD == olt-gubernsky-mkd == 'olt gubernsky mkd'."""
    return (s or '').strip().lower().replace('_', '-').replace(' ', '-')


_RE_ONU_ANY = _re.compile(r'(\d+/\d+/\d+):(\d+)')


def onu_to_vport(onu: str, idx: int = 1) -> str:
    """gpon-onu_1/1/1:2 | gpon_onu-1/1/1:2 → vport-1/1/1.2:1 ('' if not parsable)."""
    m = _RE_ONU_ANY.search(onu or '')
    return f'vport-{m.group(1)}.{m.group(2)}:{idx}' if m else ''


def host_vendor_community(host: str) -> tuple:
    """(vendor, snmp community) of the OLT with this host, ('', '') if unknown."""
    if not host:
        return '', ''
    try:
        cfg = _get_olt_cfg_cache().get('\1' + host)
        if cfg is not None:
            return cfg['vendor'], cfg.get('community', '')
    except Exception:
        pass
    return '', ''


def host_is_c620(host: str) -> bool:
    """True if OLT with this host is configured as C620 (used by ConnectionManager)."""
    if not host:
        return False
    try:
        cfg = _get_olt_cfg_cache().get('\1' + host)
        if cfg is not None:
            return cfg['vendor'] in C620_VENDORS
    except Exception:
        pass
    return False

# ─── OLT config lookup cache ──────────────────────────────────────────────────
# Rebuilt lazily from settings whenever settings change.
# Maps name_lower and alias_lower → resolved config dict.
_olt_cfg_cache: dict | None = None
_olt_cfg_settings_version: int = -1
_olt_cfg_lock = _threading.Lock()

def _get_olt_cfg_cache() -> dict:
    """Return (and lazily rebuild) the OLT config lookup dict."""
    global _olt_cfg_cache, _olt_cfg_settings_version
    with _olt_cfg_lock:
        version = settings_version()
        if _olt_cfg_cache is not None and version == _olt_cfg_settings_version:
            return _olt_cfg_cache
        # Capture settings and their generation atomically on cache misses.
        s, version = load_settings_with_version()
        cache: dict = {}
        global_creds = s.get('olt_credentials', {})
        for olt in s.get('olts', []):
            vendor   = olt.get('vendor', 'zte').lower()
            username = olt.get('username')  or global_creds.get('username', '')
            password = olt.get('password')  or global_creds.get('password', '')
            community= olt.get('community') or global_creds.get('community', 'public')
            login_cfg= VENDOR_LOGIN.get(vendor, VENDOR_LOGIN['zte'])
            cfg = {
                'name':            olt.get('name', ''),
                'host':            olt.get('host', ''),
                'vendor':          vendor,
                'username':        username,
                'password':        password,
                'community':       community,
                'username_prompt': olt.get('username_prompt') or login_cfg['username_prompt'],
                'password_prompt': olt.get('password_prompt') or login_cfg['password_prompt'],
                'prompt':          olt.get('prompt')          or login_cfg['prompt'],
                'aliases':         olt.get('aliases', []),
                'oxd_name':        olt.get('oxd_name', ''),
                'cmds':            dict(VENDOR_CMDS.get(vendor, VENDOR_CMDS['zte'])),
            }
            if vendor == 'custom' and 'cmd_overrides' in olt:
                cfg['cmds'].update(olt['cmd_overrides'])
            cache[olt['name']] = cfg
            cache[olt['name'].lower()] = cfg
            cache.setdefault('\0' + norm_olt_name(olt['name']), cfg)
            if cfg['host']:
                cache.setdefault('\1' + cfg['host'], cfg)
            aliases = olt.get('aliases') or []
            if isinstance(aliases, str):
                aliases = [a.strip() for a in aliases.split(',') if a.strip()]
            for alias in aliases:
                cache[alias] = cfg
                cache[alias.lower()] = cfg
                cache.setdefault('\0' + norm_olt_name(alias), cfg)
        _olt_cfg_cache = cache if version >= 0 else None
        _olt_cfg_settings_version = version
        return cache


# ─── VENDOR COMMAND TABLES ────────────────────────────────────────────────────

# Each vendor entry is a dict of logical_name → command_template.
# {onu} = gpon-onu_X/X/X:Y, {olt_port} = gpon-olt_X/X/X, {port_id} = X/X/X:Y
# Commands that return a list of (cmd, prompt) tuples are in _ACTION_CMDS.

VENDOR_CMDS: dict[str, dict[str, str]] = {
    'zte': {
        'terminal_length': 'terminal length 0',
        'detail_info':     'sh gpon onu detail-info {onu}',
        'signal':          'sh pon power attenuation {onu}',
        'mac_table':       'sh mac-real-time gpon onu {onu}',
        'eth_interfaces':  'sh gpon remote-onu interface eth {onu}',
        'onu_state':       'sh gpon onu state {olt_port}',
        'baseinfo':        'show gpon onu baseinfo {olt_port}',
        'port_signal_rx':  'sh pon power onu-rx {olt_port}',
        'uncfg':           'sh pon onu uncfg',
        'run_olt_port':    'sh run interface {olt_port}',
        'run_onu':         'sh run interface {onu}',
        'rogue':           'sh pon rogue-onu',
        'write':           'write',
        'conf_t':          'conf t',
    },
    'huawei': {
        'terminal_length': 'scroll 512',
        'detail_info':     'display ont info {port_id}',      # shelf/slot/port onu_id
        'signal':          'display ont optical-info {port_id}',
        'mac_table':       'display mac-address ont {port_id}',
        'eth_interfaces':  'display ont port state {port_id} eth-port all',
        'onu_state':       'display ont info summary {olt_port}',
        'baseinfo':        'display ont info {olt_port} all',
        'port_signal_rx':  'display ont optical-info {olt_port} all',
        'uncfg':           'display ont autofind all',
        'run_olt_port':    'display current-configuration ont {olt_port}',
        'run_onu':         'display current-configuration ont {port_id}',
        'rogue':           'display rogue-ont all',
        'write':           'save',
        'conf_t':          'config',
    },
    'bdcom': {
        'terminal_length': 'terminal length 0',
        'detail_info':     'show gpon onu detail-info {onu}',
        'signal':          'show pon power attenuation {onu}',
        'mac_table':       'show mac-address interface {onu}',
        'eth_interfaces':  'show gpon remote-onu eth {onu}',
        'onu_state':       'show gpon onu state {olt_port}',
        'baseinfo':        'show gpon onu baseinfo {olt_port}',
        'port_signal_rx':  'show pon power onu-rx {olt_port}',
        'uncfg':           'show gpon onu uncfg',
        'run_olt_port':    'show running-config interface {olt_port}',
        'run_onu':         'show running-config interface {onu}',
        'rogue':           'show pon rogue-onu',
        'write':           'write',
        'conf_t':          'configure terminal',
    },
}

# ZTE C620: same CLI as ZTE for now (SNMP/commands to be refined later).
# Interface names are converted automatically (see iface_for_vendor).
VENDOR_CMDS['zte_c620'] = {
    **VENDOR_CMDS['zte'],
    # Verified on live C620 V2.0.10 ('sh run interface …' → %Error 140301 Ambiguous,
    # 'show mac-real-time' does not exist, running-config-interface has dashes)
    'detail_info':     'show gpon onu detail-info {onu}',
    'signal':          'show pon power attenuation {onu}',
    'eth_interfaces':  'show gpon remote-onu interface eth {onu}',
    'onu_state':       'show gpon onu state {olt_port}',
    'port_signal_rx':  'show pon power onu-rx {olt_port}',
    'uncfg':           'show pon onu uncfg',
    'rogue':           'show pon rogue-onu',
    'run_olt_port':    'show running-config-interface {olt_port}',
    'run_onu':         'show running-config-interface {onu}',   # gpon_onu + pon-onu-mng, '$'-terminated
    'run_vport':       'show running-config-interface {vport}', # service-port lines
    'mac_table':       'show mac interface {vport}',            # e4f1.4c6d.e3f8  919  Dynamic  vport-1/1/1.1:1
    'onu_types':       'show onu-type',
}

# Fallback for unknown vendors — use ZTE
VENDOR_CMDS['custom'] = dict(VENDOR_CMDS['zte'])

# Login prompts per vendor
VENDOR_LOGIN: dict[str, dict[str, str]] = {
    'zte':    {'username_prompt': 'Username:', 'password_prompt': 'Password:', 'prompt': '#'},
    'zte_c620': {'username_prompt': 'Username:', 'password_prompt': 'Password:', 'prompt': '#'},
    'huawei': {'username_prompt': 'Username:', 'password_prompt': 'Password:', 'prompt': '>'},
    'bdcom':  {'username_prompt': 'Username:', 'password_prompt': 'Password:', 'prompt': '#'},
    'custom': {'username_prompt': 'Username:', 'password_prompt': 'Password:', 'prompt': '#'},
}


# ─── OLT RESOLVER ─────────────────────────────────────────────────────────────

def get_olt_config(olt_name: str) -> dict:
    """
    Return full OLT config dict from settings.
    Merges per-OLT credentials with global fallback.
    Raises ValueError if not found.
    O(1) lookup via pre-built dict (exact name, alias, case-insensitive).
    """
    cache = _get_olt_cfg_cache()
    cfg = (cache.get(olt_name) or cache.get(olt_name.lower())
           or cache.get('\0' + norm_olt_name(olt_name)))
    if not cfg:
        raise ValueError(f'OLT {olt_name!r} not found in settings')
    return cfg


def cmd(olt_cfg: dict, key: str, **fmt) -> str:
    """Render a command template for this OLT's vendor."""
    template = olt_cfg['cmds'].get(key, '')
    if not template:
        log.warning(f"OLT {olt_cfg['name']}: no command for {key!r}")
        return ''
    # fmt args come in canonical form; command text is canonical too — the
    # connection layer converts to device style, so nothing to do here.
    # {vport} is derived from {onu}: gpon-onu_1/1/1:2 → vport-1/1/1.2:1
    # (pass vport_idx=N for the N-th service vport of multi-service ONUs).
    if 'onu' in fmt and 'vport' not in fmt:
        fmt['vport'] = onu_to_vport(fmt['onu'], fmt.pop('vport_idx', 1))
    fmt.pop('vport_idx', None)
    try:
        return template.format(**fmt)
    except KeyError:
        log.error(f"cmd template {key!r} missing a parameter")
        return template


# ─── CENTRAL OLT COMMAND RUNNER ───────────────────────────────────────────────

def olt_run(olt_name: str, commands: list, timeout: int = 30, *, cfg=None) -> list[str]:
    """
    Run commands on an OLT by name.
    Looks up credentials and login prompts from settings (per-OLT or global).
    commands: list of str or (str, prompt) tuples.
    """
    from olt_service.ownership import assert_flask_direct_olt_access_allowed
    assert_flask_direct_olt_access_allowed()
    if cfg is None:
        cfg = get_olt_config(olt_name)
    return cm.olt_run(
        cfg['host'],
        cfg['username'],
        cfg['password'],
        commands,
        timeout,
        username_prompt=cfg['username_prompt'],
        password_prompt=cfg['password_prompt'],
        shell_prompt=cfg['prompt'],
    )


def read_olt_vlan(olt_name: str, vlan: int) -> dict:
    from olt_service.diag_cache import diag_cache, host_key, is_host_available
    from parsers import parse_vlan_info
    cfg = get_olt_config(olt_name)
    if cfg.get('vendor', 'zte') not in ('zte', 'zte_c620'):
        raise ValueError('Поиск VLAN доступен для ZTE C320 и C620')
    host = host_key(cfg, olt_name)[0]

    def _fetch() -> dict:
        output = olt_run(olt_name, [(f'show vlan {vlan:d}', cfg['prompt'])], 20, cfg=cfg)
        return parse_vlan_info(output[0] if output else '', vlan)

    return diag_cache.read(
        'olt',
        host,
        ('olt_vlan', *host_key(cfg, olt_name), vlan),
        _fetch,
        valid=lambda r: isinstance(r, dict) and 'raw' in r,
        available=lambda: is_host_available(host),
    )


def olt_run_write(olt_name: str, commands: list, timeout: int = 30, *,
                  checked: bool = False, cfg=None) -> list[str]:
    """
    Like olt_run but acquires a per-host write lock.
    Use for any config-modifying operations (register, delete, copy)
    to prevent concurrent writes to the same OLT.
    """
    from olt_service.ownership import assert_flask_direct_olt_access_allowed
    assert_flask_direct_olt_access_allowed()
    if cfg is None:
        cfg = get_olt_config(olt_name)
    return cm.olt_run_write(
        cfg['host'],
        cfg['username'],
        cfg['password'],
        commands,
        timeout,
        username_prompt=cfg['username_prompt'],
        password_prompt=cfg['password_prompt'],
        shell_prompt=cfg['prompt'],
        checked=checked,
    )


def olt_cmd(olt_name: str, key: str, timeout: int = 30, **fmt) -> str:
    """
    Run a single named command on an OLT, return output string.
    Example: olt_cmd('OLT1', 'detail_info', onu='gpon-onu_1/5/3:12')
    """
    from olt_service.ownership import assert_flask_direct_olt_access_allowed
    assert_flask_direct_olt_access_allowed()
    cfg = get_olt_config(olt_name)
    c = cmd(cfg, key, **fmt)
    if not c:
        return ''
    prompt = cfg['prompt']
    outs = cm.olt_run(cfg['host'], cfg['username'], cfg['password'],
                      [(c, prompt)], timeout,
                      username_prompt=cfg['username_prompt'],
                      password_prompt=cfg['password_prompt'],
                      shell_prompt=prompt)
    return outs[0] if outs else ''
