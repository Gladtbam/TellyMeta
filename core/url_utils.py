import httpx2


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
