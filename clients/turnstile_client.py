"""Cloudflare Turnstile 真人验证的核验接口。"""

import uuid

import httpx2

from clients.base_client import USER_AGENT

_VERIFY_URL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"


async def verify_turnstile(secret_key: str, token: str) -> list[str]:
    """核验页面上取得的令牌，返回未通过的错误代码；通过时为空。

    Raises:
        httpx2.HTTPError: 无法连接 Cloudflare。
        ValueError: 返回的内容无法识别。
    """
    form = {
        "secret": secret_key,
        "response": token,
        # 令牌只能核验一次；没收到结果时带着相同的编号重试，才能得到原来的结果
        "idempotency_key": str(uuid.uuid4()),
    }
    async with httpx2.AsyncClient(
        timeout=8.0, headers={"User-Agent": USER_AGENT}
    ) as client:
        try:
            response = await client.post(_VERIFY_URL, data=form)
        except httpx2.TransportError:
            response = await client.post(_VERIFY_URL, data=form)
    body = response.json()
    if not isinstance(body, dict):
        raise ValueError("返回的内容不是对象")
    if body.get("success") is True:
        return []
    return [str(code) for code in body.get("error-codes") or ["unknown"]]
