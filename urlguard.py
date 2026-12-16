"""Защита исходящих HTTP-запросов (Oxidized, ESB) от SSRF.

* только http/https;
* имя хоста резолвится, и любой из адресов loopback / link-local / unspecified /
  multicast / reserved (включая IPv4-mapped IPv6 и числовые формы вроде 2130706433,
  127.1) отклоняет запрос; приватные сети (10/8, 172.16/12, 192.168/16) разрешены —
  Oxidized и ESB обычно живут во внутренней сети;
* редиректы не выполняются: целевой адрес проверяется ровно один раз.

Остаточный риск: DNS rebinding между проверкой и подключением.
"""
import ipaddress
import socket
import urllib.error
import urllib.request
from urllib.parse import urlparse

__all__ = ['validate_url', 'safe_urlopen', 'NO_REDIRECT_KW']

NO_REDIRECT_KW = {'allow_redirects': False}   # для requests.get(...)


def _bad_addr(ip: ipaddress._BaseAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return (ip.is_loopback or ip.is_link_local or ip.is_unspecified
            or ip.is_multicast or ip.is_reserved)


def validate_url(url: str) -> None:
    """ValueError('SSRF blocked: ...'), если URL недопустим."""
    p = urlparse(url)
    if p.scheme not in ('http', 'https'):
        raise ValueError(f'SSRF blocked: scheme {p.scheme!r}')
    host = p.hostname or ''
    if not host:
        raise ValueError('SSRF blocked: empty host')
    try:
        infos = socket.getaddrinfo(host, p.port or (443 if p.scheme == 'https' else 80),
                                   type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise ValueError(f'host {host!r} не резолвится: {e}') from e
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split('%')[0])
        if _bad_addr(ip):
            raise ValueError(f'SSRF blocked: {host} -> {ip}')


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(req.full_url, code,
                                     f'redirect to {newurl} blocked', headers, fp)


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def safe_urlopen(req, timeout: float = 10):
    """urlopen с проверкой адреса и без редиректов. req — Request или строка."""
    url = req.full_url if isinstance(req, urllib.request.Request) else str(req)
    validate_url(url)
    return _OPENER.open(req, timeout=timeout)
