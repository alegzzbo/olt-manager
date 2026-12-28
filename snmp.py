"""
SNMP layer — gufo-snmp based, async, runs in CM's asyncio loop.

Key OLT OIDs (standard + ZTE-specific):
  sysDescr        1.3.6.1.2.1.1.1.0
  sysUpTime       1.3.6.1.2.1.1.3.0
  sysName         1.3.6.1.2.1.1.5.0
  ifDescr         1.3.6.1.2.1.2.2.1.2.<ifIndex>
  ifAdminStatus   1.3.6.1.2.1.2.2.1.7.<ifIndex>   1=no shutdown 2=shutdown
  ifOperStatus    1.3.6.1.2.1.2.2.1.8.<ifIndex>   1=up 2=down
  ifInOctets      1.3.6.1.2.1.2.2.1.10.<ifIndex>
  ifOutOctets     1.3.6.1.2.1.2.2.1.16.<ifIndex>
  ifHCInOctets    1.3.6.1.2.1.31.1.1.1.6.<ifIndex>  (64-bit)
  ifHCOutOctets   1.3.6.1.2.1.31.1.1.1.10.<ifIndex>
  ifAlias         1.3.6.1.2.1.31.1.1.1.18.<ifIndex>  (description)

All public functions are async and designed to be called via
  asyncio.run_coroutine_threadsafe(snmp_xxx(...), cm._loop)
or directly inside async routes via
  await run_in_executor(None, lambda: asyncio.run(snmp_xxx(...)))
"""
from __future__ import annotations
import asyncio
import logging
import re
log = logging.getLogger(__name__)

# ── OID constants ─────────────────────────────────────────────────────────────
OID_SYS_DESCR        = '1.3.6.1.2.1.1.1.0'
OID_SYS_UPTIME       = '1.3.6.1.2.1.1.3.0'
OID_SYS_NAME         = '1.3.6.1.2.1.1.5.0'
OID_SYS_CONTACT      = '1.3.6.1.2.1.1.4.0'
OID_SYS_LOCATION     = '1.3.6.1.2.1.1.6.0'

OID_IF_TABLE         = '1.3.6.1.2.1.2.2.1'
OID_IF_DESCR         = '1.3.6.1.2.1.2.2.1.2'
OID_IF_ADMIN_STATUS  = '1.3.6.1.2.1.2.2.1.7'
OID_IF_OPER_STATUS   = '1.3.6.1.2.1.2.2.1.8'
OID_IF_IN_OCTETS     = '1.3.6.1.2.1.2.2.1.10'
OID_IF_OUT_OCTETS    = '1.3.6.1.2.1.2.2.1.16'
OID_IF_HC_IN         = '1.3.6.1.2.1.31.1.1.1.6'
OID_IF_HC_OUT        = '1.3.6.1.2.1.31.1.1.1.10'
OID_IF_ALIAS         = '1.3.6.1.2.1.31.1.1.1.18'
OID_IF_NAME          = '1.3.6.1.2.1.31.1.1.1.1'   # ifName — short interface name
OID_IF_SPEED         = '1.3.6.1.2.1.2.2.1.5'
OID_IF_HIGH_SPEED    = '1.3.6.1.2.1.31.1.1.1.15'  # Mbps

# ZTE ONU MAC address table
# .1.3.6.1.4.1.3902.1082.40.10.2.1.2.1.50.1.<port_ifIndex>.<ont_ifIndex>.<vlan>.<mac6octets>
_ZTE_ONU_MAC_TABLE   = '1.3.6.1.4.1.3902.1082.40.10.2.1.2.1.50.1'


def _session(host: str, community: str, timeout: float = 5.0):
    # All SNMP operations converge here; reject Flask-local transport before
    # importing/constructing the SNMP session when the standalone service owns OLTs.
    from olt_service.ownership import assert_flask_direct_olt_access_allowed
    assert_flask_direct_olt_access_allowed()
    from gufo.snmp.aio import SnmpSession
    return SnmpSession(addr=host, community=community, timeout=timeout)


# ── Basic system info ─────────────────────────────────────────────────────────

async def get_sys_info(host: str, community: str, timeout: float = 5.0) -> dict:
    """
    Fetch basic system info via SNMP GET.
    Returns: {name, descr, uptime_ticks, uptime_str, contact, location}
    """
    oids = [OID_SYS_NAME, OID_SYS_DESCR, OID_SYS_UPTIME,
            OID_SYS_CONTACT, OID_SYS_LOCATION]
    try:
        async with _session(host, community, timeout) as s:
            results = await s.get_many(oids)
        uptime_ticks = results.get(OID_SYS_UPTIME, 0)
        uptime_sec   = int(uptime_ticks) // 100 if uptime_ticks else 0
        d, h, m      = uptime_sec // 86400, (uptime_sec % 86400) // 3600, (uptime_sec % 3600) // 60
        uptime_str   = f'{d}d {h}h {m}m' if d else f'{h}h {m}m'
        def _s(v):
            if isinstance(v, (bytes, bytearray)):
                return v.decode('ascii', errors='replace').strip()
            return str(v or '').strip()
        return {
            'name':         _s(results.get(OID_SYS_NAME,     '')),
            'descr':        _s(results.get(OID_SYS_DESCR,    '')),
            'uptime_ticks': uptime_ticks,
            'uptime_str':   uptime_str,
            'contact':      _s(results.get(OID_SYS_CONTACT,  '')),
            'location':     _s(results.get(OID_SYS_LOCATION, '')),
        }
    except Exception as e:
        log.warning(f'get_sys_info {host}: {e}')
        return {'error': str(e)}


# ── Interface table ───────────────────────────────────────────────────────────

async def get_gpon_ports(host: str, community: str, timeout: float = 8.0) -> list[dict]:
    """Discover physical GPON interfaces via IF-MIB::ifDescr, including ports without ONU."""
    from validators import canon_iface

    ports = []
    async with _session(host, community, timeout=timeout) as session:
        async for oid, value in session.getbulk(OID_IF_DESCR):
            name = value.decode('ascii', errors='replace') if isinstance(value, bytes) else str(value)
            name = canon_iface(name.strip())
            match = re.fullmatch(r'gpon-olt_(\d+)/(\d+)/(\d+)', name)
            if match:
                coordinates = tuple(map(int, match.groups()))
                ports.append((coordinates, {
                    'id': name,
                    'name': name,
                    'ifindex': int(oid.rsplit('.', 1)[1]),
                }))
    return [port for _, port in sorted(ports, key=lambda entry: entry[0])]


def get_gpon_ports_sync(host: str, community: str, timeout: float = 8.0) -> list[dict]:
    """Synchronous wrapper for get_gpon_ports()."""
    return asyncio.run(get_gpon_ports(host, community, timeout=timeout))


def _gpon_coordinates(*values) -> tuple[int, int, int] | None:
    """Accept only physical GPON names, never ONU, subinterfaces or XGEI."""
    result = None
    for value in values:
        if isinstance(value, bytes):
            value = value.decode('ascii', errors='replace')
        name = str(value or '').strip().lower()
        if name.startswith(('xgei', 'gei', 'gpon_onu-', 'gpon-onu_', 'vport')):
            return None
        match = re.fullmatch(r'(?:gpon-olt_|gpon_|gpon_olt-)(\d+)/(\d+)/(\d+)', name)
        if match:
            coords = tuple(map(int, match.groups()))
            if min(coords) < 1 or (result and coords != result):
                return None
            result = coords
    return result


async def _walk_gpon_indices(session) -> dict:
    labels = {}
    for base in (OID_IF_NAME, OID_IF_DESCR):
        async for oid, value in session.getbulk(base):
            if not oid.startswith(base + '.'):
                continue
            idx = int(oid.rsplit('.', 1)[1])
            labels.setdefault(idx, []).append(value)
    return {idx: coords for idx, names in labels.items() if (coords := _gpon_coordinates(*names))}


async def _gpon_admin_ports(session) -> list[dict]:
    """Discover physical ports first, then request ifAdminStatus only for those indices."""
    ports = await _walk_gpon_indices(session)
    rows = []
    indices = sorted(ports, key=ports.get)
    for offset in range(0, len(indices), 16):
        batch = indices[offset:offset + 16]
        oids = [f'{OID_IF_ADMIN_STATUS}.{idx}' for idx in batch]
        try:
            values = await session.get_many(oids)
        except TimeoutError:
            # A lost response must not erase the other batches or imply shutdown.
            values = {}
        for idx, oid in zip(batch, oids):
            shelf, slot, port = ports[idx]
            value = values.get(oid)
            rows.append({'olt_port': f'gpon-olt_{shelf}/{slot}/{port}', 'ifindex': idx,
                         'if_admin_status': value if value in (1, 2) else None})
    return rows


async def _gpon_port_index(session, olt_port: str, c620: bool) -> int | None:
    """Resolve the actual IF-MIB index, independently of private ONU tables."""
    shelf, slot, port, _ = _parse_port(olt_port)
    if min(shelf, slot, port) < 1:
        return None
    target = (shelf, slot, port)

    # C320 IF-MIB can number slots and ports from zero. Never trust a
    # calculated index unless the device confirms the physical port name.
    candidates = [_encode_c600(shelf, slot, port)]
    if not c620:
        candidates[:0] = [_encode_c300(shelf, slot - 1, port - 1), _encode_c300(shelf, slot, port)]
    columns = (OID_IF_NAME, OID_IF_DESCR)
    probes = [f'{base}.{idx}' for idx in candidates for base in columns]
    try:
        values = await session.get_many(probes)
    except Exception:
        values = {}  # Some agents reject GETs containing nonexistent indices.
    for idx in candidates:
        if _gpon_coordinates(*(values.get(f'{base}.{idx}') for base in columns)) == target:
            return idx
    ports = await _walk_gpon_indices(session)
    return next((idx for idx, coords in ports.items() if coords == target), None)


