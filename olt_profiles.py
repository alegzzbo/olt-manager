"""
OLT service profile parsing and DB cache.
Extracted to avoid circular imports between routes/oxidized.py and routes/reg.py.
"""
import re as _re
import logging

log = logging.getLogger(__name__)


def parse_oxd_profiles(raw: str) -> dict:
    """
    Parse onu-profile blocks from OLT config (Oxidized format).
    Returns {profile_name: {'vlan': str, 'raw': str}}
    Matches blocks:
      pon
      onu-profile gpon remote <name>
        ...
      !
    """
    profiles = {}
    # ZTE C620: '  onu-profile gpon service <name>' ... '  $'
    # (service profile name == ONU 'type' on that platform; no VLAN inside)
    for m in _re.finditer(
            r'^[ \t]*onu-profile\s+gpon\s+service\s+(\S+)[^\n]*\n.*?^[ \t]*\$[ \t]*$',
            raw, _re.MULTILINE | _re.DOTALL):
        profiles[m.group(1).strip()] = {'vlan': ''}
    # ZTE C620 'onu-type <name> gpon' — factory/custom ONU types. They do NOT always have a
    # same-named service profile, so they are stored with the '@type' marker (see
    # load_profiles_from_db: kind='type') and must never be used for 'bind-onu … profile service'.
    for m in _re.finditer(r'^[ \t]*onu-type\s+(\S+)\s+gpon\b', raw, _re.MULTILINE):
        profiles.setdefault(m.group(1).strip(), {'vlan': '@type'})
    if profiles:
        return profiles
    block_re = _re.compile(
        r'^onu-profile\s+gpon\s+remote\s+(\S+)(.*?)^!',
        _re.MULTILINE | _re.DOTALL
    )
    vlan_patterns = [
        r'def-vlan\s+(\d+)',
        r'service\s+\S+\s+gemport\s+\d+\s+vlan\s+(\d+)',
        r'service\s+\S+\s+gemport\s+\d+\s+\S+\s+\S+\s+vlan\s+(\d+)',
        r'vlan-filter\s+ethuni\s+\S+\s+pri\s+\d+\s+vlan\s+(\d+)',
        r'\bvlan\s+(\d{2,4})\b',
    ]
    for m in block_re.finditer(raw):
        name  = m.group(1).strip()
        block = m.group(2)
        vlan  = ''
        for pat in vlan_patterns:
            vm = _re.search(pat, block, _re.I)
            if vm:
                v = int(vm.group(1))
                if 1 <= v <= 4094:
                    vlan = str(v)
                    break
        profiles[name] = {'vlan': vlan}
    return profiles


def save_profiles_to_db(olt_name: str, profiles: dict) -> None:
    import datetime as _dt
    from db import get_db, execute
    # Resolve to canonical app name if possible (Oxidized may use different node name)
    canonical = _resolve_canonical_name(olt_name)
    now = _dt.datetime.utcnow().isoformat(sep=' ', timespec='seconds')
    db = get_db()
    try:
        execute(db, 'DELETE FROM olt_profiles WHERE olt_name=?', (canonical,))
        for name, data in profiles.items():
            execute(db,
                'INSERT INTO olt_profiles (olt_name, name, vlan, updated_at) VALUES (?,?,?,?)',
                (canonical, name, data.get('vlan', ''), now))
        db.commit()
    finally:
        db.close()


def _resolve_canonical_name(olt_name: str) -> str:
    """
    Resolve Oxidized node name to canonical app OLT name.
    Tries exact match first, then matches by oxd_name alias or host.
    """
    try:
        from db import load_settings
        s = load_settings()
        for olt in s.get('olts', []):
            n = olt.get('name', '')
            aliases = olt.get('aliases', [])
            if n == olt_name or olt_name in aliases:
                return n
            # Check oxd_name alias
            if olt_name == olt.get('oxd_name', ''):
                return n
            # Case-insensitive match
            if n.lower() == olt_name.lower():
                return n
    except Exception:
        pass
    return olt_name  # fallback: use as-is


def load_profiles_from_db(olt_name: str) -> dict | None:
    """Load from DB. Tries canonical name and Oxidized node name variants."""
    import datetime as _dt
    from db import get_db, fetchall
    db = get_db()
    try:
        names_to_try = _get_name_variants(olt_name)
        rows = []
        matched_name = None
        for n in names_to_try:
            rows = fetchall(db,
                'SELECT name, vlan, updated_at FROM olt_profiles WHERE olt_name=?', (n,))
            if rows:
                matched_name = n
                break
        if not rows:
            return None
        log.info(f'load_profiles_from_db: {olt_name!r} → matched {matched_name!r}, profiles={[r["name"] for r in rows]}')
        # No TTL: cache is replaced by Oxidized sync whenever OLT config changes.
        out = {}
        for r in rows:
            v = r['vlan'] or ''
            is_type = v.startswith('@')          # C620 onu-type without service profile
            out[r['name']] = {'vlan': '' if is_type else v,
                              'kind': 'type' if is_type else 'service'}
        return out
    finally:
        db.close()


