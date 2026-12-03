"""
Audit logger — записывает действия пользователей с OLT в таблицу audit_log.
Также пишет в Python logging для файлового лога/stdout.

Действия:
  reg_onu      — регистрация ONU
  delete_onu   — удаление ONU
  copy_onu     — перенос ONU (запись конфигурации на целевой порт)
  port_action  — shutdown/enable/reset/reboot/flap/save
  bras_clear   — сброс сессии BRAS
  bras_clear_all — сброс всех сессий
"""
import datetime
import logging

log = logging.getLogger('audit')


def audit(username: str, action: str, olt: str,
          detail: str = '', result: str = 'ok') -> None:
    """
    Write one audit record:
      username  — who (from Flask session)
      action    — what (reg_onu, delete_onu, copy_onu, port_action, ...)
      olt       — which OLT (or BRAS name)
      detail    — free-form string: SN, interface, port, params...
      result    — 'ok' | 'error: ...'
    """
    now = datetime.datetime.now().isoformat(sep=' ', timespec='seconds')

    # Python log — always, even if DB write fails
    level = logging.WARNING if result.startswith('error') else logging.INFO
    log.log(level, f'[{now}] {username} | {action} | {olt} | {detail} | {result}')

    # DB write — best-effort, never raises
    try:
        from db import db_conn, execute
        with db_conn() as conn:
            execute(conn,
                'INSERT INTO audit_log (timestamp, username, action, olt, detail, result) '
                'VALUES (?, ?, ?, ?, ?, ?)',
                (now, username, action, olt, detail, (result or '')[:16]),
            )
    except Exception as e:
        log.error(f'audit DB write failed: {e}')


def get_current_user() -> str:
    """Safely get username from Flask session (returns 'system' if outside request)."""
    try:
        from flask import session
        return session.get('user', 'unknown')
    except RuntimeError:
        return 'system'
