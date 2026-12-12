"""
Connection manager.

BRAS  — persistent single connections with keep-alive (unchanged).
OLT   — persistent session pool (POOL_SIZE per host), keep-alive, reconnect.
        Commands are queued via asyncio.Queue per host — never concurrent.
        Pool of 2 means 2 pre-authenticated sessions available; commands are
        dispatched to a free session. If both busy — queued, not dropped.
"""
from __future__ import annotations

import asyncio
import re
import threading
import datetime
import time as _monotime
import logging
import socket as _socket
import errno

import telnetlib3
from parsers import check_write_reply, OltOutputError
from cli_safe import assert_safe_cmd
from timeutil import utcnow

log = logging.getLogger(__name__)

# Default pool size — overridden at runtime from settings.json
OLT_POOL_SIZE  = 1
BRAS_POOL_SIZE = 1  # currently BrasClient is single-connection, future use


def _get_olt_pool_size(host: str = '') -> int:
    try:
        from db import load_settings
        s = load_settings()
        if host:
            for olt in s.get('olts', []):
                if olt.get('host') == host and olt.get('pool_size'):
                    return max(1, int(olt['pool_size']))
        return max(1, int(s.get('olt_pool_size', 1)))
    except Exception:
        return OLT_POOL_SIZE


def _keepalive_reconnect_enabled() -> bool:
    try:
        from db import load_settings
        return bool(load_settings().get('olt_keepalive_reconnect', True))
    except Exception:
        return True


# ─── FAST-FAIL: host reachability ────────────────────────────────────────────

class OltUnreachable(ConnectionError):
    """OLT не отвечает на TCP/23 — операция прервана без ожидания таймаутов."""


_PROBE_TIMEOUT = 3.0   # сек на TCP-проверку порта 23
_DOWN_TTL      = 20.0  # сек: после отказа новые запросы к хосту падают мгновенно
_down_hosts: dict = {}  # host -> (monotonic_until, reason, tcp)  tcp=False: TCP жив, сбой логина


def host_is_down(host: str, tcp_only: bool = False) -> str | None:
    """Причина, если хост недавно признан недоступным, иначе None.
    tcp_only=True — учитывать только отказ TCP/23 (не сбой telnet-логина)."""
    v = _down_hosts.get(host)
    if not v:
        return None
    if _monotime.monotonic() >= v[0]:
        _down_hosts.pop(host, None)
        return None
    if tcp_only and not v[2]:
        return None
    return v[1]


def _mark_down(host: str, reason: str, tcp: bool = True) -> None:
    _down_hosts[host] = (_monotime.monotonic() + _DOWN_TTL, reason, tcp)


def _mark_up(host: str) -> None:
    _down_hosts.pop(host, None)


async def _probe_tcp(host: str, port: int = 23, timeout: float = _PROBE_TIMEOUT) -> str | None:
    """None — порт отвечает; иначе строка-причина."""
    try:
        _r, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        try:
            w.close()
            await asyncio.wait_for(w.wait_closed(), 1.0)   # не оставлять полуоткрытый сокет/VTY
        except Exception:
            pass
        return None
    except asyncio.TimeoutError:
        return f'нет ответа за {timeout:.0f}с (TCP/{port})'
    except ConnectionRefusedError:
        return f'соединение отклонено (TCP/{port})'
    except OSError as e:
        return f'{e.strerror or e}'


def _unreachable_msg(host: str, reason: str) -> str:
    return f'ERROR: OLT {host} недоступна: {reason}'


# ─── BRAS CLIENT (unchanged) ─────────────────────────────────────────────────

class BrasClient:
    def __init__(self, host: str, username: str, password: str, name: str):
        self.host = host
        self.username = username
        self.password = password
        self.name = name
        self.reader = self.writer = None
        self.connected = False
        self._lock: asyncio.Lock | None = None
        self._ka_task = None
        self._last_used: float = 0.0
        self._last_error = None
        self._last_ok = 0.0
        self._fail_count = 0

    async def _read_until(self, expected: str, timeout: float = 30) -> str:
        buf = ''
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        idle_loops = 0
        while expected not in buf:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError(f'waiting for {expected!r}')
            try:
                chunk = await asyncio.wait_for(self.reader.read(8192), min(1.5, remaining))
                if not chunk:  # КРИТИЧЕСКАЯ ПРАВКА
                    raise ConnectionError("Connection closed by peer (EOF)")
                buf += chunk
            except asyncio.TimeoutError:
                idle_loops += 1
                if idle_loops > 20:  # ~20 * 1.5s = 30 сек тишины
                    raise asyncio.TimeoutError("no data from device")
        return buf

    async def connect(self) -> bool:
        try:
            self.reader, self.writer = await asyncio.wait_for(
                telnetlib3.open_connection(self.host, 23, encoding='cp1251', cols=200, rows=48), 20)
            await self._read_until('Username:', 15)
            self.writer.write(self.username + '\n')
            await self._read_until('Password:', 10)
            self.writer.write(self.password + '\n')
            try:
                await self._read_until('#', 15)
            except asyncio.TimeoutError:
                await self._read_until('>', 5)
            self.writer.write('terminal length 0\n')
            try:
                await self._read_until('#', 5)
            except Exception:
                pass
            self.connected = True
            self._last_error = None
            self._fail_count = 0
            self._last_ok = _monotime.time()
            self._lock = asyncio.Lock()
            self._ka_task = asyncio.get_running_loop().create_task(self._keepalive())
            log.info(f'BRAS {self.name} connected')
            return True
        except Exception as e:
            log.warning(f'BRAS {self.name} connect failed: {e}')
            self.connected = False
            self._last_error = f'{type(e).__name__}: {e}'[:200]
            self._fail_count += 1
            return False

    async def reconnect(self) -> bool:
        await self.disconnect()
        for attempt in range(1, 4):
            log.info(f'BRAS {self.name} reconnect {attempt}/3')
            if await self.connect():
                return True
            await asyncio.sleep(5)
        return False

    async def disconnect(self) -> None:
        self.connected = False
        if self._ka_task:
            self._ka_task.cancel()
            self._ka_task = None
        if self.writer:
            try:
                self.writer.close()
            except Exception:
                pass
        self.reader = self.writer = None

    async def send(self, cmd: str, timeout: float = 60,
                   prompt: str = '#', _retry: bool = False) -> str | None:
        assert_safe_cmd(cmd)        # CR/LF в значении = вторая команда на оборудовании
        if not self.connected:
            if not await self.reconnect():
                return None
        if not self._lock:
            self._lock = asyncio.Lock()
        try:
            async with self._lock:
            # Drain stale data
                try:
                    while True:
                        c = await asyncio.wait_for(self.reader.read(4096), 0.05)
                        if not c:
                            break
                except asyncio.TimeoutError:
                    pass
                self.writer.write(cmd + '\n')
                raw = await self._read_until(prompt, timeout)
                clean = re.sub(r'\x08+|\r', '', raw).strip()
                lines = clean.split('\n')
                start = next(
                    (i + 1 for i, l in enumerate(lines) if cmd.strip() in l.strip()), 0)
                end = len(lines)
                if lines and lines[-1].strip().endswith(prompt):
                    end -= 1
                result = '\n'.join(lines[start:end]).strip()
                self._last_used = _monotime.monotonic()
                return result
        except Exception as e:
            log.warning(f'BRAS {self.name} send error: {e}')
            self.connected = False
            if not _retry and await self.reconnect():
                return await self.send(cmd, timeout, prompt, _retry=True)
            return None

    async def _keepalive(self) -> None:
        try:
            while True:
                await asyncio.sleep(30)
                if not self.connected or not self.writer:
                    continue
                if self._lock and self._lock.locked():
                    continue
                if _monotime.monotonic() - self._last_used < 60:
                    continue
                try:
                    self.writer.write('\r')
                    await asyncio.wait_for(self.reader.read(256), 1.0)
                    self._last_used = _monotime.monotonic()
                except Exception:
                    await self.reconnect()
        except asyncio.CancelledError:
            pass


# ─── PROMPT MATCHING ─────────────────────────────────────────────────────────


def _prompt_hit(buf: bytes, prompt_b: bytes) -> bool:
    """Приглашение найдено в конце вывода.

    Обычные приглашения ('#', '(config)#') — строго в конце буфера. Токены режимов
    ('pon-onu-mng', 'yes/no') часто лежат внутри приглашения, а не в его конце:
    «OLT(gpon-onu-mng 1/1/3:21)#» или «Confirm to reboot? [yes/no]:». Для них
    достаточно, чтобы токен был в последней строке, а строка заканчивалась
    символом приглашения (эхо самой команды такой символ не содержит).
    """
    tail = buf.rstrip(b' \t\r\n\x00')
    if tail.endswith(prompt_b):
        return True
    if prompt_b[-1:] in (b'#', b'>'):
        return False
    last = tail.rsplit(b'\n', 1)[-1].rstrip()
    # Вопрос подтверждения ([yes/no]:) заканчивается на : ? ]; приглашение режима — на # или >.
    # Эхо команды, оборванное на ':' посреди чанка («pon-onu-mng gpon-onu_1/1/3:»), не считается.
    if b'yes/no' in prompt_b.lower():
        return prompt_b.lower() in last.lower() and last.endswith((b':', b'?', b']'))
    return prompt_b in last and last.endswith((b'#', b'>'))


