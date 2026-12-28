"""
All parsing logic — circuit-id, signals, ONU detail-info, BRAS sessions.
Circuit-id parser is an exact port of the original parsers.py.
"""
import re


# ─── CIRCUIT ID (exact copy of parsers.py) ───────────────────────────────────

RE_GPON_MAIN   = re.compile(r"(?P<port>\d+/\d+/\d+:\d+)[: ](?P<hw>[^: ]+)[: ](?P<cpe>[^: ]+)")
RE_MAC_HW_PORT = re.compile(r"[0-9A-Fa-f:]+::\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}::\d+")
RE_OLT_COLON   = re.compile(r"[^:]+:[^:]+:[0-9a-fA-F]+")
RE_GPON_PORT   = re.compile(r"(\d+/\d+/\d+:\d+)")
RE_MAC_12      = re.compile(r"([0-9a-fA-F]{12})")


def format_mac(mac: str) -> str:
    mac = re.sub(r"[^0-9a-fA-F]", "", mac).lower()
    if len(mac) != 12:
        return mac
    return f"{mac[:4]}.{mac[4:8]}.{mac[8:]}"


def join_wrapped_lines(raw: str, width: int = 79) -> str:
    """
    Join lines wrapped by OLT terminal at `width` characters.
    ZTE wraps long lines without continuation marker.
    """
    result = []
    for line in raw.splitlines():
        line = line.rstrip('\r')
        if result and len(result[-1].rstrip()) >= width:
            result[-1] = result[-1].rstrip() + line
        else:
            result.append(line)
    return '\n'.join(result)



def parse_circuit_id(circuit_id: str, interface: str = "") -> tuple[str, str, str]:
    """
    Exact port of original parsers.py.
    Returns: (hardware, cpe, port)
    """
    hardware, cpe, port = "N/A", "N/A", "N/A"

    if not circuit_id or circuit_id == "N/A":
        if interface and ("pppoe" in interface.lower() or interface.startswith("Bundle-Ether")):
            return "PPPoE", "N/A", interface
        return hardware, cpe, port

    cid = circuit_id.strip()

    # Format 3 (most common): 1/1/4:42:OLT_Name:GPON...
    m = RE_GPON_MAIN.search(cid)
    if m:
        port     = f"gpon-onu_{m.group('port')}"
        hardware = m.group("hw")
        cpe      = m.group("cpe")
        return hardware, cpe, port

    # Format 1: MAC::HW::PORT
    if RE_MAC_HW_PORT.match(cid):
        parts = cid.split("::")
        if len(parts) == 3:
            mac, hardware, port = parts
            cpe = format_mac(mac)
            return hardware, cpe, port

    # Format 2: OLT:PORT:...:CPE
    if RE_OLT_COLON.match(cid):
        parts = cid.split(":")
        if len(parts) >= 4:
            hardware = parts[0]
            cpe      = format_mac(parts[-1])
            middle = parts[1:-1]
            port   = ":".join(middle)
            return hardware, cpe, port

    # Just a GPON port
    m = RE_GPON_PORT.search(cid)
    if m:
        return "GPON", "N/A", f"gpon-onu_{m.group(1)}"

    # PPPoE fallback
    if interface and ("pppoe" in interface.lower() or interface.startswith("Bundle-Ether")):
        return "PPPoE", "N/A", interface

    return hardware, cpe, port


def resolve_olt_name(hardware: str, olts_cfg: list) -> str | None:
    """
    Look up OLT name from settings by hardware string or any alias.
    Returns canonical OLT name or None if not found.
    """
    if not hardware or hardware in ("N/A", "GPON", "PPPoE"):
        return None
    # Точное совпадение, затем без учёта '_' / '-' / пробела (как в Oxidized и UI).
    loose = lambda v: v.strip().lower().replace('_', '-').replace(' ', '-')
    for norm in (str.lower, loose):
        hl = norm(hardware)
        for o in olts_cfg:
            if norm(o['name']) == hl:
                return o['name']
            for a in o.get('aliases', []):
                if norm(a) == hl:
                    return o['name']
    return None


