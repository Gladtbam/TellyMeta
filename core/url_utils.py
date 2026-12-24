import ipaddress
from urllib.parse import urlsplit

import httpx2

_PRIVATE_HOST_SUFFIXES = (".local", ".internal", ".lan", ".home", ".arpa", ".localhost")


def is_http_url(url: str) -> bool:
    """判断是否为可直接请求的 http(s) 地址。"""
    try:
        parsed = httpx2.URL(url)
    except httpx2.InvalidURL, ValueError, TypeError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.host)


def is_same_host(first: str, second: str) -> bool:
    """判断两个地址是否指向同一主机；端口、路径与协议不同仍视为同一主机。"""
    try:
        return httpx2.URL(first).host.lower() == httpx2.URL(second).host.lower()
    except httpx2.InvalidURL, ValueError, TypeError:
        return False


def is_public_http_url(raw_url: str | None) -> bool:
    """判断是否为公网 HTTP(S) 地址；内网 IP、本机与容器主机名均不算。"""
    if not raw_url or not isinstance(raw_url, str):
        return False
    cleaned = raw_url.strip()
    if not cleaned:
        return False
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.strip().lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(_PRIVATE_HOST_SUFFIXES):
        return False
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        # 域名必须包含点号（排除如 emby / jellyfin 等 Docker 内部短主机名）
        return "." in host
    return bool(
        ip_obj.is_global
        and not (
            ip_obj.is_private
            or ip_obj.is_loopback
            or ip_obj.is_link_local
            or ip_obj.is_reserved
            or ip_obj.is_multicast
            or ip_obj.is_unspecified
        )
    )