# ─── OLT SESSION — one persistent Telnet connection ──────────────────────────

class OltSession:
    def __init__(self, host, user, pw,
                 username_prompt, password_prompt,
                 shell_prompt, term_cmd, index=0):
        self.host = host
        self.user = user
        self.pw = pw
        self.username_prompt = username_prompt
        self.password_prompt = password_prompt
        self.shell_prompt = shell_prompt
        self.term_cmd = term_cmd
        self.index = index
        self.batch_lock = asyncio.Lock()
        self.reader = None
        self.writer = None
        self.connected = False
        self._lock = asyncio.Lock()
        self._ka_task = None
        self._last_used = 0.0
        self._last_ka   = _monotime.monotonic()
        self._reconnect_lock = asyncio.Lock()
        self._transport = None
        self._unreachable = None
        self._last_error = None
        self._last_ok = 0.0          # wall-clock
        self._fail_count = 0
        self._ka_retry_at = 0.0
        self._ka_ping_fails = 0
        self._retired = False

    def _get_raw_socket(self):
        """Get the actual underlying socket.socket object from telnetlib3 transport."""
        if self.writer is None:
            return None
        try:
            transport = getattr(self.writer, 'transport', None)
            if transport is None:
                return None
            sock = transport.get_extra_info('socket')
            return sock
        except Exception:
            return None

    def _get_transport(self):
        """Get asyncio transport directly."""
        if self.writer is None:
            return None
        try:
            return getattr(self.writer, 'transport', None)
        except Exception:
            return None

    def _set_socket_options(self, sock):
        """Configure aggressive TCP keepalive and timeouts."""
        if sock is None:
            return
        try:
            sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_KEEPALIVE, 1)
            if hasattr(_socket, 'TCP_KEEPIDLE'):
                sock.setsockopt(_socket.IPPROTO_TCP, _socket.TCP_KEEPIDLE, 15)
            if hasattr(_socket, 'TCP_KEEPINTVL'):
                sock.setsockopt(_socket.IPPROTO_TCP, _socket.TCP_KEEPINTVL, 5)
            if hasattr(_socket, 'TCP_KEEPCNT'):
                sock.setsockopt(_socket.IPPROTO_TCP, _socket.TCP_KEEPCNT, 3)
            if hasattr(_socket, 'TCP_USER_TIMEOUT'):
                sock.setsockopt(_socket.IPPROTO_TCP, _socket.TCP_USER_TIMEOUT, 30000)
            import struct
            sock.setsockopt(_socket.SOL_SOCKET, _socket.SO_LINGER, struct.pack('ii', 1, 0))
            log.debug(f'OLT {self.host}[{self.index}] socket options set')
        except Exception as e:
            log.debug(f'OLT {self.host}[{self.index}] socket options error: {e}')

    def _force_close_socket(self):
        """Forcefully close underlying socket to prevent connection leaks."""
        transport = self._get_transport()
        sock = self._get_raw_socket()
        if transport is not None:
            # Abort asyncio transport first so epoll/selector removes the fd before closing it.
            try:
                if hasattr(transport, 'abort'):
                    transport.abort()
                    log.info(f'OLT {self.host}[{self.index}] transport aborted')
                elif hasattr(transport, 'close'):
                    transport.close()
            except Exception as e:
                log.debug(f'OLT {self.host}[{self.index}] transport abort error: {e}')
        elif sock is not None:
            try:
                fd = sock.fileno() if hasattr(sock, 'fileno') else -1
                log.info(f'OLT {self.host}[{self.index}] force-closing socket fd={fd}')
                try:
                    sock.shutdown(_socket.SHUT_RDWR)
                except (OSError, _socket.error) as e:
                    log.debug(f'OLT {self.host}[{self.index}] shutdown error: {e}')
                try:
                    sock.close()
                except (OSError, _socket.error) as e:
                    log.debug(f'OLT {self.host}[{self.index}] close error: {e}')
            except Exception as e:
                log.debug(f'OLT {self.host}[{self.index}] force close error: {e}')

        self._transport = None

    def _is_socket_alive(self) -> bool:
        """Check if socket is actually alive."""
        sock = self._get_raw_socket()
        if sock is None:
            return False
        try:
            err = sock.getsockopt(_socket.SOL_SOCKET, _socket.SO_ERROR)
            if err != 0:
                log.debug(f'OLT {self.host}[{self.index}] socket error {errno.errorcode.get(err, err)}')
                return False
            try:
                sock.getpeername()
            except (OSError, _socket.error):
                return False
            return True
        except (OSError, _socket.error, AttributeError) as e:
            log.debug(f'OLT {self.host}[{self.index}] socket check error: {e}')
            return False

    async def _read_until(self, prompt, timeout):
        buf = b''
        prompt_b = prompt.encode() if isinstance(prompt, str) else prompt
        deadline = asyncio.get_running_loop().time() + timeout
        MAX_BUF = 10 * 1024 * 1024
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                log.warning(f'OLT {self.host}[{self.index}] prompt {prompt!r} not seen in {timeout}s; '
                            f'tail={buf[-200:]!r}')
                raise asyncio.TimeoutError(f"Prompt {prompt!r} not seen in {timeout}s")
            try:
                chunk = await asyncio.wait_for(self.reader.read(4096), min(2.0, remaining))
            except asyncio.TimeoutError:
                continue
            if not chunk:
                raise ConnectionError("EOF from OLT")
            buf += chunk
            if len(buf) > MAX_BUF:
                raise ConnectionError(f"Buffer overflow ({len(buf)} bytes) — OLT flood")
            if _prompt_hit(buf, prompt_b):
                return buf.decode('utf-8', errors='replace')

    async def connect(self):
        if self._retired:
            return False
        reason = host_is_down(self.host)
        if reason:
            log.warning(f'OLT {self.host}[{self.index}] unreachable: {reason}')
            self.connected = False
            self._last_error = reason
            self._fail_count += 1
            self._unreachable = reason
            return False
        self._unreachable = None
        try:
            return await asyncio.wait_for(self._connect_inner(), timeout=40)
        except asyncio.TimeoutError:
            log.warning(f'OLT {self.host}[{self.index}] connect overall timeout (40s)')
            await self._cleanup_connection()
            self._last_error = 'таймаут логина (40с): нет промпта Username/Password/shell'
            self._fail_count += 1
            return False
        except asyncio.CancelledError:
            self._force_close_socket()
            self.connected = False
            self.reader = None
            self.writer = None
            raise

    async def _connect_inner(self):
        import traceback as _tb
        caller = ' | '.join(
            f'{f.filename.split("/")[-1]}:{f.lineno} {f.name}'
            for f in _tb.extract_stack()[-5:-1]
        )
        log.info(f'OLT {self.host}[{self.index}] CONNECT called via: {caller}')

        # Ensure any previous connection is fully cleaned up
        await self._cleanup_connection(logout=False)

        try:
            self.reader, self.writer = await asyncio.wait_for(
                telnetlib3.open_connection(self.host, 23, encoding=None, force_binary=True, cols=512, rows=48),
                10)

            # Configure socket options
            sock = self._get_raw_socket()
            if sock:
                self._set_socket_options(sock)
                self._transport = self._get_transport()
                log.info(f'OLT {self.host}[{self.index}] socket fd={sock.fileno()}, peer={sock.getpeername()}')
            else:
                log.warning(f'OLT {self.host}[{self.index}] could not get raw socket')

            try:
                _ = await self._read_until(self.username_prompt, 15)  # drain banner
            except asyncio.TimeoutError:
                log.warning(f'OLT {self.host}[{self.index}] no username prompt in 15s')
                raise
            self.writer.write((self.user + '\r\n').encode())
            await self._read_until(self.password_prompt, 10)
            self.writer.write((self.pw + '\r\n').encode())
            try:
                await self._read_until(self.shell_prompt, 15)
            except asyncio.TimeoutError:
                alt = '>' if self.shell_prompt == '#' else '#'
                log.warning(f'OLT {self.host}[{self.index}] prompt {self.shell_prompt!r} not seen after login, '
                            f'trying {alt!r} (check OLT prompt/credentials in settings)')
                await self._read_until(alt, 5)
            self.writer.write((self.term_cmd + '\r\n').encode())
            try:
                await self._read_until(self.shell_prompt, 5)
            except Exception:
                pass
            self.connected = True
            self._last_error = None
            self._fail_count = 0
            self._ka_retry_at = 0.0
            self._last_ok = _monotime.time()
            _mark_up(self.host)
            self._last_used = _monotime.monotonic()
            log.info(f'OLT {self.host}[{self.index}] connected successfully')
            return True
        except ConnectionRefusedError:
            log.warning(f'OLT {self.host}[{self.index}] connection refused')
            self._force_close_socket()
            self.reader = None
            self.writer = None
            self.connected = False
            self._last_error = 'соединение отклонено (TCP/23)'
            self._fail_count += 1
            raise
        except asyncio.CancelledError:
            self._force_close_socket()
            self.reader = None
            self.writer = None
            self.connected = False
            raise
        except Exception as e:
            log.warning(f'OLT {self.host}[{self.index}] connect failed: {e}')
            await self._cleanup_connection()
            self._last_error = f'{type(e).__name__}: {e}'[:200]
            self._fail_count += 1
            return False

    async def _logout_live_socket(self) -> None:
        """Send exit/quit on a still-live socket so the OLT frees its VTY slot
        immediately instead of keeping it in `who` until VTY idle timeout."""
        if not self.writer or not self._is_socket_alive():
            return
        is_hw = self.shell_prompt == '>'
        cmd = b'\r\nreturn\r\nquit\r\n' if is_hw else b'\r\nend\r\nexit\r\n'
        try:
            self.writer.write(cmd)
            await asyncio.wait_for(self.writer.drain(), 0.4)
            # Wait briefly for OLT EOF so SO_LINGER(1,0) on abort won't discard exit.
            if self.reader is not None:
                deadline = asyncio.get_running_loop().time() + 0.4
                confirm_sent = False
                while True:
                    rem = deadline - asyncio.get_running_loop().time()
                    if rem <= 0:
                        break
                    chunk = await asyncio.wait_for(self.reader.read(256), rem)
                    if not chunk:
                        break
                    if is_hw and not confirm_sent and (b'y/n' in chunk.lower() or b'[n]' in chunk.lower()):
                        confirm_sent = True
                        self.writer.write(b'y\r\n')
                        await asyncio.wait_for(self.writer.drain(), 0.2)
        except Exception:
            pass

    async def _cleanup_connection(self, *, logout: bool = True):
        """Thoroughly clean up any existing connection."""
        self.connected = False
        cur = asyncio.current_task()
        if self._ka_task and self._ka_task is not cur:
            self._ka_task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(self._ka_task), 2.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            self._ka_task = None

        if logout and not self._lock.locked():
            await self._logout_live_socket()

        # Force close at socket/transport level
        self._force_close_socket()

        # Clean up writer/reader references
        if self.writer:
            try:
                self.writer.close()
            except Exception:
                pass

        self.reader = None
        self.writer = None
        self._transport = None

        # Small delay to let kernel clean up
        await asyncio.sleep(0.1)

    async def disconnect(self):
        await self._cleanup_connection()

    async def graceful_close(self):
        """Выйти из config-режима и разлогиниться перед закрытием сокета, чтобы OLT
        освободил VTY-линию (иначе после сбойной записи слот занят до таймаута OLT)."""
        got = False
        try:
            # не писать в сокет параллельно с keepalive/send
            await asyncio.wait_for(self._lock.acquire(), 2.0)
            got = True
        except asyncio.TimeoutError:
            pass
        try:
            await self._logout_live_socket()
        finally:
            if got:
                self._lock.release()
        await self._cleanup_connection(logout=False)

    async def soft_exit(self, shell_prompt: str):
        """OLT отверг команду, соединение живо: выйти из config-режима, не рвя сессию."""
        ok = got = False
        exit_cmd = 'return' if shell_prompt == '>' else 'end'
        try:
            await asyncio.wait_for(self._lock.acquire(), 2.0)
            got = True
            if not (self.connected and self.writer and self._is_socket_alive()):
                raise ConnectionError('socket dead')
            self._w(exit_cmd + '\r\n')             # без send(): никаких реконнектов/ретраев
            await asyncio.wait_for(self.writer.drain(), 1.0)
            await self._read_until(shell_prompt, 3)
            self._last_used = _monotime.monotonic()
            ok = True
        except Exception as e:
            log.debug(f'OLT {self.host}[{self.index}] soft_exit failed: {e!r}')
        finally:
            if got:
                self._lock.release()
        if not ok:      # выход не подтверждён (таймаут, обрыв) — закрыть как раньше
            await self.graceful_close()

    async def reconnect(self):
        async with self._reconnect_lock:
            if self._retired:
                return False
            if self.connected and self._is_socket_alive():
                return True
            if not self.connected and self.writer is not None:
                await self._cleanup_connection(logout=False)
            if host_is_down(self.host):
                return False

            import traceback as _tb
            caller = ' | '.join(
                f'{f.filename.split("/")[-1]}:{f.lineno} {f.name}'
                for f in _tb.extract_stack()[-5:-2]
            )
            log.info(f'OLT {self.host}[{self.index}] RECONNECT via: {caller}')

            # Always clean up first, even if it takes time
            await self._cleanup_connection()

            for i in range(2):
                try:
                    if await self.connect():
                        if not self._ka_task or self._ka_task.done():
                            self._ka_task = asyncio.create_task(self._keepalive())
                        return True
                except ConnectionRefusedError:
                    log.warning(f'OLT {self.host}[{self.index}] connection refused — giving up')
                    _mark_down(self.host, 'соединение отклонено (TCP/23)')
                    return False
                except Exception as e:
                    log.warning(f'OLT {self.host}[{self.index}] connect attempt {i+1} failed: {e}')
                if self._unreachable or host_is_down(self.host):
                    return False   # хост лежит — ретраи бессмысленны
                await asyncio.sleep(1)

            log.warning(f'OLT {self.host}[{self.index}] all reconnect attempts failed')
            _mark_down(self.host, 'не удалось войти по telnet', tcp=False)
            return False

    def _w(self, s: str) -> None:
        """Write string as bytes (binary telnet mode)."""
        self.writer.write(s.encode())

    async def send(self, cmd, prompt, timeout, _retry=False, *, checked=False):
        assert_safe_cmd(cmd)
        if checked and (not self.connected or not self._is_socket_alive() or self.reader.at_eof()):
            raise ConnectionError('Соединение с OLT потеряно во время записи')
        # Pre-check: validate socket health
        if self.connected and not self._is_socket_alive():
            log.warning(f'OLT {self.host}[{self.index}] socket dead before send')
            self.connected = False
            self._force_close_socket()

        if not self.connected:
            if not await self.reconnect():
                return _unreachable_msg(self.host, host_is_down(self.host) or 'не удалось подключиться')
            await asyncio.sleep(0.3)

        if self.reader and self.reader.at_eof():
            log.warning(f'OLT {self.host}[{self.index}] reader at EOF before send')
            self.connected = False
            self._force_close_socket()
            if not await self.reconnect():
                return _unreachable_msg(self.host, host_is_down(self.host) or 'не удалось подключиться')

        _err = None
        async with self._lock:
            try:
                if not self._is_socket_alive():
                    raise ConnectionError("Socket dead after acquiring lock")

                # Drain
                try:
                    while True:
                        chunk = await asyncio.wait_for(self.reader.read(4096), 0.2)
                        if not chunk:
                            break
                except asyncio.TimeoutError:
                    pass

                self._w(cmd + '\r\n')
                await self.writer.drain()
                raw = await self._read_until(prompt, timeout)
                s = re.sub(r'\x1b\[[0-9; ]*[A-Za-z]', '', raw)
                s = re.sub(r'\r', '', s)
                lines = s.split('\n')
                cmd_norm = cmd.strip().lower()
                if checked:
                    # Strip only the echoed command; an error line may quote the command.
                    if lines and (lines[0].strip().lower() == cmd_norm or
                                  lines[0].strip().lower().endswith(('#' + cmd_norm, '>' + cmd_norm))):
                        lines.pop(0)
                else:
                    while lines and cmd_norm in lines[0].lower():
                        lines.pop(0)
                while lines and lines[-1].strip().endswith(prompt):
                    lines.pop()
                result = '\n'.join(lines).strip()
                self._last_used = _monotime.monotonic()
                self._ka_ping_fails = 0

                if any(w in cmd.lower() for w in ('write', 'save', 'commit')):
                    try:
                        await asyncio.sleep(0.5)
                        tail = bytearray()
                        while True:
                            extra = await asyncio.wait_for(self.reader.read(4096), 2.0)
                            if not extra:
                                break
                            if checked:
                                tail.extend(extra)
                    except asyncio.TimeoutError:
                        pass
                    if checked and tail:
                        result += '\n' + tail.decode('utf-8', errors='replace')

                self._last_ok = _monotime.time()
                self._last_error = None
                return result
            except asyncio.TimeoutError:
                # хвост вывода может прийти позже и испортить следующую команду -> чистый реконнект
                self.connected = False
                self._force_close_socket()
                if checked:
                    raise TimeoutError('OLT не подтвердил запись; проверьте состояние порта')
                return ''
            except Exception as e:
                log.warning(f'OLT {self.host}[{self.index}] send error on {cmd!r}: {e}')
                self.connected = False
                self._force_close_socket()
                if checked:
                    raise ConnectionError('Связь с OLT прервана; проверьте состояние порта') from e
                _err = e
        # retry ВНЕ lock: рекурсивный send внутри lock вешал сессию навсегда
        if not _retry and await self.reconnect():
            return await self.send(cmd, prompt, timeout, True)
        return f"ERROR: {_err}"

    async def start(self):
        await self.connect()
        self._ka_task = asyncio.create_task(self._keepalive())

    async def stop(self):
        self._retired = True
        if self._ka_task:
            self._ka_task.cancel()
            await asyncio.gather(self._ka_task, return_exceptions=True)
            self._ka_task = None
        async with self._reconnect_lock:
            await self.disconnect()

    async def _keepalive(self):
        while not self._retired:
            try:
                await self._keepalive_loop()
            except asyncio.CancelledError:
                return
            except Exception as e:
                log.warning(f'OLT {self.host}[{self.index}] keepalive task crashed: {e!r} — restarting in 5s')
                self.connected = False
                await asyncio.sleep(5)

    async def _handle_ka_failure(self, log_reason: str, err_text: str) -> None:
        self.connected = False
        self._last_error = err_text[:200]
        if log_reason == 'ping timeout':
            self._ka_ping_fails += 1
            if self._ka_ping_fails == 2:
                log.warning(f'OLT {self.host}[{self.index}] keepalive ping keeps timing out — '
                            f'backing off ping interval to avoid VTY churn')
        if _keepalive_reconnect_enabled():
            log.info(f'OLT {self.host}[{self.index}] keepalive {log_reason} — reconnecting')
            if not await self.reconnect():
                self._ka_retry_at = _monotime.monotonic() + min(120.0, 20.0 * max(1, self._fail_count))
        else:
            log.info(f'OLT {self.host}[{self.index}] keepalive {log_reason} — closing (auto-reconnect disabled)')
            await self._cleanup_connection()

    async def _ka_ping(self) -> bool:
        """Send CR+LF keepalive ping; tolerate a single slow stall before dropping."""
        for attempt in range(2):
            # Telnet NVT (RFC 854) requires CR+LF or CR+NUL; bare CR can be ignored/buffered by OLTs.
            self.writer.write(b'\r\n')
            await self.writer.drain()
            try:
                chunk = await asyncio.wait_for(self.reader.read(256), 5.0)
            except asyncio.TimeoutError:
                if attempt == 0:
                    log.debug(f'OLT {self.host}[{self.index}] keepalive ping slow (>5s), retrying once')
                    continue
                await self._handle_ka_failure('ping timeout', 'keepalive: таймаут ответа (>10с)')
                return False
            if not chunk:
                await self._handle_ka_failure('EOF', 'keepalive: соединение закрыто OLT (EOF)')
                return False
            try:
                while True:
                    extra = await asyncio.wait_for(self.reader.read(256), 0.1)
                    if not extra:
                        await self._handle_ka_failure('EOF', 'keepalive: соединение закрыто OLT (EOF)')
                        return False
            except asyncio.TimeoutError:
                pass
            return True
        return False

    async def _keepalive_loop(self):
        try:
            while True:
                await asyncio.sleep(20)
                if self.batch_lock.locked():
                    continue
                async with self.batch_lock:
                    if not self.connected or not self.writer:
                        now_m = _monotime.monotonic()
                        if self.writer is not None and not self._lock.locked():
                            log.info(f'OLT {self.host}[{self.index}] keepalive: stale socket, closing')
                            await self._cleanup_connection(logout=False)
                        if (not self.connected and not self._lock.locked()
                                and _keepalive_reconnect_enabled()
                                and not host_is_down(self.host)
                                and now_m >= self._ka_retry_at):
                            log.info(f'OLT {self.host}[{self.index}] keepalive: dead, auto-reconnecting...')
                            if not await self.reconnect():
                                self._ka_retry_at = _monotime.monotonic() + min(120.0, 20.0 * max(1, self._fail_count))
                        continue
                    if self._lock.locked():
                        continue
                    idle    = _monotime.monotonic() - self._last_used
                    ka_idle = _monotime.monotonic() - self._last_ka
                    ping_interval = 45 * min(8, 2 ** self._ka_ping_fails)
                    if idle < ping_interval and ka_idle < 25 * 60:
                        continue

                    if not self._is_socket_alive():
                        await self._handle_ka_failure('socket dead', 'keepalive: сокет закрыт')
                        continue

                    try:
                        log.debug(f'OLT {self.host}[{self.index}] keepalive ping (idle={idle:.0f}s)')
                        if await self._ka_ping():
                            now_m = _monotime.monotonic()
                            self._last_used = now_m
                            self._last_ka   = now_m
                            self._ka_ping_fails = 0
                    except asyncio.TimeoutError:
                        await self._handle_ka_failure('write timeout', 'keepalive: таймаут записи')
                    except (OSError, ConnectionResetError, ConnectionAbortedError, BrokenPipeError) as e:
                        await self._handle_ka_failure(f'TCP error: {e}', f'keepalive TCP: {e}')
                    except Exception as e:
                        await self._handle_ka_failure(f'error: {e}', f'keepalive: {e}')
        except asyncio.CancelledError:
            raise