async def get_gpon_admin(host: str, community: str, olt_port: str | None, vendor: str) -> dict:
    """Read one port or the entire GPON inventory for C320/C620."""
    async with asyncio.timeout(25 if olt_port is None else 6), _session(host, community, timeout=2.0) as session:
        c620 = vendor == 'zte_c620'
        if not c620:
            descr = await session.get(OID_SYS_DESCR)
            if isinstance(descr, bytes):
                descr = descr.decode('ascii', errors='replace')
            model = re.search(r'(?<![A-Z0-9])C(320|620)(?![A-Z0-9])', str(descr), re.I)
            if not model:
                return {'supported': False}
            c620 = model[1] == '620'
        if olt_port is None:
            return {'ports': await _gpon_admin_ports(session)}
        idx = await _gpon_port_index(session, olt_port, c620)
        if idx is None:
            return {'if_admin_status': None, 'ifindex': None}
        value = await session.get(f'{OID_IF_ADMIN_STATUS}.{idx}')
        return {'if_admin_status': value if value in (1, 2) else None, 'ifindex': idx}


async def get_interfaces_with_traffic(host: str, community: str,
                                      interval: float = 5.0) -> list[dict]:
    """
    Single combined walk: interface metadata + two-poll traffic measurement.

    First poll: ifName, ifDescr, ifAlias, ifOperStatus, ifHighSpeed, ifHCIn, ifHCOut
    Sleep interval seconds.
    Second poll: ifHCIn, ifHCOut  (counters only — fast)

    Returns list of dicts sorted by ifName (natural order):
      {index, name, descr, alias, status, speed_mbps,
       in_octets, out_octets,      ← absolute counters from poll-2
       in_bps, out_bps,            ← computed over interval
       in_pct, out_pct}            ← % of link speed (None if speed unknown)
    """
    import re as _re

    def _str(v):
        if isinstance(v, (bytes, bytearray)):
            return v.decode('ascii', errors='replace').strip()
        return str(v or '').strip()

    def _int(v, default=0):
        try:
            return int(v or default)
        except (TypeError, ValueError):
            return default

    def _sort_key(x):
        return [int(p) if p.isdigit() else p
                for p in _re.split(r'(\d+)', x['name'] or '')]

    try:
        # ── Poll 1: metadata + initial counters (7 tables concurrently) ───────
        async def _col(oid, conv, tmo):
            async with _session(host, community, tmo) as s:
                return {o.split('.')[-1]: conv(v) async for o, v in s.getbulk(oid)}

        names, descrs, aliases, statuses, speeds, t1_in, t1_out = await asyncio.gather(
            _col(OID_IF_NAME,        _str,                 interval + 5),
            _col(OID_IF_DESCR,       _str,                 interval + 5),
            _col(OID_IF_ALIAS,       _str,                 interval + 5),
            _col(OID_IF_OPER_STATUS, lambda v: _int(v, 2), interval + 5),
            _col(OID_IF_HIGH_SPEED,  _int,                 interval + 5),
            _col(OID_IF_HC_IN,       _int,                 interval + 5),
            _col(OID_IF_HC_OUT,      _int,                 interval + 5))

        await asyncio.sleep(interval)

        # ── Poll 2: counters only ─────────────────────────────────────────────
        t2_in, t2_out = await asyncio.gather(
            _col(OID_IF_HC_IN,  _int, 10),
            _col(OID_IF_HC_OUT, _int, 10))

        # ── Build result ──────────────────────────────────────────────────────
        all_idx = sorted(set(names) | set(descrs), key=int)
        result = []
        for idx in all_idx:
            name      = names.get(idx) or descrs.get(idx, '')
            speed_mbps = speeds.get(idx, 0)
            speed_bps  = speed_mbps * 1_000_000

            d_in  = max(0, t2_in.get(idx, 0)  - t1_in.get(idx, 0))
            d_out = max(0, t2_out.get(idx, 0) - t1_out.get(idx, 0))
            in_bps  = int(d_in  * 8 / interval)
            out_bps = int(d_out * 8 / interval)

            result.append({
                'index':      int(idx),
                'name':       name,
                'descr':      descrs.get(idx, ''),
                'alias':      aliases.get(idx, ''),
                'status':     'up' if statuses.get(idx, 2) == 1 else 'down',
                'speed_mbps': speed_mbps,
                'in_octets':  t2_in.get(idx, 0),
                'out_octets': t2_out.get(idx, 0),
                'in_bps':     in_bps,
                'out_bps':    out_bps,
                'in_pct':     round(in_bps  / speed_bps * 100, 1) if speed_bps else None,
                'out_pct':    round(out_bps / speed_bps * 100, 1) if speed_bps else None,
            })

        return sorted(result, key=_sort_key)

    except Exception as e:
        log.warning(f'get_interfaces_with_traffic {host}: {e}')
        return []


# Keep legacy functions for backward compat with port_interface route
async def get_interfaces(host: str, community: str,
                         timeout: float = 10.0) -> list[dict]:
    """Metadata only — no traffic. Use get_interfaces_with_traffic for full data."""
    import re as _re

    def _str(v):
        if isinstance(v, (bytes, bytearray)):
            return v.decode('ascii', errors='replace').strip()
        return str(v or '').strip()

    try:
        async with _session(host, community, timeout) as s:
            names    = {oid.split('.')[-1]: _str(v) async for oid, v in s.getbulk(OID_IF_NAME)}
            descrs   = {oid.split('.')[-1]: _str(v) async for oid, v in s.getbulk(OID_IF_DESCR)}
            aliases  = {oid.split('.')[-1]: _str(v) async for oid, v in s.getbulk(OID_IF_ALIAS)}
            statuses = {oid.split('.')[-1]: v        async for oid, v in s.getbulk(OID_IF_OPER_STATUS)}
            speeds   = {oid.split('.')[-1]: v        async for oid, v in s.getbulk(OID_IF_HIGH_SPEED)}

        def _sort_key(x):
            return [int(p) if p.isdigit() else p
                    for p in _re.split(r'(\d+)', x['name'] or '')]

        ifaces = []
        for idx in sorted(set(names) | set(descrs), key=int):
            name   = names.get(idx, '') or descrs.get(idx, '')
            status = int(statuses.get(idx, 2) or 2)
            ifaces.append({
                'index':      int(idx),
                'name':       name,
                'descr':      descrs.get(idx, ''),
                'alias':      aliases.get(idx, ''),
                'status':     'up' if status == 1 else 'down',
                'speed_mbps': int(speeds.get(idx, 0) or 0),
            })
        return sorted(ifaces, key=_sort_key)
    except Exception as e:
        log.warning(f'get_interfaces {host}: {e}')
        return []


async def get_traffic(host: str, community: str,
                      timeout: float = 10.0) -> list[dict]:
    """Raw ifHC counter snapshot. Use get_interfaces_with_traffic for combined data."""
    try:
        async with _session(host, community, timeout) as s:
            in_oct  = {oid.split('.')[-1]: int(v or 0)
                       async for oid, v in s.getbulk(OID_IF_HC_IN)}
            out_oct = {oid.split('.')[-1]: int(v or 0)
                       async for oid, v in s.getbulk(OID_IF_HC_OUT)}
        return [{'index': int(idx), 'in_octets': in_oct.get(idx, 0),
                 'out_octets': out_oct.get(idx, 0)}
                for idx in sorted(set(in_oct) | set(out_oct), key=int)]
    except Exception as e:
        log.warning(f'get_traffic {host}: {e}')
        return []


async def get_bandwidth(host: str, community: str,
                        interval: float = 5.0) -> list[dict]:
    """Backward compat wrapper → get_interfaces_with_traffic."""
    rows = await get_interfaces_with_traffic(host, community, interval)
    return [r for r in rows if r['in_bps'] > 0 or r['out_bps'] > 0]


# ── Sync wrappers for Flask routes ───────────────────────────────────────────
# Flask routes run in gunicorn gthread workers (sync context).
# Use run_in_executor to call async functions without blocking.

def snmp_sys_info_sync(host: str, community: str, timeout: float = 5.0) -> dict:
    """Synchronous wrapper — safe to call from Flask route handlers."""
    return asyncio.run(get_sys_info(host, community, timeout))


def snmp_traffic_sync(host: str, community: str, timeout: float = 10.0) -> list[dict]:
    """Return current ifHC octets snapshot (no interval — just current values)."""
    return asyncio.run(get_traffic(host, community, timeout))


def snmp_interfaces_with_traffic_sync(host: str, community: str,
                                       interval: float = 5.0) -> list[dict]:
    """Combined metadata + traffic — main function for SNMP tab."""
    return asyncio.run(get_interfaces_with_traffic(host, community, interval))


def snmp_interfaces_sync(host: str, community: str, timeout: float = 10.0) -> list[dict]:
    return asyncio.run(get_interfaces(host, community, timeout))


def snmp_bandwidth_sync(host: str, community: str, interval: float = 5.0) -> list[dict]:
    return asyncio.run(get_bandwidth(host, community, interval))


# ── Platform detection: C300/C320 ("c300") vs C600/C620/C650 "Titan" ("c600") ──
# C300/C320: private branch .3902.1012.* / .1015.*, ifIndex = (1<<28)|(slot<<16)|(port<<8)
# C600/C620: private branch .3902.1082.500.*, ifIndex = (0x11<<24)|(shelf<<16)|(slot<<8)|port
#            sysObjectID = 1.3.6.1.4.1.3902.1082.1001.620.1.1 (C620)
import re as _re
import threading as _threading
import time as _time

OID_SYS_OBJECT_ID  = '1.3.6.1.2.1.1.2.0'
_C600_OBJID_PREFIX = '1.3.6.1.4.1.3902.1082.1001.6'
_C600_DESCR_RE     = _re.compile(r'(?<![A-Z0-9])C6(?:00|20|50|80)(?![A-Z0-9])', _re.I)

