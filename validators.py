"""
Input validation for route handlers.
No external dependencies — stdlib only.
Uses a thin declarative schema instead of pydantic.
"""
from __future__ import annotations
import re
from flask import request, jsonify
from functools import wraps
from typing import Any

# ── Validation error ──────────────────────────────────────────────────────────

class ValidationError(Exception):
    def __init__(self, errors: dict[str, str]):
        self.errors = errors
        super().__init__(str(errors))


# ── Field validators ──────────────────────────────────────────────────────────

# C620 style (gpon_olt-1/1/1, gpon_onu-1/1/1:1) → internal canonical C320 style
_RE_C620_NAME = re.compile(r'(?<![\w-])([a-z]*pon)_(olt|onu)-(?=\d)', re.I)


def canon_iface(text):
    """gpon_onu-1/1/1:1 → gpon-onu_1/1/1:1 (any text; non-str returned as is)."""
    if not isinstance(text, str):
        return text
    return _RE_C620_NAME.sub(lambda m: f'{m.group(1)}-{m.group(2)}_', text)


_RE_OLT_PORT  = re.compile(r'^gpon-olt_\d+/\d+/\d+$')
_RE_ONU_IFACE = re.compile(r'^gpon-onu_\d+/\d+/\d+:\d+$')
_RE_SN        = re.compile(r'^[A-Za-z0-9]{4,32}$')  # only alphanumeric, no special chars
_RE_OLT_NAME  = re.compile(r'^[\w\-. ]{1,128}$')
_RE_VLAN      = re.compile(r'^\d{1,4}$')


def _str(val: Any, min_len: int = 1, max_len: int = 256,
          pattern: re.Pattern | None = None, name: str = '') -> str:
    if val is None or val == '':
        raise ValueError(f'{name}: обязательное поле')
    s = str(val).strip()
    if pattern is not None and pattern.pattern.startswith(('^gpon-o', 'gpon-o')):
        s = canon_iface(s)          # accept C620 names, work in canonical form
    if len(s) < min_len:
        raise ValueError(f'{name}: минимум {min_len} символов')
    if len(s) > max_len:
        raise ValueError(f'{name}: максимум {max_len} символов')
    if pattern and not pattern.fullmatch(s):
        raise ValueError(f'{name}: неверный формат')
    return s


def _int(val: Any, min_v: int = 1, max_v: int = 128, name: str = '') -> int:
    try:
        n = int(val)
    except (TypeError, ValueError):
        raise ValueError(f'{name}: ожидается целое число')
    if not (min_v <= n <= max_v):
        raise ValueError(f'{name}: должно быть от {min_v} до {max_v}')
    return n


def _opt_str(val: Any, max_len: int = 256, pattern: re.Pattern | None = None,
              name: str = '') -> str:
    if val is None:
        return ''
    s = str(val).strip()
    if len(s) > max_len:
        raise ValueError(f'{name}: максимум {max_len} символов')
    if s and pattern and not pattern.fullmatch(s):
        raise ValueError(f'{name}: неверный формат')
    return s


def _opt_line(val: Any, max_len: int = 256, name: str = '') -> str:
    """Однострочное значение для CLI: без CR/LF/NUL (защита от инъекции команд)."""
    s = _opt_str(val, max_len, name=name)
    if any(c in s for c in ('\r', '\n', '\x00')):
        raise ValidationError({name: 'недопустимые символы'})
    return s


def _list_of_str(val: Any, max_items: int = 256, name: str = '',
                 pattern: re.Pattern | None = None) -> list[str]:
    if not isinstance(val, list):
        raise ValueError(f'{name}: ожидается список')
    if len(val) > max_items:
        raise ValueError(f'{name}: слишком много элементов')
    result = []
    bad = []
    for v in val:
        s = str(v).strip()
        if not s:
            continue
        if pattern and not pattern.fullmatch(s):
            bad.append(s[:20])
        else:
            result.append(s)
    if bad:
        raise ValueError(f'{name}: неверный формат: {", ".join(bad)}')
    return result