def enrich_session(sess: dict, olts_cfg: list) -> dict:
    """
    Add hardware/cpe/port/parsed_olt/parsed_onu/vendor fields to a BRAS session dict.
    """
    hardware, cpe, port = parse_circuit_id(
        sess.get('circuit_id', ''),
        sess.get('interface', ''),
    )
    sess['hardware']   = hardware
    sess['cpe']        = cpe
    sess['port']       = port
    sess['parsed_olt'] = resolve_olt_name(hardware, olts_cfg)
    sess['parsed_onu'] = port if port.startswith('gpon-onu_') else None

    mac = sess.get('mac', '')
    if mac:
        sess['vendor'] = _mac_vendor(mac)
    else:
        sess['vendor'] = ''

    return sess


# ─── BRAS SESSION PARSER ─────────────────────────────────────────────────────

def parse_bras_sessions(output: str) -> list[dict]:
    if not output or 'No sessions found' in output or 'No active subscriber sessions' in output:
        return []
    sessions = []
    # Split by dashes separator first
    raw_blocks = re.split(r'^-{3,}\n', output, flags=re.MULTILINE) or [output]
    # For blocks containing multiple Interface: lines (no separator between sessions),
    # split further by Interface: boundary
    blocks = []
    for rb in raw_blocks:
        # Count Interface: occurrences
        ifaces = list(re.finditer(r'^Interface:', rb, re.MULTILINE))
        if len(ifaces) > 1:
            # Split into sub-blocks at each Interface: line
            for i, m in enumerate(ifaces):
                end = ifaces[i+1].start() if i+1 < len(ifaces) else len(rb)
                blocks.append(rb[m.start():end])
        else:
            blocks.append(rb)
    for block in blocks:
        if not block.strip():
            continue
        info = {}
        for key, pattern in [
            ('interface',  r'Interface:\s*(.+)'),
            ('vlan',       r'^[ \t]*Outer VLAN ID:[ \t]*([0-9]{1,4})[ \t]*\r?$'),
            ('ip',         r'IPv4 Address:\s*((?:\d+\.\d+\.\d+\.\d+|pending|Unassigned))'),
            ('mac',        r'Mac Address:\s*([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5}|[0-9a-fA-F]{4}\.[0-9a-fA-F]{4}\.[0-9a-fA-F]{4})'),
            ('username',   r'User name:\s*(.+)'),
            ('circuit_id', r'Circuit ID:\s*(.+)'),
            ('created',    r'Created:\s*(.+)'),
            ('in_policy',  r'sub-qos-policy-in len=\s*\d+\s*value=\s*(.+)'),
            ('out_policy', r'sub-qos-policy-out len=\s*\d+\s*value=\s*(.+)'),
        ]:
            m = re.search(pattern, block, re.MULTILINE)
            if m:
                info[key] = m.group(1).strip()
        # Normalize MAC: aa:bb:cc:dd:ee:ff → aabb.ccdd.eeff
        if 'mac' in info and ':' in info['mac']:
            parts = info['mac'].replace(':', '')
            info['mac'] = f"{parts[0:4]}.{parts[4:8]}.{parts[8:12]}"
        if info.get('interface') or info.get('ip'):
            # Strip @domain from username: "user@domain.ru" → "user"
            if 'username' in info and '@' in info['username']:
                info['username'] = info['username'].split('@')[0]
            sessions.append(info)
    return sessions


# ─── TRAFFIC PARSER ──────────────────────────────────────────────────────────

def parse_traffic(output: str) -> dict:
    """Parse 'show interfaces <iface>' for packet/byte counters."""
    in_m  = re.search(r'(\d+)\s+packets output,\s*(\d+)\s+bytes', output)
    out_m = re.search(r'(\d+)\s+packets input,\s*(\d+)\s+bytes',  output)
    return {
        'input_bytes':    int(in_m.group(2))  if in_m  else None,
        'input_packets':  int(in_m.group(1))  if in_m  else None,
        'output_bytes':   int(out_m.group(2)) if out_m else None,
        'output_packets': int(out_m.group(1)) if out_m else None,
    }