_PLATFORM_CACHE: dict = {}                 # host -> (platform, expires_monotonic)
_PLATFORM_LOCK = _threading.Lock()
_PLATFORM_TTL      = 3600.0                # successful detection
_PLATFORM_ERR_TTL  = 60.0                  # failed detection → fallback c300, retry soon


def _platform_cached(host: str) -> str | None:
    with _PLATFORM_LOCK:
        e = _PLATFORM_CACHE.get(host)
        if e and e[1] > _time.monotonic():
            return e[0]
        return None


def _platform_store(host: str, platform: str, ttl: float) -> None:
    with _PLATFORM_LOCK:
        _PLATFORM_CACHE[host] = (platform, _time.monotonic() + ttl)


def forget_platform(host: str | None = None) -> None:
    """Drop cached platform (all hosts or one) — e.g. after OLT replacement."""
    with _PLATFORM_LOCK:
        if host is None:
            _PLATFORM_CACHE.clear()
        else:
            _PLATFORM_CACHE.pop(host, None)


def _platform_hint(host: str) -> str | None:
    """OLT explicitly configured as vendor zte_c620 → 'c600' without any SNMP request."""
    try:
        from db import load_settings
        for o in load_settings().get('olts', []):
            if o.get('host') == host and (o.get('vendor') or '').lower() == 'zte_c620':
                return 'c600'
    except Exception:
        pass
    return None


_CLI_C6_CACHE: dict = {}


async def detect_cli_c6xx(host: str, community: str, timeout: float = 2.0) -> bool:
    """True only if sysObjectID is .1082.* AND sysDescr names C600/C620/C650/C680.
    Used to pick gpon_onu- CLI naming; a C320 on the .1082 platform stays False."""
    import time as _t
    c = _CLI_C6_CACHE.get(host)
    if c and c[1] > _t.monotonic():
        return c[0]
    res, ttl = False, 3600.0
    try:
        async with _session(host, community, timeout) as s:
            objid = str(await s.get(OID_SYS_OBJECT_ID) or '').lstrip('.')
        async with _session(host, community, timeout) as s:
            descr = await s.get(OID_SYS_DESCR)
        if isinstance(descr, (bytes, bytearray)):
            descr = descr.decode('ascii', errors='replace')
        res = (objid + '.').startswith(_C600_OBJID_PREFIX) and bool(_C600_DESCR_RE.search(str(descr or '')))
    except Exception as e:
        log.debug(f'detect_cli_c6xx {host}: {e!r}')
        ttl = 60.0
    _CLI_C6_CACHE[host] = (res, _t.monotonic() + ttl)
    return res


async def _detect_platform(host: str, community: str, timeout: float = 3.0) -> str:
    """Return 'c600' or 'c300' (cached per host, thread-safe)."""
    cached = _platform_cached(host)
    if cached:
        return cached
    hint = _platform_hint(host)
    if hint:
        _platform_store(host, hint, _PLATFORM_TTL)
        return hint
    try:
        async with _session(host, community, timeout) as s:
            objid = str(await s.get(OID_SYS_OBJECT_ID) or '').lstrip('.')
        plat = 'c600' if (objid + '.').startswith(_C600_OBJID_PREFIX) else 'c300'
        _platform_store(host, plat, _PLATFORM_TTL)
        return plat
    except Exception as e:
        log.debug(f'_detect_platform {host}: sysObjectID failed: {e!r}')
    try:
        async with _session(host, community, timeout) as s:
            descr = await s.get(OID_SYS_DESCR)
        if isinstance(descr, (bytes, bytearray)):
            descr = descr.decode('ascii', errors='replace')
        plat = 'c600' if _C600_DESCR_RE.search(str(descr or '')) else 'c300'
        _platform_store(host, plat, _PLATFORM_TTL)
        return plat
    except Exception as e:
        log.debug(f'_detect_platform {host}: sysDescr failed: {e!r} — fallback c300')
    _platform_store(host, 'c300', _PLATFORM_ERR_TTL)   # don't cache errors for long
    return 'c300'


def detect_platform_sync(host: str, community: str, timeout: float = 3.0) -> str:
    cached = _platform_cached(host)
    if cached:
        return cached
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(_detect_platform(host, community, timeout))
    finally:
        loop.close()


# ── ifIndex encode / decode ───────────────────────────────────────────────────
# Based on ZTE MIB encoding.
#  c300: 4-bit type | 4-bit shelf | 4-bit slot...  → (1<<28)|(slot<<16)|(port<<8)
#  c600: (0x11<<24)|(shelf<<16)|(slot<<8)|port     (gpon_olt-1/1/1 = 0x11010101)

def _encode_c300(shelf: int, slot: int, port: int) -> int:
    return (1 << 28) | ((slot & 0xFF) << 16) | ((port & 0xFF) << 8)


def _encode_c600(shelf: int, slot: int, port: int) -> int:
    return (0x11 << 24) | ((shelf & 0xFF) << 16) | ((slot & 0xFF) << 8) | (port & 0xFF)


def _decode_c300(n: int) -> tuple:
    return (n >> 28) & 0xF, (n >> 16) & 0xFF, (n >> 8) & 0xFF


def _decode_c600(n: int) -> tuple:
    return (n >> 16) & 0xFF, (n >> 8) & 0xFF, n & 0xFF


def _encode_port_ifindex(shelf: int, slot: int, port: int, family: str = 'c300') -> int:
    return (_encode_c600 if family == 'c600' else _encode_c300)(shelf, slot, port)


def _decode_port_ifindex(val, family: str = 'c300') -> str:
    """ifIndex → 'shelf/slot/port'."""
    sh, sl, po = (_decode_c600 if family == 'c600' else _decode_c300)(int(val))
    return f'{sh}/{sl}/{po}'


def _parse_port(s: str) -> tuple:
    """
    'gpon-olt_1/2/3' | 'gpon-onu_1/2/3:5' | 'gpon_onu-1/2/3:5' | '1/2/3' | '2/3'
    → (shelf, slot, port, onu_id|None). Missing shelf defaults to 1.
    """
    s = _re.sub(r'^[A-Za-z_\-]+', '', (s or '').strip())
    ont = None
    if ':' in s:
        s, o = s.rsplit(':', 1)
        ont = int(o)
    p = [int(x) for x in s.split('/')]
    if len(p) == 2:
        p = [1] + p
    return p[-3], p[-2], p[-1], ont


def zte_oid_to_pon_port(portdec: int, family: str = 'c300') -> str:
    """Decode ZTE port ifIndex to 'shelf/slot/port'."""
    return _decode_port_ifindex(portdec, family)


def zte_oid_to_onu_iface(portdec: int, family: str = 'c300') -> str:
    """Same as zte_oid_to_pon_port — uncfg ONU table suffix encodes the PON port."""
    return _decode_port_ifindex(portdec, family)


def zte_onu_iface_to_oid(iface: str, family: str = 'c300') -> int:
    """Encode 'gpon-olt_s/sl/p' (or any C320/C620 style name) to port ifIndex."""
    shelf, slot, port, _ = _parse_port(iface)
    return _encode_port_ifindex(shelf, slot, port, family)


def zte_ont_ifIndex(shelf: int, slot: int, port: int, ont_id: int) -> int:
    """
    ONT ifIndex for MAC/service lookup (same on C300 and C620):
      ((2 & 0x1F) << 27) | ((ont_id & 0x7FF) << 16) | (1 << 8)
    """
    return (2 << 27) | ((ont_id & 0x7FF) << 16) | (1 << 8) | 0


# ── ZTE GPON private MIB ──────────────────────────────────────────────────────
# Enterprise OID: 1.3.6.1.4.1.3902 (ZTE)
# Other vendors (Huawei, BDCOM) have different enterprise OIDs — telnet fallback.

_ZTE_GPON_ONU_TABLE        = '1.3.6.1.4.1.3902.1012.3.28.1'
_ZTE_GPON_ONU_SN           = '1.3.6.1.4.1.3902.1012.3.28.1.3'
_ZTE_GPON_ONU_SN_PORT      = '1.3.6.1.4.1.3902.1012.3.28.1.1.5'
_ZTE_GPON_ONU_LAST_OFFLINE = '1.3.6.1.4.1.3902.1012.3.28.2.1.6'
_ZTE_GPON_ONU_OFFLINE_CAUSE= '1.3.6.1.4.1.3902.1012.3.28.2.1.7'
# Cause map: 1=Unknown, 2=LOS, 3=LOSi, 7=LOAMi, 9=DyingGasp, 12=Reboot, 13=Shutdown
_OFFLINE_CAUSE_MAP = {1:'Unknown', 2:'LOS', 3:'LOSi', 4:'LOFi', 5:'SF',
                      6:'SD', 7:'LOAMi', 8:'LOAMd', 9:'DyingGasp', 10:'Auth',
                      12:'Reboot', 13:'Shutdown'}
