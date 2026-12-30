"""Telegram Bot API：仅用于 Telethon 尚未提供的 Bot 设置，其余操作都通过 Telethon 完成。"""

import httpx2

_TIMEOUT_SECONDS = 15.0


class BotApiError(Exception):
    """Bot API 调用失败，内容可直接展示给管理员。"""


async def allow_join_queries(token: str, proxy: str = "") -> None:
    """允许 Bot 担任群组的审核 Bot，之后才能由群主在群内指定。"""
    url = f"https://api.telegram.org/bot{token}/setMySettings"
    try:
        async with httpx2.AsyncClient(
            proxy=proxy or None, timeout=_TIMEOUT_SECONDS
        ) as client:
            response = await client.post(
                url, json={"supports_join_request_queries": True}
            )
            body = response.json()
    except (httpx2.HTTPError, httpx2.InvalidURL, ValueError) as exc:
        # 网址中含有 Bot Token，不能带出原始错误
        raise BotApiError(f"无法连接 Telegram（{type(exc).__name__}）") from None
    if not isinstance(body, dict) or not body.get("ok"):
        description = body.get("description") if isinstance(body, dict) else None
        raise BotApiError(f"Telegram 拒绝了请求：{description or response.status_code}")