# ─── ONU DETAIL-INFO PARSER (from diag.py) ───────────────────────────────────

_RE_KV_LINE      = re.compile(r'^\s*([^:]+?):\s*(.+)$')
_RE_HISTORY_LINE = re.compile(r'\s*(\d+)\s+(\S+\s+\S+)\s+(\S+\s+\S+)(?:\s+(\S+))?')
_ZERO_TIME       = '0000-00-00 00:00:00'


def parse_onu_detail_info(raw: str) -> tuple[dict, list]:
    """
    Mirrors diag.py parse_onu_detail_info exactly.
    Also strips command echo line ('sh gpon onu detail-info ...')
    and detects OLT error responses.
    Returns (info_dict, real_history_list)
    """
    info    = {}
    history = []

    if not raw:
        return info, history

    # Detect OLT error responses
    for line in raw.splitlines():
        s = line.strip()
        if s.startswith('%Error') or s.startswith('%Code'):
            info['_olt_error'] = s
            return info, history

    lines = raw.splitlines()
    # Strip command echo — first line starting with 'sh '
    start = 0
    for i, line in enumerate(lines):
        if line.strip().lower().startswith('sh '):
            start = i + 1
            break
    lines = lines[start:]

    for line in lines:
        m = _RE_HISTORY_LINE.match(line)
        if m:
            history.append({
                'Index':        m.group(1),
                'AuthpassTime': m.group(2),
                'OfflineTime':  m.group(3),
                'Cause':        m.group(4) or '',
            })
            continue
        m = _RE_KV_LINE.match(line)
        if m:
            info[m.group(1).strip()] = m.group(2).strip()

    # Filter like diag.py
    real_history = []
    for e in history:
        auth, offline = e['AuthpassTime'], e['OfflineTime']
        if auth == _ZERO_TIME and offline == _ZERO_TIME:
            continue
        if auth != _ZERO_TIME and offline == _ZERO_TIME:
            e = dict(e, Cause='Online')
        real_history.append(e)

    return info, real_history


def onu_status_from_history(history: list[dict], info: dict | None = None) -> dict:
    """
    Derive ONU status and last-change timestamp.

    Primary source: parsed history rows (AuthpassTime / OfflineTime / Cause).
    Fallback when history is empty: 'Phase state' key from detail-info dict.

    Returns: {status, last_change}
    """
    if not history:
        # Fallback: read Phase state directly from detail-info
        if info:
            phase = (info.get('Phase state') or info.get('phase state') or '').strip().lower()
            if phase:
                status = 'working' if phase == 'working' else phase or 'unknown'
                return {'status': status, 'last_change': ''}
        return {'status': 'unknown', 'last_change': ''}

    last     = history[-1]
    cause    = last.get('Cause', '').strip()
    auth_ts  = last.get('AuthpassTime', '')
    off_ts   = last.get('OfflineTime', '')

    if cause.lower() == 'online' or off_ts == _ZERO_TIME:
        online_rows = [h for h in history if h.get('Cause','').lower() == 'online'
                       or h.get('OfflineTime','') == _ZERO_TIME]
        last_online = max((h.get('AuthpassTime','') for h in online_rows), default=auth_ts)
        return {'status': 'working', 'last_change': last_online}
    else:
        return {'status': cause or 'offline', 'last_change': off_ts}


# ─── SIGNAL PARSER (from diag.py regex_patterns) ─────────────────────────────