_ZTE_GPON_ONU_ADMIN     = '1.3.6.1.4.1.3902.1012.3.28.1.4'   # 1=enable 2=disable
_ZTE_GPON_ONU_OPER      = '1.3.6.1.4.1.3902.1012.3.28.1.5'   # 1=up 2=down
_ZTE_GPON_ONU_RX_POWER  = '1.3.6.1.4.1.3902.1012.3.28.1.12'  # 0.1 dBm units
_ZTE_GPON_ONU_TX_POWER  = '1.3.6.1.4.1.3902.1012.3.28.1.13'
# Unconfigured (discovered but not registered) ONU — C300/C320
_ZTE_GPON_UNCFG_TABLE   = '1.3.6.1.4.1.3902.1012.3.13.3.1'
_ZTE_GPON_UNCFG_SN      = '1.3.6.1.4.1.3902.1012.3.13.3.1.2'   # Hex-STRING SN
_ZTE_GPON_UNCFG_MODEL   = '1.3.6.1.4.1.3902.1012.3.13.3.1.10'  # STRING model name
_ZTE_GPON_UNCFG_VERSION = '1.3.6.1.4.1.3902.1012.3.13.3.1.11'  # STRING firmware version
_ZTE_GPON_UNCFG_TABLE2  = '1.3.6.1.4.1.3902.1012.3.50.20.1'
_ZTE_GPON_UNCFG_SN2     = '1.3.6.1.4.1.3902.1012.3.50.20.1.3'
_ZTE_GPON_UNCFG_PONIDX2 = '1.3.6.1.4.1.3902.1012.3.50.20.1.2'
# C600/C620 (zxAnGponSrvUnConfOnuSn) — table was empty on the test stand, walk is best-effort
_ZTE_C600_UNCFG_SN      = '1.3.6.1.4.1.3902.1082.500.2.2.11.2.1.2'
_ZTE_C600_UNCFG_MODEL   = '1.3.6.1.4.1.3902.1082.500.2.2.11.2.1.8'
_ZTE_C600_UNCFG_VER     = '1.3.6.1.4.1.3902.1082.500.2.2.11.2.1.10'

# ONU operational (phase) state tables: 1.3.6.1.4.1.3902.1012.3.28.2
_ZTE_GPON_ONU_OPER_STATE   = '1.3.6.1.4.1.3902.1012.3.28.2.1.4'  # 3=working,4=DyingGasp,6=OffLine
_ZTE_GPON_ONU_LAST_ONLINE  = '1.3.6.1.4.1.3902.1012.3.28.2.1.5'  # "YYYY-MM-DD HH:MM:SS"

_ZTE_OPER_STATE_MAP = {1: 'los', 2: 'syncMib', 3: 'working', 4: 'dyinggasp',
                       5: 'authfail', 6: 'offline', 7: 'logging'}
# zxAnGponSrvOnuPhaseStatus (C600/C620) — enum is shifted compared to C300
_ZTE_C600_PHASE_MAP = {1: 'logging', 2: 'los', 3: 'syncMib', 4: 'working',
                       5: 'dyinggasp', 6: 'authfail', 7: 'offline'}

_ZTE_ONU_RX_POWER  = '1.3.6.1.4.1.3902.1012.3.50.12.1.1.10'  # onuRxPower
_ZTE_ONU_TX_POWER  = '1.3.6.1.4.1.3902.1012.3.50.12.1.1.14'  # onuTxPower
_ZTE_OLT_RX_POWER  = '1.3.6.1.4.1.3902.1015.1010.11.2.1.2'   # oltRxPower
_ZTE_OLT_TX_POWER  = '1.3.6.1.4.1.3902.1082.30.40.2.4.1.3'   # oltTxPower (both platforms)

_ZERO_DT = '0000-00-00 00:00:00'

_C6 = '1.3.6.1.4.1.3902.1082.500'


def _zte_onu_rx_dbm(raw: int) -> float | None:
    """Convert raw ONU RX/TX power integer to dBm (raw*0.002-30, 65535 → None)."""
    if raw == 65535:
        return None                          # n/a
    if raw > 30000:
        return round((raw - 65536) * 0.002 - 30, 3)
    return round(raw * 0.002 - 30, 3)


def _zte_build_ifindex_port(slot: int, port: int) -> int:
    """c300 port ifIndex, shelf=1: (1<<28)|(slot<<16)|(port<<8)"""
    return _encode_c300(1, slot, port)


def _zte_build_ifindex_full(slot: int, port: int) -> int:
    """c300 OLT-TX index (type=1, rack=1, shelf=1): (1<<28)|(1<<24)|(1<<16)|(slot<<8)|port"""
    return (1 << 28) | (1 << 24) | (1 << 16) | ((slot & 0xFF) << 8) | (port & 0xFF)


# ── Platform profiles: OIDs + converters; shared walkers use these ───────────
# Status/phase for C300:  .1012.3.28.2.1.{4,5,6,7}  (ASCII datetime)
# Status/phase for C600:  .1082.500.10.2.3.8.1.{1 admin,2 oper,4 phase,5 last_on,6 last_off,7 cause}
#                         (SNMP DateAndTime for last_on/last_off)
_ZTE_PROFILES = {
    'c300': {
        'family':         'c300',
        'encode':         _encode_c300,
        'sn_port':        _ZTE_GPON_ONU_SN_PORT,
        'sn_states':      _ZTE_GPON_ONU_SN,
        'admin':          _ZTE_GPON_ONU_ADMIN,
        'oper':           _ZTE_GPON_ONU_OPER,
        'phase':          _ZTE_GPON_ONU_OPER_STATE,
        'phase_map':      _ZTE_OPER_STATE_MAP,
        'phase_default':  6,
        'last_online':    _ZTE_GPON_ONU_LAST_ONLINE,
        'last_offline':   _ZTE_GPON_ONU_LAST_OFFLINE,
        'offline_cause':  _ZTE_GPON_ONU_OFFLINE_CAUSE,
        # states-list power columns (0.1 dBm, per ONU, no extra suffix)
        'states_rx':      _ZTE_GPON_ONU_RX_POWER,
        'states_tx':      _ZTE_GPON_ONU_TX_POWER,
        'states_pow':     lambda v: _zte_power(v),
        'states_trim':    False,
        # optical levels (suffix .{port}.{onu}.1 for ONU, .{port}.{onu} for OLT RX)
        'onu_rx':         _ZTE_ONU_RX_POWER,
        'onu_tx':         _ZTE_ONU_TX_POWER,
        'olt_rx':         _ZTE_OLT_RX_POWER,
        'olt_tx':         _ZTE_OLT_TX_POWER,
        'olt_tx_index':   lambda sh, sl, po: _zte_build_ifindex_full(sl, po),
    },
    'c600': {
        'family':         'c600',
        'encode':         _encode_c600,
        'sn_port':        f'{_C6}.10.2.3.3.1.6',
        'sn_states':      f'{_C6}.10.2.3.3.1.6',
        'admin':          f'{_C6}.10.2.3.8.1.1',
        'oper':           f'{_C6}.10.2.3.8.1.2',
        'phase':          f'{_C6}.10.2.3.8.1.4',
        'phase_map':      _ZTE_C600_PHASE_MAP,
        'phase_default':  7,
        'last_online':    f'{_C6}.10.2.3.8.1.5',
        'last_offline':   f'{_C6}.10.2.3.8.1.6',
        'offline_cause':  f'{_C6}.10.2.3.8.1.7',
        'states_rx':      f'{_C6}.20.2.2.2.1.10',      # suffix .{port}.{onu}.1
        'states_tx':      f'{_C6}.20.2.2.2.1.14',
        'states_pow':     lambda v: _zte_onu_rx_dbm(int(v)),
        'states_trim':    True,
        'onu_rx':         f'{_C6}.20.2.2.2.1.10',
        'onu_tx':         f'{_C6}.20.2.2.2.1.14',
        'olt_rx':         f'{_C6}.1.2.4.2.1.2',
        'olt_tx':         _ZTE_OLT_TX_POWER,
        'olt_tx_index':   lambda sh, sl, po: _encode_c600(sh, sl, po),
    },
}


async def _profile(host: str, community: str, timeout: float = 3.0) -> dict:
    return _ZTE_PROFILES[await _detect_platform(host, community, min(timeout, 5.0))]


def _decode_port(P: dict, n) -> str:
    return _decode_port_ifindex(n, P['family'])


def _zte_sn_decode(raw) -> str:
    """
    Decode ZTE ONU SN from SNMP Hex-STRING.
    Format: 4 ASCII vendor bytes + 4 hex serial bytes
    Example: 47 50 4F 4E A6 D0 CA 0D → GPONA6D0CA0D
    """
    if raw is None:
        return ''
    if isinstance(raw, (bytes, bytearray)):
        if len(raw) >= 8:
            try:
                vendor = raw[:4].decode('ascii', errors='replace')
                serial = raw[4:8].hex().upper()
                return vendor + serial
            except Exception:
                pass
        return raw.hex().upper()
    # String of hex digits (some SNMP libs return "47 50 4F 4E A6 D0 CA 0D")
    s = str(raw).replace(' ', '').replace(':', '')
    if len(s) >= 16:
        try:
            return _zte_sn_decode(bytes.fromhex(s))
        except ValueError:
            pass
    return str(raw)


def _zte_power(raw) -> float | None:
    """Convert ZTE power value (0.1 dBm units, signed) to float dBm."""
    if raw is None:
        return None
    try:
        v = int(raw)
        # ZTE uses signed int, 0xFFFF8FB0 = -28.88 dBm
        if v > 0x7FFFFFFF:
            v -= 0x100000000
        return round(v / 10.0, 2)
    except Exception:
        return None


def _parse_snmp_time(val) -> str:
    """
    ONU last online/offline time → 'YYYY-MM-DD HH:MM:SS' or ''.
    Accepts ASCII 'YYYY-MM-DD HH:MM:SS' (C300) and 8-byte SNMP DateAndTime (C600).
    """
    if val is None:
        return ''
    if isinstance(val, str):
        t = val.strip().strip('"')
        # some SNMP libs give DateAndTime as hex text: '07 ea 0b 10 12 18 34 00'
        if _re.fullmatch(r'(?:[0-9A-Fa-f]{2}[ :]?){7,11}', t) and not t.startswith('20'):
            try:
                val = bytes.fromhex(t.replace(':', '').replace(' ', ''))
            except ValueError:
                pass
    if isinstance(val, (bytes, bytearray)):
        b = bytes(val)
        if len(b) >= 10 and b[4:5] == b'-':                  # ASCII string
            t = b.decode('ascii', errors='replace').strip()
            return '' if t.startswith('0000') else t
        if len(b) < 7 or b[:2] == b'\x00\x00':
            return ''
        year = (b[0] << 8) | b[1]
        if not (1970 <= year <= 2200) or b[2] == 0 or b[3] == 0:
            return ''
        return f'{year:04d}-{b[2]:02d}-{b[3]:02d} {b[4]:02d}:{b[5]:02d}:{b[6]:02d}'
    t = str(val).strip().strip('"')
    return '' if (not t or t.startswith('0000')) else t