# ── Validated request parsers ─────────────────────────────────────────────────

def parse_reg_register(d: dict) -> dict:
    errors = {}
    out = {}
    fields = {
        'olt':      lambda v: _str(v, pattern=_RE_OLT_NAME,  name='olt'),
        'olt_port': lambda v: _str(v, pattern=_RE_OLT_PORT,  name='olt_port'),
        'sn':       lambda v: _str(v, pattern=_RE_SN,        name='sn'),
    }
    for key, fn in fields.items():
        try:
            out[key] = fn(d.get(key))
        except ValueError as e:
            errors[key] = str(e)

    try:
        vlan = str(d.get('vlan', '')).strip()
        if not vlan or not _RE_VLAN.fullmatch(vlan) or not (1 <= int(vlan) <= 4094):
            raise ValueError('vlan: число от 1 до 4094')
        out['vlan'] = vlan
    except ValueError as e:
        errors['vlan'] = str(e)

    try:
        out['lead'] = _int(d.get('lead', 1), 1, 128, 'lead')
    except ValueError as e:
        errors['lead'] = str(e)

    out['line_profile']      = _opt_line(d.get('line_profile'),    128, name='line_profile')
    out['service_profile']   = _opt_line(d.get('service_profile'), 128, name='service_profile')
    out['replace']           = bool(d.get('replace', False))
    out['eth_vlans']         = d.get('eth_vlans', {}) if isinstance(d.get('eth_vlans'), dict) else {}
    out['gem_services']      = d.get('gem_services', []) if isinstance(d.get('gem_services'), list) else []

    # Pass-through fields read by routes/reg.py:register()
    out['type']              = _opt_line(d.get('type'),            32,   name='type')
    out['onu_type']          = _opt_line(d.get('onu_type'),        32,   name='onu_type')
    out['description']       = _opt_line(d.get('description'),     256,  name='description')
    out['replace_sn']        = _opt_line(d.get('replace_sn'),      64,   name='replace_sn')
    out['pon_mng_extra']     = _opt_str(d.get('pon_mng_extra'),   2048, name='pon_mng_extra')
    out['interface_extra']   = _opt_str(d.get('interface_extra'), 2048, name='interface_extra')
    out['interface_cmds']    = _opt_str(d.get('interface_cmds'),  4096, name='interface_cmds')
    out['pon_mng_cmds']      = _opt_str(d.get('pon_mng_cmds'),    4096, name='pon_mng_cmds')

    # Whether the user explicitly edited (and possibly cleared) the textarea.
    # If True and the value is empty — send no default commands for that section.
    out['iface_cmds_edited']   = bool(d.get('iface_cmds_edited',   False))
    out['pon_mng_cmds_edited'] = bool(d.get('pon_mng_cmds_edited', False))

    if errors:
        raise ValidationError(errors)
    return out


def parse_free_lead(d: dict) -> dict:
    errors = {}
    out = {}
    for key, pat, label in [('olt', _RE_OLT_NAME, 'olt'), ('olt_port', _RE_OLT_PORT, 'olt_port')]:
        try:
            out[key] = _str(d.get(key), pattern=pat, name=label)
        except ValueError as e:
            errors[key] = str(e)
    if errors:
        raise ValidationError(errors)
    return out


def parse_copy_write(d: dict) -> dict:
    errors = {}
    out = {}
    for key, pat, label in [('olt', _RE_OLT_NAME, 'olt'), ('target_port', _RE_OLT_PORT, 'target_port')]:
        try:
            out[key] = _str(d.get(key), pattern=pat, name=label)
        except ValueError as e:
            errors[key] = str(e)
    out['onus']       = d.get('onus', [])   if isinstance(d.get('onus'), list)    else []
    out['vlan_rules'] = d.get('vlan_rules', []) if isinstance(d.get('vlan_rules'), list) else []
    out['operator']   = _opt_str(d.get('operator'), 128, name='operator')
    out['notes']      = _opt_str(d.get('notes'),    512, name='notes')
    if errors:
        raise ValidationError(errors)
    return out