_RE_SIG_UP   = re.compile(r'up\s+Rx\s*:\s*([-\d.]+)\(dbm\)\s+Tx:([-\d.]+)\(dbm\)\s+([\d.]+)\(dB\)')
_RE_SIG_DOWN = re.compile(r'down\s+Tx\s*:\s*([-\d.]+)\(dbm\)\s+Rx:([-\d.]+)\(dbm\)\s+([\d.]+)\(dB\)')
# Fallback keyword style
_RE_OLT_RX   = re.compile(r'OLT\s+Rx\s+Power\s*:\s*([-\d.]+)', re.I)
_RE_ONU_TX   = re.compile(r'ONU\s+Tx\s+Power\s*:\s*([-\d.]+)', re.I)
_RE_ONU_RX   = re.compile(r'ONU\s+Rx\s+Power\s*:\s*([-\d.]+)', re.I)
_RE_OLT_TX   = re.compile(r'OLT\s+Tx\s+Power\s*:\s*([-\d.]+)', re.I)
_RE_PORT_SIG = re.compile(r'^(gpon-onu_\d+/\d+/\d+:\d+)\s+([-\d.]+|N/A)\s*\(dbm\)', re.M)
_RE_MAC_ENTRY = re.compile(r'([0-9a-fA-F]{4}\.[0-9a-fA-F]{4}\.[0-9a-fA-F]{4})\s+(\d+)\s+Dynamic')
_RE_ETH_BLOCK = re.compile(r'Interface\s*:\s*(?P<n>\S+)(?P<body>.*?)(?=Interface\s*:|\Z)', re.S)
_RE_ETH_KV    = re.compile(r'^\s*(?P<key>[^:]+):\s*(?P<value>.+)$', re.M)
_RE_ONU_STATE = re.compile(
    r'(?P<idx>\d+/\d+/\d+:\d+)\s+(?P<admin>\S+)\s+(?P<omcc>\S+)\s+(?P<phase>\S+)\s+(?P<channel>\S+)'
)
_RE_ONU_BASE  = re.compile(r'gpon[-_]onu[-_](\d+/\d+/\d+:\d+)\s+\S+\s+\S+\s+SN:(\S+)')
_RE_ONU_STATE_EMPTY  = re.compile(
    r'no related information|no onu\b|no such onu|not exist|onu number:\s*0(?:/0)?\b',
    re.I,
)
_RE_OLT_HARD_ERROR   = re.compile(
    r'^\s*%Error\b|Invalid input|Ambiguous command|Incomplete command|Unknown command|\bError:',
    re.I | re.M,
)
_RE_OLT_CODE_LINE    = re.compile(r'^\s*%Code\b.*$', re.I | re.M)
_RE_ONU_STATE_HEADER = re.compile(
    r'^\s*(?:OnuIndex|Admin\s+State|OMCC\s+State|Phase\s+State|Channel)\b',
    re.I,
)
_RE_CLI_ECHO         = re.compile(r'^\s*(?:sh|show|display)\s+', re.I)
_RE_CLI_PROMPT       = re.compile(r'^\s*[A-Za-z0-9._-]+(?:\([^)]+\))?[#>]\s*$')


class OltOutputError(RuntimeError):
    """Raised when OLT CLI returns an error or unexpected unparseable output."""


class OltOnuNotFoundError(LookupError):
    """Raised when the OLT reports that the requested ONU does not exist."""
    rpc_error_code = "olt_not_found"


_RE_WRITE_FAILURE = re.compile(
    r'^\s*(?:%\s*(?:Error|Code|Invalid|Unknown|Failed|Failure)\b|'
    r'(?:Failed|Failure)\b|(?:Command|Save|Write)\s+failed\b)', re.I)


def check_write_reply(output: str) -> None:
    """A confirmed CLI prompt may have no output; explicit rejections must stop the batch."""
    for line in output.splitlines():
        if _RE_OLT_HARD_ERROR.search(line) or _RE_WRITE_FAILURE.search(line):
            raise OltOutputError(line.strip())


def parse_vlan_info(raw: str, vlan: int) -> dict:
    """ZTE show vlan. Keep compressed GPON/vport ranges as whole lines."""
    fields = {}
    ports = {'untagged': [], 'tagged': []}
    section = None
    for line in raw.splitlines():
        line = line.strip()
        if not line or _RE_CLI_PROMPT.fullmatch(line):
            continue
        header = re.fullmatch(r'port\s*\((untagged|tagged)\)\s*:\s*(.*)', line, re.I)
        if header:
            section = header[1].lower()
            line = header[2]
        if section:
            if line:
                ports[section].append(line)
            continue
        key, sep, value = line.partition(':')
        if sep:
            fields[key.strip().lower()] = value.strip()

    if 'vlanid' not in fields:
        if re.search(r'\bvlan\b.*(?:not exist|not found|doesn.t exist)|no such vlan', raw, re.I):
            return {'found': False, 'vlan': vlan, 'raw': raw}
        raise OltOutputError('Не удалось получить параметры VLAN')
    if fields['vlanid'].lstrip('0') != str(vlan):
        raise OltOutputError('OLT вернула другой VLAN')
    return {'found': True, 'vlan': vlan, 'fields': fields, **ports, 'raw': raw}