def _cause_name(val) -> str:
    try:
        cid = int(val)
    except (TypeError, ValueError):
        cid = 1
    return _OFFLINE_CAUSE_MAP.get(cid, f'#{cid}')


async def _walk_port_sn(host: str, community: str, olt_port: str,
                         timeout: float) -> tuple:
    """Walk SN column for one PON port. Returns (profile, {onu_id: raw_sn})."""
    P = await _profile(host, community, timeout)
    port_ifindex = zte_onu_iface_to_oid(olt_port, P['family'])
    base   = f"{P['sn_port']}.{port_ifindex}"
    prefix = base + '.'
    found  = {}
    async with _session(host, community, timeout) as s:
        async for oid, val in s.getbulk(base):
            if not oid.startswith(prefix):
                break
            try:
                found[int(oid[len(prefix):].split('.')[0])] = val
            except ValueError:
                continue
    return P, found


async def get_free_lead_snmp(host: str, community: str,
                              olt_port: str, timeout: float = 5.0) -> int | None:
    """First free ONU lead (1-128) on a PON port via SNMP, None if all occupied."""
    try:
        _, found = await _walk_port_sn(host, community, olt_port, timeout)
        for lead in range(1, 129):
            if lead not in found:
                return lead
        return None
    except Exception as e:
        log.warning(f'get_free_lead_snmp {host} {olt_port}: {e}')
        return None


def get_free_lead_snmp_sync(host: str, community: str,
                             olt_port: str, timeout: float = 5.0) -> int | None:
    """Sync wrapper for get_free_lead_snmp."""
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(get_free_lead_snmp(host, community, olt_port, timeout))
    finally:
        loop.close()


def get_occupied_leads_snmp_sync(host: str, community: str,
                                  olt_port: str, timeout: float = 5.0) -> set:
    """Set of occupied ONU lead IDs on a PON port via SNMP."""
    loop = asyncio.new_event_loop()
    try:
        _, found = loop.run_until_complete(_walk_port_sn(host, community, olt_port, timeout))
        return set(found)
    except Exception as e:
        log.warning(f'get_occupied_leads_snmp_sync {host} {olt_port}: {e}')
        return set()
    finally:
        loop.close()


async def get_onu_states_snmp(host: str, community: str,
                               timeout: float = 15.0) -> list[dict]:
    """
    Walk ONU table (SN, admin, oper, rx/tx).
    Returns list of {onu_idx ('gpon-onu_1/2/3:5'), suffix, oper, admin, sn, rx_dbm, tx_dbm}
    """
    try:
        P = await _profile(host, community, timeout)

        async def _walk(base: str, trim: bool = False) -> dict:
            out = {}
            pref = base + '.'
            async for oid, val in s.getbulk(base):
                if not oid.startswith(pref):
                    break
                suf = oid[len(pref):]
                if trim:
                    suf = suf.rpartition('.')[0]       # drop trailing '.1'
                out[suf] = val
            return out

        async with _session(host, community, timeout) as s:
            sns    = await _walk(P['sn_states'])
            opers  = await _walk(P['oper'])
            admins = await _walk(P['admin'])
            rxpows = await _walk(P['states_rx'], P['states_trim'])
            txpows = await _walk(P['states_tx'], P['states_trim'])

        result = []
        for suffix, sn_raw in sns.items():
            parts = suffix.split('.')
            if len(parts) < 2:
                continue
            try:
                iface = f'gpon-onu_{_decode_port(P, parts[-2])}:{parts[-1]}'
            except ValueError:
                continue
            oper_v, admin_v = opers.get(suffix), admins.get(suffix)
            result.append({
                'onu_idx': iface,
                'suffix':  suffix,
                'sn':      _zte_sn_decode(sn_raw),
                'oper':    'up' if int(oper_v or 2) == 1 else 'down',
                'admin':   'enable' if int(admin_v or 1) == 1 else 'disable',
                'rx_dbm':  P['states_pow'](rxpows.get(suffix)) if rxpows.get(suffix) is not None else None,
                'tx_dbm':  P['states_pow'](txpows.get(suffix)) if txpows.get(suffix) is not None else None,
            })
        return result
    except Exception as e:
        log.warning(f'get_onu_states_snmp {host}: {e}')
        return []


async def get_uncfg_onus_snmp(host: str, community: str,
                               timeout: float = 15.0) -> list[dict]:
    """
    Unconfigured (discovered, not registered) ONU.
    C300/C320: .1012.3.13.3.1.{2,10,11} with fallback .1012.3.50.20.1.
    C600/C620: .1082.500.2.2.11.2.1.2 (best-effort); empty → [] so callers use telnet
               ('sh pon onu uncfg').
    """
    P = await _profile(host, community, timeout)

    async def _walk_c600():
        rows = []
        async with _session(host, community, timeout) as s:
            async for oid, val in s.getbulk(_ZTE_C600_UNCFG_SN):
                if not oid.startswith(_ZTE_C600_UNCFG_SN + '.'):
                    break
                sn = _zte_sn_decode(val)
                if not sn:
                    continue
                pon_port = ''
                for part in oid[len(_ZTE_C600_UNCFG_SN) + 1:].split('.'):
                    try:
                        n = int(part)
                    except ValueError:
                        continue
                    if (n >> 24) == 0x11:          # C600 port ifIndex
                        pon_port = _decode_port_ifindex(n, 'c600')
                        break
                rows.append({'sn': sn, 'pon_port': pon_port, 'model': '',
                             'version': '', 'source': 'c600_uncfg',
                             '_k': oid[len(_ZTE_C600_UNCFG_SN):]})
        if rows:
            async def _col(base):
                out = {}
                try:
                    async with _session(host, community, timeout) as s2:
                        async for oid, val in s2.getbulk(base):
                            if not oid.startswith(base + '.'):
                                break
                            if isinstance(val, (bytes, bytearray)):
                                val = bytes(val).split(b'\x00')[0].decode('ascii', 'ignore')
                            out[oid[len(base):]] = str(val).strip()
                except Exception:
                    pass
                return out
            models = await _col(_ZTE_C600_UNCFG_MODEL)
            vers = await _col(_ZTE_C600_UNCFG_VER)
            for r in rows:
                k = r.pop('_k')
                r['model'] = models.get(k, '')
                r['version'] = vers.get(k, '')
        return rows

    async def _walk_primary():
        rows = []
        async with _session(host, community, timeout) as s:
            sn_map = {oid: val async for oid, val in s.getbulk(_ZTE_GPON_UNCFG_SN)
                      if oid.startswith(_ZTE_GPON_UNCFG_SN + '.')}
        async with _session(host, community, timeout) as s:
            model_map = {oid: val async for oid, val in s.getbulk(_ZTE_GPON_UNCFG_MODEL)
                         if oid.startswith(_ZTE_GPON_UNCFG_MODEL + '.')}
        async with _session(host, community, timeout) as s:
            version_map = {oid: val async for oid, val in s.getbulk(_ZTE_GPON_UNCFG_VERSION)
                           if oid.startswith(_ZTE_GPON_UNCFG_VERSION + '.')}

        for oid, val in sn_map.items():
            suffix = oid[len(_ZTE_GPON_UNCFG_SN) + 1:]
            parts  = suffix.split('.')
            try:
                pon_port = zte_oid_to_pon_port(int(parts[0]))
            except (ValueError, IndexError):
                pon_port = suffix
            model   = model_map.get(f'{_ZTE_GPON_UNCFG_MODEL}.{suffix}', '')
            version = version_map.get(f'{_ZTE_GPON_UNCFG_VERSION}.{suffix}', '')
            if isinstance(model,   bytes): model   = model.decode('utf-8', errors='replace')
            if isinstance(version, bytes): version = version.decode('utf-8', errors='replace')
            if isinstance(model,   str): model   = model.strip('"')
            if isinstance(version, str): version = version.strip('"')
            if isinstance(version, str) and version.upper().startswith('V'):
                version = version[1:]
            rows.append({'sn': _zte_sn_decode(val), 'pon_port': pon_port,
                         'model': model, 'version': version, 'source': 'oid_13'})
        return rows

    async def _walk_fallback(s):
        """Older firmware: OID ...50.20.1.3, with separate pon_ifindex column."""
        sns     = {oid: val async for oid, val in s.getbulk(_ZTE_GPON_UNCFG_SN2)}
        ponidxs = {oid: val async for oid, val in s.getbulk(_ZTE_GPON_UNCFG_PONIDX2)}
        rows = []
        for oid, sn_raw in sns.items():
            if not oid.startswith(_ZTE_GPON_UNCFG_SN2 + '.'):
                continue
            suffix   = oid[len(_ZTE_GPON_UNCFG_SN2) + 1:]
            ponidx   = ponidxs.get(f'{_ZTE_GPON_UNCFG_PONIDX2}.{suffix}')
            pon_port = zte_oid_to_pon_port(int(ponidx)) if ponidx else ''
            rows.append({'sn': _zte_sn_decode(sn_raw), 'pon_port': pon_port, 'source': 'oid_50'})
        return rows