def parse_copy_read_by_sn(d: dict) -> dict:
    errors = {}
    out = {}
    try:
        out['olt'] = _str(d.get('olt'), pattern=_RE_OLT_NAME, name='olt')
    except ValueError as e:
        errors['olt'] = str(e)
    try:
        out['sns'] = _list_of_str(d.get('sns', []), max_items=512, name='sns', pattern=_RE_SN)
        if not out['sns']:
            errors['sns'] = 'sns: укажите хотя бы один серийный номер'
    except ValueError as e:
        errors['sns'] = str(e)
    if errors:
        raise ValidationError(errors)
    return out


def parse_vlan_from_profile(d: dict) -> dict:
    errors = {}
    out = {}
    try:
        out['olt'] = _str(d.get('olt'), pattern=_RE_OLT_NAME, name='olt')
    except ValueError as e:
        errors['olt'] = str(e)
    out['profile'] = _opt_str(d.get('profile'), 128, name='profile')
    if errors:
        raise ValidationError(errors)
    return out


# ── Flask error handler decorator ────────────────────────────────────────────

def validated(parser):
    """
    Decorator — runs parser(request.json) before the route function.
    On ValidationError returns 400 with {errors: {...}}.
    On unexpected exception returns 400 with {error: str}.

    Usage:
        @reg_bp.post('/register')
        @login_required
        @validated(parse_reg_register)
        def register(data):   # receives validated dict
            ...
    """
    def decorator(fn):
        @wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                data = parser(request.json or {})
            except ValidationError as e:
                return jsonify({'errors': e.errors}), 400
            except Exception as e:
                return jsonify({'error': f'Invalid request: {e}'}), 400
            return fn(data, *args, **kwargs)
        return wrapper
    return decorator


# ── Public helpers for inline validation in routes ──────────────────────────

def safe_sn(value: str) -> str:
    """Validate SN or raise ValueError. Use before inserting into telnet commands."""
    s = str(value or '').strip()
    if not _RE_SN.fullmatch(s):
        raise ValueError(f'bad sn format: {s!r}')
    return s


def safe_olt_port(value: str) -> str:
    """Validate gpon-olt_X/X/X or raise ValueError."""
    s = canon_iface(str(value or '').strip())
    if not _RE_OLT_PORT.fullmatch(s):
        raise ValueError(f'bad olt_port format: {s!r}')
    return s


def safe_onu_iface(value: str) -> str:
    """Validate gpon-onu_X/X/X:N or raise ValueError."""
    s = canon_iface(str(value or '').strip())
    if not _RE_ONU_IFACE.fullmatch(s):
        raise ValueError(f'bad onu_iface format: {s!r}')
    return s


# ── BRAS validators ──────────────────────────────────────────────────────────

_RE_BRAS_IFACE = re.compile(r'^[\w/.:-]{1,128}$')  # letters, digits, / . : - _


def safe_bras_interface(value: str) -> str:
    """Validate BRAS interface name or raise ValueError.
    Prevents command injection via newlines/special chars in Telnet commands."""
    s = str(value or '').strip()
    if not s:
        raise ValueError('interface: обязательное поле')
    if '\n' in s or '\r' in s:
        raise ValueError('interface: недопустимые символы')
    if not _RE_BRAS_IFACE.fullmatch(s):
        raise ValueError(f'interface: неверный формат: {s!r}')
    return s


def safe_bras_name(value: str, settings: dict | None = None) -> str:
    """Validate BRAS name: must be alphanumeric+dash+underscore,
    and optionally must exist in settings['bras'] list."""
    s = str(value or '').strip()
    if not s:
        raise ValueError('bras: обязательное поле')
    if not re.fullmatch(r'[\w\-. ]{1,128}', s):
        raise ValueError(f'bras: неверный формат: {s!r}')
    if settings is not None:
        known = {b.get('name', '') for b in settings.get('bras', [])}
        if s not in known:
            raise ValueError(f'bras: {s!r} не найден в настройках')
    return s