def parse_signals(raw: str) -> dict:
    result = {}
    m = _RE_SIG_UP.search(raw)
    if m:
        result['olt_rx']   = float(m.group(1))
        result['onu_tx']   = float(m.group(2))
        result['up_atten'] = float(m.group(3))

    m = _RE_SIG_DOWN.search(raw)
    if m:
        result['olt_tx']   = float(m.group(1))
        result['onu_rx']   = float(m.group(2))
        result['dn_atten'] = float(m.group(3))

    # Fallback
    if not result:
        for key, rx in [('olt_rx', _RE_OLT_RX), ('onu_tx', _RE_ONU_TX),
                         ('onu_rx', _RE_ONU_RX), ('olt_tx', _RE_OLT_TX)]:
            mm = rx.search(raw)
            if mm:
                try:
                    result[key] = float(mm.group(1))
                except ValueError:
                    pass
    return result


def parse_port_signals(raw: str) -> list[dict]:
    return [
        {'onu': m.group(1), 'rx': m.group(2)}
        for m in _RE_PORT_SIG.finditer(raw)
    ]


def parse_mac_table(raw: str) -> list[dict]:
    return [
        {'mac': m.group(1), 'vlan': m.group(2)}
        for m in _RE_MAC_ENTRY.finditer(raw)
    ]


def parse_eth_interfaces(raw: str) -> list[dict]:
    ifaces = []
    for blk in _RE_ETH_BLOCK.finditer(raw):
        iface = {'Interface': blk.group('n')}
        for kv in _RE_ETH_KV.finditer(blk.group('body')):
            iface[kv.group('key').strip()] = kv.group('value').strip()
        ifaces.append(iface)
    # Fallback: compact format "eth_0/1  enable  full-1000"
    if not ifaces:
        for line in raw.splitlines():
            m = re.match(r'\s*(eth_\S+)\s+(\S+)\s+(\S+)', line)
            if m:
                name, admin, oper_speed = m.group(1), m.group(2), m.group(3)
                # full-1000 / half-100 = link up; disable/down = link down
                is_up = oper_speed not in ('disable', 'down', '--') and admin == 'enable'
                ifaces.append({
                    'Interface':   name,
                    'AdminStatus': admin,
                    'OperStatus':  'up' if is_up else 'down',
                    'Speed':       oper_speed,
                })
    return ifaces


def _validate_empty_onu_state_raw(raw_state: str) -> None:
    """Validate that an empty parse_onu_state() result comes from an empty port, not an error."""
    if not raw_state or not raw_state.strip():
        raise OltOutputError('No response from OLT')

    hard = _RE_OLT_HARD_ERROR.search(raw_state)
    if hard:
        for line in raw_state.splitlines():
            if _RE_OLT_HARD_ERROR.search(line):
                raise OltOutputError(line.strip())

    empty_ok = bool(_RE_ONU_STATE_EMPTY.search(raw_state))
    if not empty_ok:
        code_m = _RE_OLT_CODE_LINE.search(raw_state)
        if code_m:
            raise OltOutputError(code_m.group(0).strip())

    if empty_ok:
        return

    lines = [ln.strip() for ln in raw_state.splitlines() if ln.strip()]
    if lines and _RE_CLI_ECHO.match(lines[0]):
        lines = lines[1:]
    if lines and _RE_CLI_PROMPT.match(lines[-1]):
        lines = lines[:-1]

    has_header = any(_RE_ONU_STATE_HEADER.match(ln) for ln in lines)
    leftover = [
        ln for ln in lines
        if not _RE_ONU_STATE_HEADER.match(ln) and not re.fullmatch(r'[-=_]+', ln)
    ]
    if leftover:
        raise OltOutputError(f'Unexpected onu_state output: {leftover[0][:160]}')
    if not has_header:
        raise OltOutputError('No onu_state data in OLT response')