#    try:
    if P['family'] == 'c600':
        return await _walk_c600()
    rows = await _walk_primary()
    if not rows:
        log.debug(f'uncfg primary OID empty for {host}, trying fallback')
        async with _session(host, community, timeout) as s2:
            rows = await _walk_fallback(s2)
    return rows
    #except Exception as e:
    #    log.warning(f'get_uncfg_onus_snmp {host}: {e}')
    #    return []


async def get_rogue_onus_snmp(host: str, community: str,
                               timeout: float = 15.0) -> list[dict]:
    """Alias for get_uncfg_onus_snmp (kept for API compatibility)."""
    return await get_uncfg_onus_snmp(host, community, timeout)


async def get_olt_uptime_snmp(host: str, community: str,
                               timeout: float = 5.0) -> dict:
    """sysUpTime via SNMP — fast single GET, no telnet session needed."""
    try:
        async with _session(host, community, timeout) as s:
            ticks = await s.get(OID_SYS_UPTIME)
        sec = int(ticks) // 100
        d, h, m, s_ = sec // 86400, (sec % 86400) // 3600, (sec % 3600) // 60, sec % 60
        uptime_str = f'{d}d {h}h {m}m {s_}s' if d else f'{h}h {m}m {s_}s'
        return {'uptime_ticks': int(ticks), 'uptime_str': uptime_str, 'uptime_sec': sec}
    except Exception as e:
        log.warning(f'get_olt_uptime_snmp {host}: {e}')
        return {'error': str(e)}


# ── Sync wrappers ─────────────────────────────────────────────────────────────

def snmp_rogue_onus_sync(host: str, community: str, timeout: float = 15.0) -> list[dict]:
    return asyncio.run(get_rogue_onus_snmp(host, community, timeout))


def snmp_onu_states_sync(host: str, community: str, timeout: float = 15.0) -> list[dict]:
    return asyncio.run(get_onu_states_snmp(host, community, timeout))


def get_onu_states_snmp_sync(host: str, community: str, timeout: float = 15.0) -> list[dict]:
    """Alias used by routes/copy_onu.py (onu_idx = 'gpon-onu_X/X/X:N')."""
    return asyncio.run(get_onu_states_snmp(host, community, timeout))


async def get_onu_oper_states_snmp(host: str, community: str,
                                    timeout: float = 15.0) -> list[dict]:
    """
    Walk ONU phase-state table. Returns list of {onu_iface, status, last_online, last_offline}
    status: 'working' | 'offline' | 'dyinggasp' | 'los' | ...
    """
    try:
        P = await _profile(host, community, timeout)

        async def _walk(base):
            out, pref = {}, base + '.'
            async for oid, val in s.getbulk(base):
                if not oid.startswith(pref):
                    break
                out[oid[len(pref):]] = val
            return out

        async with _session(host, community, timeout) as s:
            opers    = await _walk(P['phase'])
            onlines  = await _walk(P['last_online'])
            offlines = await _walk(P['last_offline'])

        result = []
        for suffix, oper_val in opers.items():
            parts = suffix.split('.')
            if len(parts) < 2:
                continue
            iface = f'gpon-onu_{_decode_port(P, parts[-2])}:{parts[-1]}'
            oper_int = int(oper_val or P['phase_default'])
            result.append({
                'onu_iface':    iface,
                'status':       P['phase_map'].get(oper_int, 'unknown'),
                'last_online':  _parse_snmp_time(onlines.get(suffix)),
                'last_offline': _parse_snmp_time(offlines.get(suffix)),
            })
        return result
    except Exception as e:
        log.warning(f'get_onu_oper_states_snmp {host}: {e!r}')
        return []


def snmp_onu_oper_states_sync(host: str, community: str,
                               timeout: float = 15.0) -> list[dict]:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(get_onu_oper_states_snmp(host, community, timeout))
    finally:
        loop.close()


def snmp_onu_states_get(host: str, community: str,
                        ifaces: list, timeout: float = 10.0, *, phase_only: bool = False) -> list[dict]:
    """
    SNMP GET for specific ONU phase states (faster than walk).
    ifaces: list of 'gpon-onu_1/1/13:98' (any C320/C620 style).
    Returns: [{onu_iface, status, last_online, last_offline}]
    For periodic phase-only checks, bound the whole poll and skip per-OID retries.
    """
    async def _get():
        P = await _profile(host, community, timeout)
        oid_map, all_oids = {}, []
        for iface in ifaces:
            try:
                shelf, slot, port, onu_id = _parse_port(iface)
                if onu_id is None:
                    continue
                suffix = f"{P['encode'](shelf, slot, port)}.{onu_id}"
                o = (f"{P['phase']}.{suffix}", f"{P['last_online']}.{suffix}",
                     f"{P['last_offline']}.{suffix}")
                oid_map[o[0]] = (iface, o[1], o[2])
                all_oids.extend(o[:1] if phase_only else o)
            except Exception:
                continue
        if not all_oids:
            return []
        vals = {}
        try:
            async with _session(host, community, timeout) as s:
                # GET multiple OIDs per packet to avoid one network round-trip
                # per value. Keep packets bounded for older OLT firmware.
                batch_size = 24
                for offset in range(0, len(all_oids), batch_size):
                    batch = all_oids[offset:offset + batch_size]
                    try:
                        vals.update(await s.get_many(batch))
                    except Exception as batch_error:
                        if phase_only:
                            raise
                        # Preserve the old per-OID fallback for agents that
                        # reject multi-varbind GET requests.
                        log.debug('SNMP GET-many failed for %s (%d OIDs): %r',
                                  host, len(batch), batch_error)
                        for oid in batch:
                            try:
                                vals[oid] = await s.get(oid)
                            except Exception:
                                vals[oid] = None
        except Exception as e:
            log.warning(f'snmp_onu_states_get {host}: {e!r}')
            return []
        result = []
        for oid_oper, (iface, oid_on, oid_off) in oid_map.items():
            raw = vals.get(oid_oper)
            oper_int = int(raw) if raw is not None else P['phase_default']
            result.append({'onu_iface':    iface,
                           'status':       P['phase_map'].get(oper_int, 'unknown'),
                           'last_online':  _parse_snmp_time(vals.get(oid_on)),
                           'last_offline': _parse_snmp_time(vals.get(oid_off))})
        return result

    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(asyncio.wait_for(_get(), timeout) if phase_only else _get())
    finally:
        loop.close()


def snmp_uncfg_onus_sync(host: str, community: str, timeout: float = 15.0) -> list[dict]:
    return asyncio.run(get_uncfg_onus_snmp(host, community, timeout))


def snmp_uptime_sync(host: str, community: str, timeout: float = 5.0) -> dict:
    return asyncio.run(get_olt_uptime_snmp(host, community, timeout))


# ── Port / ONU optical levels ─────────────────────────────────────────────────
# ONU RX/TX: {onu_rx|onu_tx}.{port_ifIndex}.{onu_id}.1  → _zte_onu_rx_dbm(raw)
# OLT RX:    {olt_rx}.{port_ifIndex}.{onu_id}           → raw/1000, -80000 = n/a
# OLT TX:    1082.30.40.2.4.1.3.{olt_tx_index}          → raw/1000

async def get_port_signals_snmp(host: str, community: str,
                                 olt_port: str, timeout: float = 20.0) -> list[dict]:
    """
    ONU RX/TX, OLT RX/TX for all ONUs on a PON port.
    olt_port: 'gpon-olt_1/1/2' / 'gpon_olt-1/1/2' / '1/1/2'
    Returns list of {onu, onu_iface, onu_rx, onu_tx, olt_rx, olt_tx, atten_up, atten_dn}
    """
    shelf, slot, port, _ = _parse_port(olt_port)
    onu_rx_map: dict = {}
    onu_tx_map: dict = {}
    olt_rx_map: dict = {}
    olt_tx_val: float | None = None

    try:
        P = await _profile(host, community, timeout)
        if_port = P['encode'](shelf, slot, port)
        if_tx   = P['olt_tx_index'](shelf, slot, port)

        async def _walk_onu(base, target, conv):
            b = f'{base}.{if_port}'
            async for oid, val in sess.getbulk(b):
                if not oid.startswith(b + '.'):
                    break
                suffix = oid[len(b) + 1:].split('.')
                try:
                    target[int(suffix[0])] = conv(int(val))
                except (ValueError, TypeError):
                    continue

        def _olt_rx(raw):
            return None if raw == -80000 else round(raw / 1000, 3)

        async with _session(host, community, timeout) as sess:
            await _walk_onu(P['onu_rx'], onu_rx_map, _zte_onu_rx_dbm)
            await _walk_onu(P['onu_tx'], onu_tx_map, _zte_onu_rx_dbm)
            await _walk_onu(P['olt_rx'], olt_rx_map, _olt_rx)
            try:
                raw_tx = await sess.get(f"{P['olt_tx']}.{if_tx}")
                if raw_tx is not None:
                    olt_tx_val = round(int(raw_tx) / 1000, 3)
            except Exception as e:
                log.debug(f'OLT TX get failed: {e}')
    except Exception as e:
        log.debug(f'get_port_signals_snmp {host} {olt_port}: {e}')
        return []

    all_ids = sorted(set(list(onu_rx_map) + list(onu_tx_map) + list(olt_rx_map)))
    port_prefix = f'{shelf}/{slot}/{port}'
    results = []
    for onu_id in all_ids:
        onu_rx = onu_rx_map.get(onu_id)
        onu_tx = onu_tx_map.get(onu_id)
        olt_rx = olt_rx_map.get(onu_id)
        atten_up = round(onu_tx - olt_rx, 2) if (onu_tx is not None and olt_rx is not None) else None
        atten_dn = round(olt_tx_val - onu_rx, 2) if (olt_tx_val is not None and onu_rx is not None) else None
        results.append({
            'onu':      str(onu_id),
            'onu_iface': f'gpon-onu_{port_prefix}:{onu_id}',
            'onu_rx':   str(onu_rx)    if onu_rx   is not None else 'n/a',
            'onu_tx':   str(onu_tx)    if onu_tx   is not None else 'n/a',
            'olt_rx':   str(olt_rx)    if olt_rx   is not None else 'n/a',
            'olt_tx':   str(olt_tx_val) if olt_tx_val is not None else 'n/a',
            'atten_up': str(atten_up)  if atten_up is not None else 'n/a',
            'atten_dn': str(atten_dn)  if atten_dn is not None else 'n/a',
        })
    return results


