"""Защита от инъекций в CLI оборудования (OLT/BRAS по Telnet).

Команда уходит в сокет как ``cmd + '\\r\\n'``, поэтому CR/LF внутри значения
превращается в отдельную команду. Модуль даёт:

* ``assert_safe_cmd`` — последний рубеж в connection_manager (любой источник);
* ``check_cli_line`` / ``check_cli_lines`` — проверка свободного ввода
  (текстовые блоки команд из UI/API) на управляющие символы и опасные команды.
"""
import re

__all__ = ['UnsafeCommand', 'assert_safe_cmd', 'check_cli_line', 'check_cli_lines',
           'RE_SVC_NAME', 'RE_ONU_TYPE']


class UnsafeCommand(ValueError):
    """Команда содержит недопустимые символы или запрещённую операцию."""


# Любые управляющие символы (CR/LF/NUL/TAB/ESC/Ctrl-C/Ctrl-Z...), DEL и 0xFF (Telnet IAC).
_CTRL = re.compile(r'[\x00-\x1f\x7f\xff]')

# Имя сервиса gemport (service <name> gemport ...) и тип ONU.
RE_SVC_NAME = re.compile(r'^[\w.\-]{1,64}$')
RE_ONU_TYPE = re.compile(r'^[\w.+\-/]{1,64}$')

# Свободный ввод не должен менять доступ к оборудованию, выводить из режима
# конфигурации ONU, перегружать/стирать устройство или выгружать конфиг наружу.
_DENY = re.compile(
    r'^(?:no\s+)?(?:(?:'
    r'reload|reboot|restart|erase|format|delete|del|copy|upload|download|backup|restore|'
    r'factory|boot|write\s+(?:erase|file|memory\s+\S)|'
    r'username|enable|password|secret|aaa|radius(?:-server)?|tacacs(?:-server)?|'
    r'snmp(?:-server|-agent)?|community|ssh|telnet|ftp|tftp|sftp|scp|ntp|syslog|logging|'
    r'banner|hostname|'
    r'configure|conf|config|end|exit|quit|logout|return|!'
    r')(?![\w-])|'
    # смена контекста: интерфейсы порта/ONU/vlan и т.п. (interface eth ... внутри pon-onu-mng допустим)
    r'interface\s+(?:gpon|xgpon|xpon|epon|vport|vlan|loopback|smartgroup|mgmt|gei|xgei|tgei))',
    re.I)


def assert_safe_cmd(cmd) -> None:
    """Команда — одна строка без управляющих символов (иначе UnsafeCommand)."""
    if isinstance(cmd, (tuple, list)):
        cmd = cmd[0] if cmd else ''
    if isinstance(cmd, str) and _CTRL.search(cmd):
        raise UnsafeCommand('недопустимые управляющие символы в команде для оборудования')


def check_cli_line(line: str, name: str = 'cmd') -> str:
    """Проверить одну строку свободного CLI-ввода, вернуть её без пробелов по краям."""
    s = str(line).strip()
    if not s:
        return ''
    if len(s) > 256:
        raise UnsafeCommand(f'{name}: строка длиннее 256 символов')
    if _CTRL.search(s):
        raise UnsafeCommand(f'{name}: недопустимые управляющие символы')
    if _DENY.match(s):
        raise UnsafeCommand(f'{name}: команда запрещена в свободном вводе: {s[:40]!r}')
    return s


def check_cli_lines(text, name: str = 'cmds', max_lines: int = 200) -> str:
    """Проверить многострочный блок; вернуть очищенный блок (строки через \\n)."""
    if text is None or text == '':
        return ''
    lines = [check_cli_line(l, name) for l in str(text).replace('\r\n', '\n').split('\n')]
    lines = [l for l in lines if l]
    if len(lines) > max_lines:
        raise UnsafeCommand(f'{name}: слишком много строк (максимум {max_lines})')
    return '\n'.join(lines)