def parse_onu_state(raw_state: str, raw_baseinfo: str = '', *, strict: bool = False) -> list[dict]:
    """Parse 'sh gpon onu state' output and optionally merge SNs from 'baseinfo'."""
    if strict and raw_state:
        hard = _RE_OLT_HARD_ERROR.search(raw_state)
        if hard:
            for line in raw_state.splitlines():
                if _RE_OLT_HARD_ERROR.search(line):
                    raise OltOutputError(line.strip())

    sn_map = {m.group(1): m.group(2) for m in _RE_ONU_BASE.finditer(raw_baseinfo)}
    states = []
    for line in raw_state.splitlines():
        m = _RE_ONU_STATE.match(line.strip())
        if m:
            g = m.groupdict()
            states.append({
                'idx': g['idx'], 'admin': g['admin'], 'omcc': g['omcc'],
                'phase': g['phase'], 'channel': g['channel'],
                'sn': sn_map.get(g['idx'], ''),
            })
    if strict and not states:
        _validate_empty_onu_state_raw(raw_state)
    return states


def parse_uncfg_onus(raw: str) -> list[dict]:
    """
    Parse 'sh pon onu uncfg' output.
    Format:
      gpon-olt_1/1/8      POINT-ONU-XPON       GPON1D94D53B       1234567890
    Columns: OltIndex, Model, SN, PW
    """
    onus = []
    # New format: gpon-olt_X/X/X   MODEL   SN   PW
    _RE_NEW = re.compile(
        r'^\s*(gpon[-_]olt[-_](\d+/\d+/\d+))\s+(\S+)\s+([A-Za-z0-9]{12,16})\s*(\S*)\s*$', re.M)
    for m in _RE_NEW.finditer(raw):
        onus.append({
            'onu_iface': '',
            'port':      m.group(1),           # gpon-olt_1/1/8
            'lead':      0,
            'sn':        m.group(4),
            'model':     m.group(3),           # POINT-ONU-XPON, F620G, etc.
            'state':     'discovered',
        })
    if onus:
        return onus
    # Old format fallback: gpon-onu_X/X/X:N   SN   STATE
    _RE_OLD = re.compile(r'^\s*(gpon-onu_(\d+/\d+/\d+):(\d+))\s+(\S+)\s+(\S+)\s*$', re.M)
    for m in _RE_OLD.finditer(raw):
        onus.append({
            'onu_iface': m.group(1),
            'port':      f'gpon-olt_{m.group(2)}',
            'lead':      int(m.group(3)),
            'sn':        m.group(4),
            'model':     '',
            'state':     m.group(5),
        })
    return onus



# Built-in fallback for ZTE C620 (types = onu service-profile names on that platform)
C620_DEFAULT_MODEL_MAP = [
    {'model': 'F620G',          'type': '4ETH-bridge', 'vendor': 'zte_c620'},
    {'model': 'POINT-ONU-XPON', 'type': '1ETH-bridge', 'vendor': 'zte_c620'},
]


def resolve_onu_type(model: str, model_map: list, vendor: str = 'zte') -> str:
    """
    Resolve ONU type from model name using configured mapping.
    model_map: [{'model': 'F620G', 'type': 'ZTEG-F620G', 'vendor': ''|'zte_c620'}, ...]
    Entries without 'vendor' apply to every platform except zte_c620;
    entries with vendor='zte_c620' apply only to C620 (built-in defaults appended).
    Matches by substring (case-insensitive). Returns matched type or ''.
    """
    if not model:
        return ''
    is_c620 = (vendor or '').lower() == 'zte_c620'
    entries = list(model_map or [])
    if is_c620:
        entries += C620_DEFAULT_MODEL_MAP
    model_upper = model.upper()
    for entry in entries:
        ev = (entry.get('vendor') or '').lower()
        if is_c620 != (ev == 'zte_c620'):
            continue
        if entry.get('model', '').upper() and entry.get('model', '').upper() in model_upper:
            return entry.get('type', '')
    return ''