def _get_name_variants(olt_name: str) -> list:
    """Generate all possible name variants for an OLT."""
    variants = [olt_name]
    try:
        from db import load_settings
        s = load_settings()
        for olt in s.get('olts', []):
            n = olt.get('name', '')
            if n == olt_name or n.lower() == olt_name.lower():
                # Add Oxidized node name (oxd_name or derived from name)
                oxd = olt.get('oxd_name', '')
                if oxd and oxd not in variants:
                    variants.append(oxd)
                al = olt.get('aliases') or []
                if isinstance(al, str):
                    al = [a.strip() for a in al.split(',') if a.strip()]
                for a in al:
                    if a not in variants:
                        variants.append(a)
                # Also try lowercase with dashes (common Oxidized convention)
                dash_name = n.lower().replace('_', '-').replace(' ', '-')
                if dash_name not in variants:
                    variants.append(dash_name)
                break
    except Exception:
        pass
    # Always try lowercase-dash variant
    dash = olt_name.lower().replace('_', '-').replace(' ', '-')
    if dash not in variants:
        variants.append(dash)
    return variants


def get_profiles_cached(olt_name: str) -> dict:
    """
    DB first (24h TTL) → Oxidized HTTP bootstrap → empty.
    Only uses Oxidized if OLT is confirmed in Oxidized node list.
    Falls back to empty (caller uses telnet) if not found.
    """
    # Check Oxidized node list first — if OLT not there, go straight to telnet
    in_oxd = _olt_in_oxidized(olt_name)
    log.info(f'get_profiles_cached: {olt_name!r} in_oxidized={in_oxd}')
    if not in_oxd:
        return {}

    cached = load_profiles_from_db(olt_name)
    if cached is not None:
        return cached

    # Bootstrap: fetch once directly from Oxidized
    try:
        raw = _fetch_oxd_config(olt_name)
        if not raw:
            return {}
        profiles = parse_oxd_profiles(raw)
        if profiles:
            save_profiles_to_db(olt_name, profiles)
        return profiles
    except Exception as e:
        log.warning(f'get_profiles_cached bootstrap {olt_name}: {e}')
        return {}


def _olt_in_oxidized(olt_name: str) -> bool:
    """Check if OLT has profiles in DB (populated by Oxidized auto-sync).
    No HTTP request — just DB lookup."""
    try:
        from db import get_db, fetchone
        db = get_db()
        try:
            for name in _get_name_variants(olt_name):
                if fetchone(db, 'SELECT 1 FROM olt_profiles WHERE olt_name=? LIMIT 1', (name,)):
                    return True
        finally:
            db.close()
    except Exception:
        pass
    return False


def _fetch_oxd_config(olt_name: str) -> str:
    """One-time HTTP fetch from Oxidized for bootstrap."""
    from db import load_settings
    from olt_driver import get_olt_config
    import urllib.request as _ur
    s = load_settings()
    _ox = s.get('oxidized') or {}
    oxd_url   = (_ox.get('url') or s.get('oxidized_url', '')).rstrip('/')
    oxd_token = _ox.get('token') or s.get('oxidized_token', '')
    if not oxd_url:
        return ''
    cfg  = get_olt_config(olt_name)
    node = cfg.get('oxd_name') or olt_name
    headers = {'Authorization': f'Token {oxd_token}'} if oxd_token else {}
    req = _ur.Request(f'{oxd_url}/node/fetch/{_ur.quote(node)}', headers=headers)
    with _ur.urlopen(req, timeout=10) as resp:
        return resp.read().decode('utf-8', errors='replace')


_RE_ONU_IFACE = _re.compile(r'^gpon-onu_\d+/(\d+)/(\d+):(\d+)$')


def get_cached_sn_map(olt_name: str) -> dict:
    """Oxidized cache -> {(slot, port, lead): SN}. Empty dict if OLT not cached."""
    from db import get_db, fetchall
    db = get_db()
    try:
        for n in _get_name_variants(olt_name):
            rows = fetchall(db, 'SELECT onu_iface, sn FROM oxidized_cache WHERE olt_name=?', (n,))
            if rows:
                res = {}
                for r in rows:
                    m = _RE_ONU_IFACE.match(r['onu_iface'] or '')
                    if m:
                        res[(int(m.group(1)), int(m.group(2)), int(m.group(3)))] = r['sn']
                return res
        return {}
    finally:
        db.close()


def get_cached_type_map(olt_name: str) -> dict:
    """Oxidized cache -> {(slot, port, lead): onu_type}. Empty dict if OLT not cached."""
    from db import get_db, fetchall
    db = get_db()
    try:
        for n in _get_name_variants(olt_name):
            rows = fetchall(db, 'SELECT onu_iface, onu_type FROM oxidized_cache WHERE olt_name=?', (n,))
            if rows:
                res = {}
                for r in rows:
                    m = _RE_ONU_IFACE.match(r['onu_iface'] or '')
                    if m and r['onu_type']:
                        res[(int(m.group(1)), int(m.group(2)), int(m.group(3)))] = r['onu_type']
                return res
        return {}
    finally:
        db.close()


def parse_onu_types(raw: str) -> list:
    """
    ZTE C620 'show onu-type' → list of GPON ONU type names:
        ONU type name:          1ETH-bridge
        PON type:               gpon
    EPON (and other PON types) are dropped.
    """
    import re as _r
    res, cur = [], None
    for line in (raw or '').splitlines():
        m = _r.match(r'\s*ONU type name\s*:\s*(\S+)', line, _r.I)
        if m:
            cur = m.group(1)
            continue
        m = _r.match(r'\s*PON type\s*:\s*(\S+)', line, _r.I)
        if m and cur:
            if m.group(1).lower() == 'gpon' and cur not in res:
                res.append(cur)
            cur = None
    return res