class OltPool:
    def __init__(self, host: str, user: str, pw: str,
                 username_prompt: str, password_prompt: str,
                 shell_prompt: str, term_cmd: str):
        self.host = host
        size = _get_olt_pool_size(host)
        self.sessions: list[OltSession] = [
            OltSession(host, user, pw, username_prompt, password_prompt,
                       shell_prompt, term_cmd, i)
            for i in range(size)
        ]
        self._sem = asyncio.Semaphore(size)
        self._closed = False
        self.waiting = 0

    async def start(self) -> None:
        for s in self.sessions:
            await s.start()
            await asyncio.sleep(1)
        log.info(f'OLT pool {self.host} started ({len(self.sessions)} sessions)')

    async def stop(self) -> None:
        self._closed = True
        async def stop_one(s):
            async with s.batch_lock:
                await s.stop()
        await asyncio.gather(*[stop_one(s) for s in self.sessions])

    async def run_commands(self, commands: list, shell_prompt: str,
                           timeout: float = 30, *, checked: bool = False) -> list[str]:
        reason = host_is_down(self.host)
        if reason:
            return [_unreachable_msg(self.host, reason)] * len(commands)
        self.waiting += 1
        try:
            await self._sem.acquire()
        finally:
            self.waiting -= 1
        try:
            if self._closed:
                raise ConnectionError('OLT pool reset; retry operation')
            free = [s for s in self.sessions if not s.batch_lock.locked()]
            sess = next((s for s in free if s.connected), (free or self.sessions)[0])
            async with sess.batch_lock:
                if self._closed:
                    raise ConnectionError('OLT pool reset; retry operation')
                try:
                    return await self._run_batch(sess, commands, shell_prompt, timeout, checked)
                except (Exception, asyncio.CancelledError) as e:
                    if checked:
                        # The CLI may still be inside a configuration submode.
                        if isinstance(e, OltOutputError):
                            await sess.soft_exit(shell_prompt)   # сессия жива — только выйти из режима
                        else:
                            await sess.graceful_close()          # таймаут/обрыв — закрыть
                    raise
        finally:
            self._sem.release()

    async def _run_batch(self, sess, commands, shell_prompt, timeout, checked):
        if not sess.connected:
            if not await sess.reconnect():
                return [_unreachable_msg(self.host, host_is_down(self.host) or 'не удалось подключиться')] * len(commands)

        results = []
        for item in commands:
            cmd, prompt = (item[0], item[1]) if isinstance(item, tuple) \
                          else (item, shell_prompt)
            _t0 = _monotime.monotonic()
            result = await sess.send(cmd, prompt, timeout, checked=checked)
            _dt = _monotime.monotonic() - _t0
            if _dt > 2.0:       # видно, какая команда тормозит (регистрация, write и т.п.)
                log.info(f'OLT {self.host} slow cmd {cmd[:80]!r}: {_dt:.1f}s')
            if checked:
                check_write_reply(result)
            results.append(result)
            # If send returned an error, session is already dead — stop
            # sending further commands into the broken session instead of
            # accumulating garbage results.
            if isinstance(result, str) and result.startswith('ERROR:'):
                pad = len(commands) - len(results)
                if pad:
                    results.extend([result] * pad)
                break
            if len(commands) > 1:
                await asyncio.sleep(0.05)
        return results