def parse_free_lead(raw: str) -> int | None:
    """
    Find first free ONU lead (1-128).
    Handles two output formats:
    1. sh gpon onu state <port> -- bare integer first column: 1 enable enable working auto
    2. Full address: gpon-onu_1/1/3:2   ZTEGC123   discovered
    Returns None if all 128 leads are occupied.
    """
    occupied: set[int] = set()
    # Pattern 1: full gpon-onu_X/X/X:N address
    for m in re.finditer(r'\d+/\d+/\d+:(\d+)', raw):
        n = int(m.group(1))
        if 1 <= n <= 128:
            occupied.add(n)
    # Pattern 2: bare integer first column (state output)
    if not occupied:
        for line in raw.splitlines():
            parts = line.split()
            if parts and parts[0].isdigit():
                n = int(parts[0])
                if 1 <= n <= 128:
                    occupied.add(n)
    lead = 1
    while lead <= 128 and lead in occupied:
        lead += 1
    return lead if lead <= 128 else None


# ─── MAC VENDOR (mirrors diag.py: AsyncMacLookup + persistent mac.db cache) ──

import os as _os
import asyncio as _asyncio
import threading as _threading
import logging as _logging

_mac_log = _logging.getLogger('mac_vendor')

# In-memory OUI→vendor cache (key: 6-char uppercase hex OUI)
_mac_cache: dict[str, str] = {}

# Persistent cache file path — same convention as diag.py (BaseMacLookup.cache_path)
_MAC_DB = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), 'mac.db')

# Singleton MacLookup instance, initialised once
_ml = None
_ml_lock = _threading.Lock()


def _get_ml():
    """
    Return initialised MacLookup singleton.
    On first call: sets cache_path, loads DB, updates from internet if DB missing.
    Thread-safe via _ml_lock.
    """
    global _ml
    if _ml is not None:
        return _ml
    with _ml_lock:
        if _ml is not None:
            return _ml
        try:
            from mac_vendor_lookup import MacLookup, BaseMacLookup
            BaseMacLookup.cache_path = _MAC_DB
            ml = MacLookup()
            if not _os.path.exists(_MAC_DB):
                _mac_log.info('mac.db not found — downloading vendor list...')
                try:
                    # update_vendors is async in some versions, sync in others
                    result = ml.update_vendors()
                    if _asyncio.iscoroutine(result):
                        loop = _asyncio.new_event_loop()
                        loop.run_until_complete(result)
                        loop.close()
                    _mac_log.info('mac.db downloaded OK')
                except Exception as e:
                    _mac_log.warning(f'Could not download vendor list: {e}')
            _ml = ml
        except ImportError:
            _mac_log.warning('mac-vendor-lookup not installed — pip install mac-vendor-lookup')
            _ml = None
        except Exception as e:
            _mac_log.warning(f'MacLookup init failed: {e}')
            _ml = None
    return _ml


def _mac_vendor(mac: str) -> str:
    """
    Look up vendor string for a MAC address.
    Two-level cache:
      1. In-memory dict keyed by OUI (fast, process-lifetime)
      2. Persistent mac.db file (survives restarts, same as diag.py)
    """
    # Normalise to 12 uppercase hex chars for OUI extraction
    oui = re.sub(r'[-:.]', '', mac)[:6].upper()
    if not oui or len(oui) < 6:
        return ''

    if oui in _mac_cache:
        return _mac_cache[oui]

    ml = _get_ml()
    if ml is None:
        return ''

    try:
        vendor = ml.lookup(mac)
    except KeyError:
        vendor = ''          # OUI not in DB
    except Exception as e:
        _mac_log.debug(f'lookup {mac}: {e}')
        vendor = ''

    _mac_cache[oui] = vendor
    return vendor