def snmp_port_signals_sync(host: str, community: str, olt_port: str,
                            timeout: float = 20.0) -> list[dict]:
    return asyncio.run(get_port_signals_snmp(host, community, olt_port, timeout))


async def get_onu_signals_snmp(host: str, community: str,
                                onu_iface: str, timeout: float = 10.0) -> dict:
    """Signal levels for one ONU: {onu_rx, onu_tx, olt_rx, olt_tx} in dBm."""
    try:
        shelf, slot, port, ont_id = _parse_port(onu_iface)
    except ValueError:
        return {}
    if ont_id is None:
        return {}

    result = {}
    try:
        P = await _profile(host, community, timeout)
        if_port = P['encode'](shelf, slot, port)
        if_tx   = P['olt_tx_index'](shelf, slot, port)
        async with _session(host, community, timeout) as sess:
            for key, oid in (('onu_rx', f"{P['onu_rx']}.{if_port}.{ont_id}.1"),
                             ('onu_tx', f"{P['onu_tx']}.{if_port}.{ont_id}.1")):
                try:
                    raw = await sess.get(oid)
                    if raw is not None:
                        val = _zte_onu_rx_dbm(int(raw))
                        if val is not None:
                            result[key] = val
                except Exception as e:
                    log.debug(f'{key} get {onu_iface}: {e}')
            try:
                raw = await sess.get(f"{P['olt_rx']}.{if_port}.{ont_id}")
                if raw is not None and int(raw) != -80000:
                    result['olt_rx'] = round(int(raw) / 1000, 3)
            except Exception as e:
                log.debug(f'olt_rx get {onu_iface}: {e}')
            try:
                raw = await sess.get(f"{P['olt_tx']}.{if_tx}")
                if raw is not None:
                    result['olt_tx'] = round(int(raw) / 1000, 3)
            except Exception as e:
                log.debug(f'olt_tx get {onu_iface}: {e}')
    except Exception as e:
        log.debug(f'get_onu_signals_snmp {host} {onu_iface}: {e}')
        return {}
    return result


def snmp_onu_signals_sync(host: str, community: str, onu_iface: str,
                           timeout: float = 10.0) -> dict:
    return asyncio.run(get_onu_signals_snmp(host, community, onu_iface, timeout))


# ── ONU MAC table (identical OIDs on C300 and C620) ───────────────────────────

async def get_onu_macs_snmp(host: str, community: str,
                             onu_iface: str, timeout: float = 15.0) -> list[dict]:
    """
    MAC addresses of one ONU.
    OID: 1.3.6.1.4.1.3902.1082.40.10.2.1.2.1.50.1.<port_ifIndex>.<ont_ifIndex>.<vlan>.<mac6>
      port_ifIndex = (0x11<<24)|(shelf<<16)|(slot<<8)|port   (real shelf from the name)
      ont_ifIndex  = (2<<27)|((ont_id&0x7FF)<<16)|(1<<8)
    Returns list of {mac (aaaa.aaaa.aaaa), mac_std (aa:bb:..), vlan}.
    """
    shelf, slot, port, ont_id = _parse_port(onu_iface)
    if ont_id is None:
        ont_id = 1
    port_idx = _encode_c600(shelf, slot, port)
    ont_idx  = zte_ont_ifIndex(shelf, slot, port, ont_id)

    base = f'{_ZTE_ONU_MAC_TABLE}.{port_idx}.{ont_idx}'
    results = []
    try:
        async with _session(host, community, timeout) as s_:
            async for oid, val in s_.getbulk(base):
                if not oid.startswith(base + '.'):
                    break
                parts_s = oid[len(base) + 1:].split('.')
                if len(parts_s) < 7:
                    continue
                try:
                    vlan = int(parts_s[0])
                    mac_octs = [int(x) for x in parts_s[1:7]]
                    mac_hex = ''.join(f'{o:02x}' for o in mac_octs)
                    results.append({
                        'mac':     '.'.join(mac_hex[i:i+4] for i in range(0, 12, 4)),
                        'mac_std': ':'.join(f'{o:02x}' for o in mac_octs),
                        'vlan':    vlan,
                    })
                except (ValueError, IndexError):
                    continue
    except Exception as e:
        log.debug(f'get_onu_macs_snmp {host} {onu_iface}: {e}')
    return results


def snmp_onu_macs_sync(host: str, community: str, onu_iface: str,
                        timeout: float = 15.0) -> list[dict]:
    return asyncio.run(get_onu_macs_snmp(host, community, onu_iface, timeout))


async def find_onu_by_mac_snmp(host: str, community: str, mac_hex: str,
                                timeout: float = 60.0) -> list[dict]:
    """
    Find ONU(s) that learned a MAC (12 hex chars, no separators) — full walk of the
    ONU MAC table: <base>.<port_ifIndex>.<ont_ifIndex>.<vlan>.<mac6>.
    Returns [{onu_iface: 'gpon-onu_1/2/3:5', vlan}].
    """
    want = [int(mac_hex[i:i+2], 16) for i in range(0, 12, 2)]
    found, seen = [], set()
    try:
        async with _session(host, community, timeout) as s_:
            async for oid, val in s_.getbulk(_ZTE_ONU_MAC_TABLE):
                if not oid.startswith(_ZTE_ONU_MAC_TABLE + '.'):
                    break
                parts = oid[len(_ZTE_ONU_MAC_TABLE) + 1:].split('.')
                if len(parts) < 9:
                    continue
                try:
                    nums = [int(x) for x in parts[:9]]
                except ValueError:
                    continue
                if nums[-6:] != want:
                    continue
                port_idx, ont_idx, vlan = nums[0], nums[1], nums[2]
                onu = f"gpon-onu_{_decode_port_ifindex(port_idx, 'c600')}:{(ont_idx >> 16) & 0x7FF}"
                if (onu, vlan) not in seen:
                    seen.add((onu, vlan))
                    found.append({'onu_iface': onu, 'vlan': vlan})
    except Exception as e:
        log.warning(f'find_onu_by_mac_snmp {host}: {e}')
    return found


def find_onu_by_mac_sync(host: str, community: str, mac_hex: str,
                          timeout: float = 60.0) -> list[dict]:
    return asyncio.run(find_onu_by_mac_snmp(host, community, mac_hex, timeout))


async def get_port_onus_snmp(host: str, community: str,
                              olt_port: str, timeout: float = 8.0) -> list[dict]:
    """All registered ONU serial numbers on a PON port: [{lead, sn}] sorted by lead."""
    try:
        _, found = await _walk_port_sn(host, community, olt_port, timeout)
        results = [{'lead': lead, 'sn': _zte_sn_decode(v)} for lead, v in found.items()
                   if _zte_sn_decode(v)]
        results.sort(key=lambda x: x['lead'])
        return results
    except Exception as e:
        log.warning('get_port_onus_snmp %s %s: %s', host, olt_port, str(e) or type(e).__name__)
        return []


def get_port_onus_snmp_sync(host: str, community: str,
                             olt_port: str, timeout: float = 8.0) -> list[dict]:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(get_port_onus_snmp(host, community, olt_port, timeout))
    except Exception as e:
        log.warning(f'get_port_onus_snmp_sync {host} {olt_port}: {e}')
        return []
    finally:
        loop.close()


async def get_all_onus_snmp(host: str, community: str,
                             timeout: float = 15.0) -> dict:
    """Whole SN table in one walk → {(slot, port, lead): sn}."""
    results = {}
    try:
        P = await _profile(host, community, timeout)
        pref = P['sn_port'] + '.'
        async with _session(host, community, timeout) as s:
            async for oid, val in s.getbulk(P['sn_port']):
                if not oid.startswith(pref):
                    break
                parts = oid[len(pref):].split('.')
                if len(parts) != 2:
                    continue
                _, slot, port = (_decode_c600 if P['family'] == 'c600' else _decode_c300)(int(parts[0]))
                sn = _zte_sn_decode(val)
                if sn:
                    results[(slot, port, int(parts[1]))] = sn
    except Exception as e:
        log.warning(f'get_all_onus_snmp {host}: {e}')
    return results


def get_all_onus_snmp_sync(host: str, community: str,
                            timeout: float = 15.0) -> dict:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(get_all_onus_snmp(host, community, timeout))
    except Exception as e:
        log.warning(f'get_all_onus_snmp_sync {host}: {e}')
        return {}
    finally:
        loop.close()


async def get_port_offline_info_snmp(host: str, community: str,
                                      olt_port: str, timeout: float = 10.0) -> dict:
    """Last offline time + cause per ONU on a port: {lead: {'time': ..., 'cause': ...}}."""
    results = {}
    try:
        P = await _profile(host, community, timeout)
        port_ifindex = zte_onu_iface_to_oid(olt_port, P['family'])
        async with _session(host, community, timeout) as s:
            base_t = f"{P['last_offline']}.{port_ifindex}"
            async for oid, val in s.getbulk(base_t):
                if not oid.startswith(base_t + '.'):
                    break
                lead = int(oid[len(base_t) + 1:].split('.')[0])
                results[lead] = {'time': _parse_snmp_time(val), 'cause': ''}
        base_c = f"{P['offline_cause']}.{port_ifindex}"
        for attempt in range(2):
            try:
                async with _session(host, community, max(timeout, 4.0)) as s:
                    async for oid, val in s.getbulk(base_c):
                        if not oid.startswith(base_c + '.'):
                            break
                        lead = int(oid[len(base_c) + 1:].split('.')[0])
                        results.setdefault(lead, {'time': '', 'cause': ''})['cause'] = _cause_name(val)
                break
            except Exception as exc:
                log.warning(f'get_port_offline_info_snmp cause {host} {olt_port} (try {attempt + 1}): {exc}')
    except Exception as e:
        log.warning(f'get_port_offline_info_snmp {host} {olt_port}: {e}')
    return results