# ─── CONNECTION MANAGER ──────────────────────────────────────────────────────

class ConnectionManager:
    _c620_logged: set = set()
    def __init__(self, socketio=None):
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(
            target=self._run_loop, daemon=True, name='cm-loop')
        self._thread.start()
        self._bras: dict[str, BrasClient] = {}
        self._olt_pools: dict[str, OltPool] = {}
        self._pool_locks: dict[str, asyncio.Lock] = {}
        self._rogue: dict = {}
        self._rogue_lock = threading.Lock()
        self._rogue_timer: threading.Timer | None = None
        self._sio = socketio
        self._write_locks: dict[str, threading.Lock] = {}
        self._write_locks_lock = threading.Lock()
        self._oxidized_timer: threading.Timer | None = None
        self._oxidized_timer_lock = threading.Lock()
        self._health: dict = {}          # host -> {dead, fails, reason, since, checked}
        self._health_started = False
        self._restoring = set()
        self._reset_states = {}

    def _get_write_lock(self, host: str) -> threading.Lock:
        with self._write_locks_lock:
            if host not in self._write_locks:
                self._write_locks[host] = threading.Lock()
            return self._write_locks[host]

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _submit(self, coro, timeout: float = 120):
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            return fut.result(timeout)
        except Exception:
            fut.cancel()
            raise

    def _submit_bg(self, coro) -> None:
        async def _safe():
            try:
                await coro
            except Exception as e:
                log.warning(f'Background task error: {e}')
        asyncio.run_coroutine_threadsafe(_safe(), self._loop)

    # ── BRAS ─────────────────────────────────────────────────────────────────

    async def _init_bras_async(self, cfgs: list) -> dict:
        for c in self._bras.values():
            await c.disconnect()
        self._bras.clear()
        clients, names = [], []
        for cfg in cfgs:
            if not cfg.get('host'):
                continue
            client = BrasClient(cfg['host'], cfg['username'], cfg['password'], cfg['name'])
            self._bras[cfg['name']] = client
            clients.append(client.connect())
            names.append(cfg['name'])
        results = await asyncio.gather(*clients, return_exceptions=True) if clients else []
        return {n: bool(r) for n, r in zip(names, results)}

    def init_bras(self, cfgs: list) -> dict:
        return self._submit(self._init_bras_async(cfgs))

    def bras_status(self) -> dict:
        return {n: c.connected for n, c in self._bras.items()}

    async def _monitor_async(self, olts: list, bras: list, probe: bool) -> dict:
        now_m = _monotime.monotonic()
        now_w = _monotime.time()

        def _age(ts_m):
            return int(now_m - ts_m) if ts_m else None

        def _sess(x, kind):
            d = {'connected': bool(x.connected),
                 'idle_s': _age(x._last_used),
                 'last_ok_s': int(now_w - x._last_ok) if x._last_ok else None,
                 'error': x._last_error,
                 'fails': x._fail_count}
            if kind == 'olt':
                d['busy'] = x.batch_lock.locked()
                d['retry_s'] = max(0, int(x._ka_retry_at - now_m)) if x._ka_retry_at else None
            return d

        async def _tcp(host):
            return await self._health_probe(host) if probe else None

        o_res = await asyncio.gather(*[_tcp(o['host']) for o in olts]) if olts else []
        b_res = await asyncio.gather(*[_tcp(b['host']) for b in bras]) if bras else []
        out_o, out_b = [], []
        for o, tcp in zip(olts, o_res):
            pool = self._olt_pools.get(o['host'])
            out_o.append({
                'name': o.get('name'), 'host': o['host'], 'vendor': o.get('vendor', 'zte'),
                'pool': [_sess(x, 'olt') for x in pool.sessions] if pool else [],
                'pool_started': pool is not None,
                'configured_sessions': _get_olt_pool_size(o['host']),
                'waiting': pool.waiting if pool else 0,
                'reset': self._reset_states.get(o['host']),
                'down_reason': host_is_down(o['host']),
                'health': self._health_view(o['host']),
                'tcp_error': tcp, 'probed': probe})
        for b, tcp in zip(bras, b_res):
            c = self._bras.get(b.get('name'))
            out_b.append({
                'name': b.get('name'), 'host': b.get('host'),
                'client': _sess(c, 'bras') if c else None,
                'health': self._health_view(b.get('host')),
                'tcp_error': tcp, 'probed': probe})
        return {'olts': out_o, 'bras': out_b, 'ts': now_w}

    def _health_view(self, host):
        h = self._health.get(host)
        if not h:
            return None
        return {'dead': h['dead'], 'fails': h['fails'], 'reason': h['reason'],
                'dead_s': int(_monotime.time() - h['since']) if h['since'] else None,
                'checked_s': int(_monotime.time() - h['checked']) if h['checked'] else None}

    def monitor_snapshot(self, olts: list, bras: list, probe: bool = False) -> dict:
        return self._submit(self._monitor_async(olts, bras, probe), timeout=30)

    async def _bras_search_async(self, query: str) -> tuple[list, list]:
        from parsers import parse_bras_sessions
        is_mac_q = bool(re.fullmatch(
            r'([0-9a-fA-F]{4}\.){2}[0-9a-fA-F]{4}'
            r'|([0-9a-fA-F]{2}[:-]){5}[0-9a-fA-F]{2}'
            r'|[0-9a-fA-F]{12}', query.strip()))
        if is_mac_q:
            c = re.sub(r'[-:.]', '', query).lower()
            mac = f'{c[:4]}.{c[4:8]}.{c[8:12]}'
            cmd = f'sh subscriber session filter mac-address {mac} d int'
        else:
            cmd = f'sh subscriber session filter username {query} d int'

        async def _one(c: 'BrasClient'):
            # Dead BRAS must not stall the whole search: one quick connect attempt,
            # no 3x reconnect with sleeps (that was 60s+).
            if not c.connected:
                await c.disconnect()
                if not await asyncio.wait_for(c.connect(), 25):
                    return None
            return await asyncio.wait_for(c.send(cmd, 30), 40)

        tasks = [(n, _one(c)) for n, c in self._bras.items()]
        outs  = await asyncio.gather(*[t for _, t in tasks], return_exceptions=True)
        sessions, errors = [], []
        for (name, _), out in zip(tasks, outs):
            if isinstance(out, Exception) or out is None:
                errors.append(f'{name}: нет ответа')
                continue
            for s in parse_bras_sessions(out):
                s['bras'] = name
                sessions.append(s)
        return sessions, errors

    def bras_search(self, query: str) -> tuple[list, list]:
        return self._submit(self._bras_search_async(query), timeout=60)

    def bras_cmd(self, name: str, cmd: str, timeout: float = 60) -> str | None:
        client = self._bras.get(name)
        if not client:
            raise ValueError(f'BRAS {name!r} not found')
        return self._submit(client.send(cmd, timeout))

    async def _bras_clear_all_async(self, sessions: list) -> tuple[int, int]:
        by_bras: dict[str, list] = {}
        for s in sessions:
            by_bras.setdefault(s['bras'], []).append(s)
        ok = fail = 0

        async def serial(c: BrasClient, sl: list):
            nonlocal ok, fail
            for s in sl:
                out = await c.send(
                    f"clear subscriber session identifier interface {s['interface']}", 30)
                if out is not None:
                    ok += 1
                else:
                    fail += 1
                await asyncio.sleep(0.2)

        tasks = []
        for bras_name, sl in by_bras.items():
            client = self._bras.get(bras_name)
            if not client:
                fail += len(sl)
                continue
            tasks.append(serial(client, sl))
        await asyncio.gather(*tasks, return_exceptions=True)
        return ok, fail

    def bras_clear_all(self, sessions: list) -> tuple[int, int]:
        return self._submit(self._bras_clear_all_async(sessions), timeout=120)

    # ── OLT POOL management ───────────────────────────────────────────────────

    async def _ensure_pool(self, host: str, user: str, pw: str,
                            username_prompt: str, password_prompt: str,
                            shell_prompt: str, term_cmd: str) -> OltPool:
        lock = self._pool_locks.get(host)
        if lock is None:
            lock = self._pool_locks[host] = asyncio.Lock()
        async with lock:
            if host in self._olt_pools:
                return self._olt_pools[host]
            reason = host_is_down(host)
            if reason:
                raise OltUnreachable(f'OLT {host} недоступна: {reason}')
            pool = OltPool(host, user, pw, username_prompt, password_prompt,
                           shell_prompt, term_cmd)
            try:
                await pool.start()
            except (Exception, asyncio.CancelledError):
                await pool.stop()
                raise
            self._olt_pools[host] = pool
            return pool

    def warmup_olts(self, cfgs: list, concurrency: int = 5) -> None:
        """Open OLT pools in background (after worker start/reload) so the first
        user request doesn't pay the Telnet connect+login cost."""
        async def _one(sem, c):
            async with sem:
                try:
                    term = 'scroll 512' if c['prompt'] == '>' else 'terminal length 0'
                    await self._ensure_pool(c['host'], c['username'], c['password'],
                                            c['username_prompt'], c['password_prompt'],
                                            c['prompt'], term)
                except Exception as e:
                    log.warning(f"warmup {c.get('host')}: {e!r}")

        async def _all():
            sem = asyncio.Semaphore(concurrency)
            await asyncio.gather(*[_one(sem, c) for c in cfgs])
            log.info(f'OLT pools warmed up: {len(cfgs)} host(s)')
        self._submit_bg(_all())

    # ── Фоновая проверка доступности (heartbeat) ──────────────────────────
    HEALTH_INTERVAL = 10.0   # сек между проверками
    HEALTH_FAILS    = 2      # неудач подряд до статуса dead

    def start_health(self, get_targets) -> None:
        """get_targets() -> [{'kind':'olt'|'bras','name':..,'host':..}] (вызывается каждый цикл)."""
        if self._health_started:
            return
        self._health_started = True
        self._submit_bg(self._health_loop(get_targets))

    async def _health_loop(self, get_targets) -> None:
        await asyncio.sleep(3)
        while True:
            try:
                targets = await self._loop.run_in_executor(None, get_targets)
                hosts = {}
                for t in targets:
                    if t.get('host'):
                        hosts.setdefault(t['host'], []).append(t)   # OLT и BRAS на одном IP — оба
                if hosts:
                    res = await asyncio.gather(*[self._health_probe(h) for h in hosts])
                    for (h, ts), r in zip(hosts.items(), res):
                        if r is not False:
                            await self._health_apply(h, ts, r)
                for h in [x for x in self._health if x not in hosts]:
                    self._health.pop(h, None)
                    _mark_up(h)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning(f'health loop error: {e!r}')
            await asyncio.sleep(self.HEALTH_INTERVAL)

    async def _health_probe(self, host):
        pool = self._olt_pools.get(host)
        if pool and not pool._closed and any(
                x.connected and x._is_socket_alive() and x.reader is not None
                and not x.reader.at_eof() for x in pool.sessions):
            return None
        # Do not open a probe socket while login or pool replacement is in progress.
        lock = self._pool_locks.get(host)
        if lock and lock.locked():
            return False  # unknown: login/reset in progress
        return await _probe_tcp(host)

    def _health_alert(self, text: str) -> None:
        """Серверное уведомление (Telegram/webhook из настроек аварий) — не зависит от открытой вкладки."""
        def _s():
            try:
                from incidents import _send, cfg
                if not int(cfg().get('notify_health') or 0):
                    return
                _send(text)
            except Exception as e:
                log.debug(f'health alert: {e!r}')
        try:
            self._loop.run_in_executor(None, _s)
        except Exception:
            pass

    async def _health_apply(self, host: str, ts: list, err) -> None:
        h = self._health.setdefault(host, {'dead': False, 'fails': 0, 'reason': None,
                                           'since': None, 'checked': 0.0})
        h['checked'] = _monotime.time()
        label = ' + '.join(f"{x.get('kind', 'olt')} {x.get('name') or host}" for x in ts)
        if err is None:
            if h['dead']:
                _dur = int(_monotime.time() - (h['since'] or _monotime.time()))
                log.warning(f'HEALTH {label} ({host}) RECOVERED after {_dur}s')
                self._health_alert(f'🟢 {label} ({host}) восстановлен, простой {_dur} с')
            h.update(dead=False, fails=0, reason=None, since=None)
            _mark_up(host)
            if host not in self._olt_pools and any(x.get("kind") == "olt" for x in ts):
                self._schedule_restore(host)
            return
        h['fails'] += 1
        h['reason'] = err
        if h['fails'] < self.HEALTH_FAILS:
            return
        # dead: быстрые отказы на все операции + разрыв зависших сессий
        _down_hosts[host] = (_monotime.monotonic() + self.HEALTH_INTERVAL * 3, f'dead: {err}', True)
        if not h['dead']:
            h.update(dead=True, since=_monotime.time())
            log.warning(f'HEALTH {label} ({host}) DEAD: {err}')
            self._health_alert(f'🔴 {label} ({host}) недоступен: {err}')
            for x in ts:
                try:
                    if x.get('kind') == 'bras':
                        c = self._bras.get(x.get('name'))
                        if c and c.connected:
                            await asyncio.wait_for(c.disconnect(), 5)
                    else:
                        await self._close_pool_async(host)
                except Exception as e:
                    log.debug(f'HEALTH drop sessions {host}: {e!r}')

    def _schedule_restore(self, host):
        if host in self._restoring:
            return
        self._restoring.add(host)
        async def restore():
            try:
                from db import load_settings
                from olt_driver import get_olt_config
                row = next((o for o in load_settings().get('olts', []) if o.get('host') == host), None)
                if row and not host_is_down(host):
                    c = get_olt_config(row['name'])
                    await self._ensure_pool(host, c['username'], c['password'],
                                            c['username_prompt'], c['password_prompt'], c['prompt'],
                                            'scroll 512' if c['prompt'] == '>' else 'terminal length 0')
            finally:
                self._restoring.discard(host)
        self._submit_bg(restore())

    def reset_olt_pool(self, host: str, *, restore=False) -> None:
        async def _reset():
            if self._reset_states.get(host) in ('closing', 'connecting'):
                return
            self._reset_states[host] = 'closing'
            try:
                await self._close_pool_async(host)
                if restore:
                    self._reset_states[host] = 'connecting'
                    from db import load_settings
                    from olt_driver import get_olt_config
                    row = next((o for o in load_settings().get('olts', []) if o.get('host') == host), None)
                    if row is None:
                        raise ValueError('OLT removed')
                    err = await self._health_probe(host)
                    if err:
                        raise OltUnreachable(err)
                    _mark_up(host)
                    c = get_olt_config(row['name'])
                    pool = await self._ensure_pool(host, c['username'], c['password'],
                        c['username_prompt'], c['password_prompt'], c['prompt'],
                        'scroll 512' if c['prompt'] == '>' else 'terminal length 0')
                    self._reset_states[host] = 'ready' if all(x.connected for x in pool.sessions) else 'partial'
                else:
                    self._reset_states[host] = 'closed'
            except Exception:
                self._reset_states[host] = 'error'
                raise
        self._submit_bg(_reset())

    async def _olt_run_async(self, host: str, user: str, pw: str,
                              commands: list, timeout: float = 30,
                              username_prompt: str = 'Username:',
                              password_prompt: str = 'Password:',
                              shell_prompt: str = '#', *, checked: bool = False) -> list[str]:
        term_cmd = 'scroll 512' if shell_prompt == '>' \
                   else 'terminal length 0'
        pool = await self._ensure_pool(
            host, user, pw, username_prompt, password_prompt, shell_prompt, term_cmd)
        # ZTE C620 uses gpon_onu-X/X/X:Y — app works in C320 form (gpon-onu_X/X/X:Y)
        from olt_driver import (host_is_c620, host_vendor_community,
                                iface_to_c620, iface_to_c320)
        c620 = host_is_c620(host)
        if not c620 and shell_prompt != '>':
            # Vendor 'zte' set in settings but the box is C600/C620 (gpon_onu- naming)?
            # Cached sysObjectID check (1 SNMP GET per host per hour).
            vendor, community = host_vendor_community(host)
            if vendor == 'zte' and community:
                try:
                    from snmp import detect_cli_c6xx
                    c620 = await detect_cli_c6xx(host, community, 2.0)
                    if c620:
                        log.info(f'OLT {host}: C600/C620 detected by sysObjectID '
                                 f'(vendor=zte in settings) — using gpon_onu- names')
                except Exception as e:
                    log.debug(f'platform detect {host}: {e!r}')
        if c620:
            commands = [iface_to_c620(c) if isinstance(c, str)
                        else (iface_to_c620(c[0]),) + tuple(c[1:]) if isinstance(c, (tuple, list)) and c
                        else c
                        for c in commands]
        if host not in self._c620_logged:      # once per host/process → visible in journal
            self._c620_logged.add(host)
            log.warning(f'OLT {host}: interface naming = '
                        f'{"C620 (gpon_onu-)" if c620 else "C320 (gpon-onu_)"}; '
                        f'first command sent: {commands[0] if commands else None!r}')
        if c620:
            pass
        elif shell_prompt != '>':
            # C320 & co: accept C620-style names too → gpon-onu_X/X/X:Y
            commands = [iface_to_c320(c) if isinstance(c, str)
                        else (iface_to_c320(c[0]),) + tuple(c[1:]) if isinstance(c, (tuple, list)) and c
                        else c
                        for c in commands]
        res = await pool.run_commands(commands, shell_prompt, timeout, checked=checked)
        if c620:
            res = [iface_to_c320(r) if isinstance(r, str) else r for r in res]
        if res and all(isinstance(r, str) and r.startswith('ERROR: OLT ') and 'недоступна' in r
                       for r in res):
            raise OltUnreachable(res[0][len('ERROR: '):])
        return res

    def olt_run(self, host: str, user: str, pw: str,
                commands: list, timeout: float = 30,
                username_prompt: str = 'Username:',
                password_prompt: str = 'Password:',
                shell_prompt: str = '#', *, checked: bool = False) -> list[str]:
        for c in commands:          # до подключения: ни одна команда не должна нести CR/LF/NUL
            assert_safe_cmd(c)
        total_t = timeout * max(len(commands), 1) + 30
        return self._submit(
            self._olt_run_async(host, user, pw, commands, timeout,
                                username_prompt, password_prompt, shell_prompt, checked=checked),
            timeout=total_t,
        )

    def olt_run_write(self, host: str, user: str, pw: str,
                      commands: list, timeout: float = 30,
                      username_prompt: str = 'Username:',
                      password_prompt: str = 'Password:',
                      shell_prompt: str = '#', *, checked: bool = False) -> list[str]:
        lock = self._get_write_lock(host)
        if not lock.acquire(timeout=120):
            raise TimeoutError(f'OLT {host} заблокирован другой операцией записи (timeout 120s)')
        try:
            log.info(f'OLT {host} write lock acquired')
            return self.olt_run(host, user, pw, commands, timeout,
                                username_prompt, password_prompt, shell_prompt, checked=checked)
        finally:
            lock.release()
            log.info(f'OLT {host} write lock released')

    async def _close_pool_async(self, host: str) -> None:
        async with self._pool_locks.setdefault(host, asyncio.Lock()):
            pool = self._olt_pools.get(host)
            if pool:
                await pool.stop()
                self._olt_pools.pop(host, None)
                log.info(f'OLT pool {host} closed')

    def close_olt_pool(self, host: str) -> None:
        self._submit_bg(self._close_pool_async(host))

    def close_removed_olt_pools(self, current_hosts: list[str]) -> None:
        for host in list(self._olt_pools.keys()):
            if host not in current_hosts:
                self._submit_bg(self._close_pool_async(host))
                log.info(f'OLT pool {host} removed (not in settings)')

    def warm_olt_pool(self, olt_cfgs: list) -> None:
        async def _warm():
            for i, cfg in enumerate(olt_cfgs):
                if i > 0:
                    await asyncio.sleep(0.5)
                try:
                    term = 'scroll 512' if cfg['prompt'] == '>' else 'terminal length 0'
                    await self._ensure_pool(
                        cfg['host'], cfg['username'], cfg['password'],
                        cfg['username_prompt'], cfg['password_prompt'],
                        cfg['prompt'], term)
                except Exception as e:
                    log.warning(f'warm_olt_pool {cfg["host"]}: {e}')
        self._submit_bg(_warm())

    # ── Rogue ONU ─────────────────────────────────────────────────────────────

    async def _rogue_one_async(self, olt: dict, creds: dict) -> None:
        try:
            outs = await self._olt_run_async(
                olt['host'], creds['username'], creds['password'],
                ['sh pon rogue-onu'], 60)
            rogues = []
            for line in (outs[0] if outs else '').splitlines():
                m = re.search(r'(gpon-olt_\S+)\s+(\d+)\s+(\S+)', line)
                if m:
                    rogues.append({'port': m.group(1), 'id': m.group(2), 'sn': m.group(3)})
            with self._rogue_lock:
                self._rogue[olt['name']] = {
                    'rogues': rogues,
                    'checked_at': utcnow().isoformat(),
                }
        except Exception as e:
            with self._rogue_lock:
                self._rogue[olt['name']] = {'rogues': [], 'error': str(e)}

    async def _rogue_all_async(self, olts: list, creds: dict) -> None:
        await asyncio.gather(
            *[self._rogue_one_async(o, creds) for o in olts],
            return_exceptions=True)
        if self._sio:
            raw = self.get_rogue()
            checked = {k: v for k, v in raw.items() if 'checked_at' in v or 'error' in v}
            sorted_r = dict(sorted(checked.items(), key=lambda x: (-len(x[1].get('rogues',[])), x[0])))
            total = sum(len(v.get('rogues',[])) for v in sorted_r.values())
            self._sio.emit('rogue_update', {'results': sorted_r, 'total': total}, to='operators')

    def check_rogue(self, olts: list, creds: dict) -> None:
        self._submit_bg(self._rogue_all_async(olts, creds))

    async def _rogue_tasks_async(self, olt_tasks: list) -> None:
        async def one(t: dict):
            try:
                outs = await self._olt_run_async(
                    t['host'], t['username'], t['password'],
                    [(t['rogue_cmd'], t['prompt'])], 60,
                    username_prompt=t['username_prompt'],
                    password_prompt=t['password_prompt'],
                    shell_prompt=t['prompt'])
                rogues = []
                for line in (outs[0] if outs else '').splitlines():
                    m = re.search(r'(gpon-olt_\S+)\s+(\d+)\s+(\S+)', line)
                    if m:
                        rogues.append({'port': m.group(1), 'id': m.group(2), 'sn': m.group(3)})
                with self._rogue_lock:
                    self._rogue[t['name']] = {
                        'rogues': rogues,
                        'checked_at': utcnow().isoformat(),
                    }
            except Exception as e:
                with self._rogue_lock:
                    self._rogue[t['name']] = {'rogues': [], 'error': str(e)}

        await asyncio.gather(*[one(t) for t in olt_tasks], return_exceptions=True)
        if self._sio:
            raw = self.get_rogue()
            checked = {k: v for k, v in raw.items() if 'checked_at' in v or 'error' in v}
            sorted_r = dict(sorted(checked.items(), key=lambda x: (-len(x[1].get('rogues',[])), x[0])))
            total = sum(len(v.get('rogues',[])) for v in sorted_r.values())
            self._sio.emit('rogue_update', {'results': sorted_r, 'total': total}, to='operators')

    def check_rogue_tasks(self, olt_tasks: list) -> None:
        self._submit_bg(self._rogue_tasks_async(olt_tasks))

    async def _uncfg_tasks_async(self, olt_tasks: list) -> None:
        async def one(t: dict):
            community = t.get('community', '')
            vendor    = t.get('vendor', 'zte')
            onus      = []
            source    = 'snmp'

            from parsers import resolve_onu_type, parse_uncfg_onus
            from db import load_settings as _ls
            model_map = _ls().get('onu_model_map', [])

            try:
                rows = []
                snmp_ok = False        # SNMP answered without an error (even if the list is empty)
                if community and vendor in ('zte', 'zte_c620'):
                    from snmp import get_uncfg_onus_snmp
                    try:
                        rows = await get_uncfg_onus_snmp(t['host'], community, timeout=15.0)
                        snmp_ok = True
                    except Exception as snmp_err:
                        log.warning(f'uncfg SNMP failed for {t["name"]}, falling back to telnet: {snmp_err}')
                        rows = []

                # Successful empty SNMP answer is trusted for ZTE (no Telnet session).
                # Fall back to Telnet only when SNMP was unavailable or failed.
                if not rows and not snmp_ok and t.get('uncfg_cmd'):
                    source = 'telnet'
                    outs = await self._olt_run_async(
                        t['host'], t['username'], t['password'],
                        [(t['uncfg_cmd'], t['prompt'])], 30,
                        username_prompt=t['username_prompt'],
                        password_prompt=t['password_prompt'],
                        shell_prompt=t['prompt'])
                    tel = parse_uncfg_onus(outs[0] if outs else '')
                    rows = [{'sn': o.get('sn', ''),
                             'pon_port': re.sub(r'^gpon[-_]olt[-_]', '', o.get('port') or ''),
                             'model': o.get('model', ''), 'version': o.get('version', '')}
                            for o in tel]
                elif not rows and not snmp_ok:
                    log.debug(f'uncfg skip {t["name"]}: no community and no uncfg_cmd')
                    return

                for r in rows:
                    if not r.get('sn'):
                        continue
                    port  = f"gpon-olt_{r['pon_port']}" if r.get('pon_port') else ''
                    model = r.get('model', '')
                    onus.append({
                        'onu_iface':     '',
                        'port':          port,
                        'lead':          0,
                        'sn':            r['sn'],
                        'model':         model,
                        'version':       r.get('version', ''),
                        'suggested_type': resolve_onu_type(model, model_map, vendor),
                        'state':         'discovered',
                    })

                if source == 'snmp' and onus and t.get('uncfg_cmd'):
                    onus = await self._uncfg_verify_cli(t, onus)
                log.debug(f'uncfg {source} {t["name"]}: {len(onus)} ONU')
            except Exception as e:
                log.warning(f'uncfg check failed for {t["name"]}: {e}')
                with self._rogue_lock:
                    self._rogue[t['name']] = {
                        'rogues': [], 'error': str(e)[:200],
                        'checked_at': utcnow().isoformat(),
                        'source': source, 'host': t.get('host', ''),
                    }
                # A failed scan is not evidence that previously seen ONUs disappeared.
                return

            with self._rogue_lock:
                # Remove any existing entries for same host (different OLT name aliases)
                host = t.get('host', '')
                if host:
                    stale = [k for k, v in self._rogue.items()
                             if k != t['name'] and v.get('host') == host]
                    for k in stale:
                        del self._rogue[k]
                from uncfg_events import UncfgEvents
                if not hasattr(self, '_uncfg_events'):
                    self._uncfg_events = UncfgEvents()
                self._uncfg_events.update(host or t['name'], onus)
                self._rogue[t['name']] = {
                    'rogues':     onus,
                    'checked_at': utcnow().isoformat(),
                    'source':     source,
                    'host':       host,
                }
            _uncfg_cache_save(t['name'], onus)

        await asyncio.gather(*[one(t) for t in olt_tasks], return_exceptions=True)
        # forget OLTs that are no longer configured (renamed / removed / alias of the same host)
        names = {t['name'] for t in olt_tasks}
        with self._rogue_lock:
            if hasattr(self, '_uncfg_events'):
                self._uncfg_events.retain({t.get('host') or t['name'] for t in olt_tasks})
            for k_ in [k_ for k_ in self._rogue if k_ not in names]:
                del self._rogue[k_]
        if self._sio:
            raw = self.get_rogue()
            checked = {k: v for k, v in raw.items() if 'checked_at' in v or 'error' in v}
            sorted_r = dict(sorted(checked.items(), key=lambda x: (-len(x[1].get('rogues',[])), x[0])))
            total = sum(len(v.get('rogues',[])) for v in sorted_r.values())
            self._sio.emit('rogue_update', {'results': sorted_r, 'total': total}, to='operators')

    async def _uncfg_verify_cli(self, t: dict, onus: list) -> list:
        """Drop SNMP entries that the OLT CLI no longer lists. If the CLI answer
        can't be trusted (error / unknown format) the SNMP result is kept."""
        try:
            from parsers import parse_uncfg_onus
            outs = await self._olt_run_async(
                t['host'], t['username'], t['password'],
                [(t['uncfg_cmd'], t['prompt'])], 30,
                username_prompt=t['username_prompt'],
                password_prompt=t['password_prompt'],
                shell_prompt=t['prompt'])
            raw = outs[0] if outs else ''
            cli = {(o.get('sn') or '').upper() for o in parse_uncfg_onus(raw)}
            empty_ok = bool(re.search(r'no related information|no unconfigured|not exist|no onu',
                                      raw, re.I))
            if not cli and not empty_ok:
                return onus                    # can't tell → keep SNMP result
            snmp_sns = {(o.get('sn') or '').upper() for o in onus}
            if cli and not (cli & snmp_sns):
                # nothing in common: SN formats differ or the CLI page is something else.
                # Never wipe the whole list on such a doubt.
                log.warning(f'uncfg {t["name"]}: CLI and SNMP lists share no SN, keeping SNMP '
                            f'(cli={sorted(cli)[:3]} snmp={sorted(snmp_sns)[:3]})')
                return onus
            keep = [o for o in onus if (o.get('sn') or '').upper() in cli]
            if len(keep) != len(onus):
                log.info(f'uncfg {t["name"]}: dropped {len(onus) - len(keep)} stale SNMP entr(y/ies)')
            return keep
        except Exception as e:
            log.debug(f'uncfg CLI verify {t["name"]}: {e}')
            return onus

    def check_uncfg_tasks(self, olt_tasks: list) -> None:
        self._submit_bg(self._uncfg_tasks_async(olt_tasks))

    def get_rogue(self) -> dict:
        with self._rogue_lock:
            return dict(self._rogue)

    def load_uncfg_cache(self) -> None:
        try:
            from db import db_conn, fetchall, load_settings
            settings = load_settings()
            interval = settings.get('rogue_check_interval', 300)
            ttl_seconds = interval * 2

            # datetime("now", ?) is a SQLite-only function and raises a SQL
            # error on MariaDB — compute the cutoff timestamp in Python
            # instead so the comparison works on both backends.
            cutoff = (utcnow()
                      - datetime.timedelta(seconds=ttl_seconds)).isoformat(sep=' ', timespec='seconds')
            with db_conn() as db:
                rows = fetchall(db,
                    'SELECT olt_name, sn, port, model, version, seen_at FROM uncfg_cache '
                    'WHERE seen_at >= ?',
                    (cutoff,))

            by_olt: dict = {}
            for r in rows:
                olt = r['olt_name']
                if olt not in by_olt:
                    by_olt[olt] = []
                by_olt[olt].append({
                    'sn':        r['sn'],
                    'port':      r['port'],
                    'model':     r['model'] if 'model' in r.keys() else '',
                    'version':   r['version'] if 'version' in r.keys() else '',
                    'onu_iface': '',
                    'lead':      0,
                    'state':     'cached',
                })
            with self._rogue_lock:
                for olt, onus in by_olt.items():
                    if olt not in self._rogue:
                        self._rogue[olt] = {
                            'rogues':     onus,
                            'checked_at': '',
                            'source':     'cache',
                        }
            log.info(f'uncfg cache loaded: {sum(len(v) for v in by_olt.values())} ONU '
                     f'on {len(by_olt)} OLTs (TTL={ttl_seconds}s)')
        except Exception as e:
            log.debug(f'uncfg cache load error: {e}')

    def start_rogue_timer(self, interval: int) -> None:
        self.load_uncfg_cache()
        self.stop_rogue_timer()
        from db import load_settings
        from olt_driver import get_olt_config, cmd as vcmd

        def _build_tasks():
            s = load_settings()
            tasks = []
            seen_hosts = set()
            for olt in s.get('olts', []):
                try:
                    cfg = get_olt_config(olt['name'])
                    if cfg['host'] in seen_hosts:
                        continue
                    seen_hosts.add(cfg['host'])
                    tasks.append({
                        'name':            cfg['name'],
                        'host':            cfg['host'],
                        'community':       cfg.get('community', ''),
                        'vendor':          cfg.get('vendor', 'zte'),
                        'username':        cfg['username'],
                        'password':        cfg['password'],
                        'prompt':          cfg['prompt'],
                        'username_prompt': cfg['username_prompt'],
                        'password_prompt': cfg['password_prompt'],
                        'uncfg_cmd':       vcmd(cfg, 'uncfg'),
                    })
                except Exception:
                    pass
            return tasks

        def tick():
            tasks = _build_tasks()
            if tasks:
                self.check_uncfg_tasks(tasks)
            self._rogue_timer = threading.Timer(interval, tick)
            self._rogue_timer.daemon = True
            self._rogue_timer.start()

        self._rogue_timer = threading.Timer(5, tick)
        self._rogue_timer.daemon = True
        self._rogue_timer.start()

    def stop_rogue_timer(self) -> None:
        if self._rogue_timer:
            self._rogue_timer.cancel()
            self._rogue_timer = None

    # ── Oxidized auto-sync timer ──────────────────────────────────────────────

    def start_oxidized_timer(self, interval: int) -> None:
        self.stop_oxidized_timer()

        def tick():
            try:
                from routes.oxidized import _do_sync
                _do_sync(force=False)
                log.info('Oxidized auto-sync completed')
            except Exception as e:
                log.warning(f'Oxidized auto-sync error: {e}')
            with self._oxidized_timer_lock:
                self._oxidized_timer = threading.Timer(interval, tick)
                self._oxidized_timer.daemon = True
                self._oxidized_timer.start()

        with self._oxidized_timer_lock:
            self._oxidized_timer = threading.Timer(interval, tick)
            self._oxidized_timer.daemon = True
            self._oxidized_timer.start()

    def stop_oxidized_timer(self) -> None:
        with self._oxidized_timer_lock:
            t = self._oxidized_timer
            if t:
                t.cancel()
                self._oxidized_timer = None

# Singleton
cm = ConnectionManager()


def _uncfg_cache_save(olt_name: str, onus: list) -> None:
    try:
        from db import load_settings, execute, db_conn
        settings = load_settings()
        interval = settings.get('rogue_check_interval', 300)
        ttl_seconds = interval * 2
        now = utcnow().isoformat(sep=' ', timespec='seconds')
        cutoff = (utcnow()
                  - datetime.timedelta(seconds=ttl_seconds)).isoformat(sep=' ', timespec='seconds')
        with db_conn() as conn:
            execute(conn,
                'DELETE FROM uncfg_cache WHERE seen_at < ?',
                (cutoff,))
            execute(conn, 'DELETE FROM uncfg_cache WHERE olt_name=?', (olt_name,))
            for o in onus:
                sn = o.get('sn', '')
                if sn:
                    execute(conn,
                        'INSERT INTO uncfg_cache (olt_name, sn, port, model, version, seen_at) '
                        'VALUES (?,?,?,?,?,?)',
                        (olt_name, sn, o.get('port', ''),
                         o.get('model', ''), o.get('version', ''), now))
    except Exception as e:
        log.debug(f'uncfg cache save error {olt_name}: {e}')
