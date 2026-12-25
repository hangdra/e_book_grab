"""监听地址与局域网地址的小工具。

`NOVEL_TTS_HOST` 的语义：
- 空 / 未设置 -> 0.0.0.0（监听所有网卡，局域网可访问）
- 127.0.0.1   -> 仅本机
- 具体 IP     -> 只监听那张网卡
"""

from __future__ import annotations

import ipaddress
import os
import socket
from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler


WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", "[::]", ""})
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1", "[::1]"})


def normalize_host(host: str | None) -> str:
    """去掉方括号/空白；空值归一为 0.0.0.0。"""
    value = (host or "").strip()
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    return value or "0.0.0.0"


def is_wildcard(host: str | None) -> bool:
    """是否监听所有网卡（0.0.0.0 / ::）。"""
    return normalize_host(host) in {"0.0.0.0", "::"}


def is_loopback(host: str | None) -> bool:
    return normalize_host(host).lower() in {"127.0.0.1", "localhost", "::1"}


def local_host(host: str | None) -> str:
    """本机自己该访问哪个地址：监听通配地址时用 127.0.0.1。"""
    return "127.0.0.1" if is_wildcard(host) else normalize_host(host)


def lan_ipv4_addresses() -> tuple[str, ...]:
    """本机的局域网 IPv4 地址（排除回环 / 链路本地），按 192.168 优先排序。"""
    found: set[str] = set()

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            found.add(str(info[4][0]))
    except OSError:
        pass

    # UDP connect 不会真的发包，只是让内核选一个出网源的地址。
    for probe in ("10.255.255.255", "8.8.8.8", "1.1.1.1"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.connect((probe, 1))
                found.add(sock.getsockname()[0])
        except OSError:
            continue

    usable = [ip for ip in found if _is_usable_ipv4(ip)]
    return tuple(sorted(set(usable), key=_sort_key))


def lan_urls(port: int, host: str | None = None) -> tuple[str, ...]:
    """局域网其它机器可用的访问地址（形如 http://192.168.0.120:8111/）。"""
    bind = normalize_host(host)
    if is_loopback(bind):
        return ()
    if is_wildcard(bind):
        return tuple(f"http://{ip}:{port}/" for ip in lan_ipv4_addresses())
    return (f"http://{bind}:{port}/",)


def _is_usable_ipv4(ip: str) -> bool:
    try:
        addr = ipaddress.IPv4Address(ip)
    except ValueError:
        return False
    return not (addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast)


def _sort_key(ip: str) -> tuple[int, str]:
    if ip.startswith("192.168."):
        return (0, ip)
    if ip.startswith("10."):
        return (1, ip)
    if ip.startswith("172."):
        return (2, ip)
    return (3, ip)

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def direct_urlopen(request, *, timeout, allow_redirects=True):
    """Project service/translation/model-control HTTP never consults OS proxy.

    The crawler owns its separate explicit proxy configuration. Do not install
    this opener globally or change the parent process proxy environment.
    """
    handlers = [ProxyHandler({})]
    if not allow_redirects:
        handlers.append(_NoRedirect())
    return build_opener(*handlers).open(request, timeout=timeout)


def direct_session():
    """A fresh requests client with neither OS/env nor configured proxies."""
    import requests

    session = requests.Session()
    session.trust_env = False
    session.proxies.clear()
    return session


def direct_child_env(environment=None):
    """Copy and sanitize only a non-crawler child's environment.

    This also bypasses OS proxy discovery for SDKs/native download tools that
    cannot be given our own opener. The caller and system settings are intact.
    """
    source = os.environ if environment is None else environment
    clean = {k: v for k, v in source.items()
             if not k.lower().endswith("_proxy") and k.lower() != "proxy"}
    clean["NO_PROXY"] = clean["no_proxy"] = "*"
    return clean