def get_port_offline_info_snmp_sync(host: str, community: str,
                                     olt_port: str, timeout: float = 10.0) -> dict:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(
            get_port_offline_info_snmp(host, community, olt_port, timeout))
    except Exception as e:
        log.warning(f'get_port_offline_info_snmp_sync {host} {olt_port}: {e}')
        return {}
    finally:
        loop.close()


# Keep old name as alias
async def get_port_offline_times_snmp(host, community, olt_port, timeout=8.0):
    r = await get_port_offline_info_snmp(host, community, olt_port, timeout)
    return {lead: v['time'] for lead, v in r.items()}


def get_port_offline_times_snmp_sync(host, community, olt_port, timeout=8.0):
    r = get_port_offline_info_snmp_sync(host, community, olt_port, timeout)
    return {lead: v['time'] for lead, v in r.items()}


async def get_olt_offline_info_snmp(host: str, community: str, timeout: float = 10.0) -> dict:
    """Last offline time+cause for ALL ONU of an OLT: {(port_ifindex_str, lead): {...}}."""
    results: dict = {}
    try:
        P = await _profile(host, community, timeout)
        for base, field in ((P['last_offline'], 'time'), (P['offline_cause'], 'cause')):
            pref = base + '.'
            attempts = 2 if field == 'cause' else 1
            for attempt in range(attempts):
                try:
                    async with _session(host, community, max(timeout, 5.0)) as s:
                        async for oid, val in s.getbulk(base):
                            if not oid.startswith(pref):
                                break
                            port_oid, _, lead = oid[len(pref):].rpartition('.')
                            v = _parse_snmp_time(val) if field == 'time' else _cause_name(val)
                            results.setdefault((port_oid, lead), {'time': '', 'cause': ''})[field] = v
                    break
                except Exception as exc:
                    if field == 'cause':
                        log.warning(f'get_olt_offline_info_snmp cause {host} (try {attempt + 1}): {exc}')
                    else:
                        raise
    except Exception as e:
        log.warning(f'get_olt_offline_info_snmp {host}: {e}')
    return results


def get_olt_offline_info_snmp_sync(host: str, community: str, timeout: float = 10.0) -> dict:
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(get_olt_offline_info_snmp(host, community, timeout))
    except Exception as e:
        log.warning(f'get_olt_offline_info_snmp_sync {host}: {e}')
        return {}
    finally:
        loop.close()


# ══ Port / OLT state tables and OLT TX power (SNMP-first readers) ═════════════

# phase name from the SNMP maps → spelling used by 'show gpon onu state'
_PHASE_CLI = {'working': 'working', 'los': 'LOS', 'dyinggasp': 'DyingGasp', 'offline': 'OffLine',
              'syncMib': 'SyncMib', 'logging': 'Logging', 'authfail': 'AuthFailed'}


def _phase_cli(status: str) -> str:
    return _PHASE_CLI.get(status, status or 'unknown')


async def _walk_prefix(s, base: str) -> dict:
    """{suffix after base: value} for one table (stops when the subtree ends)."""
    out, pref = {}, base + '.'
    async for oid, val in s.getbulk(base):
        if not oid.startswith(pref):
            break
        out[oid[len(pref):]] = val
    return out


async def get_port_states_snmp(host: str, community: str, olt_port: str,
                               timeout: float = 10.0) -> list[dict]:
    """
    ONU states of ONE PON port (replacement for 'sh gpon onu state <port>').
    Returns [{idx '1/2/3:5', lead, admin 'enable'|'disable', omcc '', phase 'working'|'LOS'|..,
              channel '', sn}] sorted by lead. Raises on SNMP errors (caller falls back to Telnet).
    """
    shelf, slot, port, _ = _parse_port(olt_port)
    P = await _profile(host, community, timeout)
    pidx = P['encode'](shelf, slot, port)

    async def _tbl(base):
        async with _session(host, community, timeout) as s:
            return await _walk_prefix(s, f'{base}.{pidx}')

    phases, admins, onus = await asyncio.gather(
        _tbl(P['phase']), _tbl(P['admin']), get_port_onus_snmp(host, community, olt_port, timeout))
    sn_map = {o['lead']: o['sn'] for o in onus}
    leads = {int(k.split('.')[0]) for k in phases} | set(sn_map)
    res = []
    for lead in sorted(leads):
        ph = phases.get(str(lead))
        ad = admins.get(str(lead))
        res.append({
            'idx':     f'{shelf}/{slot}/{port}:{lead}',
            'lead':    lead,
            'admin':   'disable' if (ad is not None and int(ad) != 1) else 'enable',
            'omcc':    '',
            'phase_known': ph is not None and int(ph) in P['phase_map'],
            'phase':   _phase_cli(P['phase_map'].get(int(ph if ph is not None else P['phase_default']), 'unknown')),
            'channel': '',
            'sn':      sn_map.get(lead, ''),
        })
    return res


def get_port_states_snmp_sync(host: str, community: str, olt_port: str,
                              timeout: float = 10.0) -> list[dict]:
    return asyncio.run(get_port_states_snmp(host, community, olt_port, timeout))


async def get_olt_states_snmp(host: str, community: str, timeout: float = 20.0) -> list[dict]:
    """
    ONU states of the WHOLE OLT (replacement for 'sh gpon onu state').
    Uses the phase table (get_onu_oper_states_snmp), the admin table and the SN table
    (get_all_onus_snmp) concurrently. Raises on SNMP errors / empty phase table is returned as [].
    Returns [{idx, admin, omcc '', phase, channel '', sn}] sorted by port, lead.
    """
    P = await _profile(host, community, timeout)

    async def _admins():
        out = {}
        async with _session(host, community, timeout) as s:
            for suf, val in (await _walk_prefix(s, P['admin'])).items():
                parts = suf.split('.')
                if len(parts) >= 2:
                    out[f'{_decode_port(P, parts[-2])}:{parts[-1]}'] = int(val)
        return out

    phases, admins, sns = await asyncio.gather(
        get_onu_oper_states_snmp(host, community, timeout),
        _admins(),
        get_all_onus_snmp(host, community, timeout))
    res = []
    for r in phases:
        idx = r['onu_iface'].replace('gpon-onu_', '')
        m = re.match(r'^(\d+)/(\d+)/(\d+):(\d+)$', idx)
        if not m:
            continue
        sh, sl, po, ld = map(int, m.groups())
        res.append({
            'idx':     idx,
            'admin':   'disable' if admins.get(idx, 1) != 1 else 'enable',
            'omcc':    '',
            'phase':   _phase_cli(r['status']),
            'channel': '',
            'sn':      sns.get((sl, po, ld), ''),
            '_k':      (sh, sl, po, ld),
        })
    res.sort(key=lambda x: x['_k'])
    for r in res:
        r.pop('_k')
    return res


def get_olt_states_snmp_sync(host: str, community: str, timeout: float = 20.0) -> list[dict]:
    return asyncio.run(get_olt_states_snmp(host, community, timeout))


async def get_olt_tx_signals_snmp(host: str, community: str, timeout: float = 10.0) -> list[dict]:
    """
    OLT TX power of every GPON port: [{iface 'gpon-olt_1/1/1', power '3.512' | 'N/A'}],
    sorted by shelf/slot/port. Table 1082.30.40.2.4.1.3, raw value / 1000 = dBm.
    """
    P = await _profile(host, community, timeout)
    fam = P['family']
    async with _session(host, community, timeout) as s:
        rows = await _walk_prefix(s, _ZTE_OLT_TX_POWER)
    res = []
    for suf, raw in rows.items():
        try:
            n = int(suf.split('.')[0])
            if fam == 'c600':
                if (n >> 24) != 0x11:
                    continue                      # not a PON port index
            elif (n >> 28) != 1:
                continue
            sh, sl, po = (n >> 16) & 0xFF, (n >> 8) & 0xFF, n & 0xFF
            v = int(raw)
        except (ValueError, TypeError):
            continue
        ok_val = abs(v) < 1_000_000 and v != -80000
        res.append(((sh, sl, po), {'iface': f'gpon-olt_{sh}/{sl}/{po}',
                                    'power': str(round(v / 1000, 3)) if ok_val else 'N/A'}))
    res.sort(key=lambda x: x[0])
    return [r for _, r in res]


def get_olt_tx_signals_snmp_sync(host: str, community: str, timeout: float = 10.0) -> list[dict]:
    return asyncio.run(get_olt_tx_signals_snmp(host, community, timeout))


def deleted_sn_note(cfg: dict, olt_port: str, nums: list | None) -> str:
    """' sns=1:SN,2:SN' для аудита удаления; читать ДО удаления. nums=None: весь порт."""
    from olt_service.ownership import assert_flask_direct_olt_access_allowed
    assert_flask_direct_olt_access_allowed()
    try:
        if not cfg.get('community') or not str(cfg.get('vendor', '')).startswith('zte'):
            return ''
        want = None if nums is None else {int(n) for n in nums}
        found = get_port_onus_snmp_sync(cfg['host'], cfg['community'], olt_port)
        pairs = [f"{o['lead']}:{o['sn'].upper()}" for o in found if want is None or o['lead'] in want]
        return ' sns=' + ','.join(pairs) if pairs else ''
    except Exception as e:
        log.warning(f'deleted_sn_note {olt_port}: {e}')
        return ''
