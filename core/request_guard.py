"""在读取请求体之前拒绝未通过鉴权的请求。

FastAPI 会先把 JSON 请求体完整解析成对象再执行鉴权依赖，几 MB 的 JSON 解析后可占用上百 MB 内存，
因此未登录的人只需并发发送几个请求就能耗尽内存。各接口自身的权限检查不受影响，仍由依赖项完成。
"""

from fastapi import HTTPException, Request
from starlette.types import ASGIApp, Receive, Scope, Send

from core.database import async_session
from core.dependencies import get_server_by_token
from core.errors import http_error_response
from core.webapp_auth import validate_init_data

# 小程序接口只接收小型表单；任何 Telegram 用户都能取得有效的登录凭据，因此上限远低于 Webhook
MAX_API_BODY_BYTES = 256 * 1024


class RequestGuard:
    """校验 ``/webhook/`` 的 Token 与 ``/api/`` 的登录凭据，通过后才交给应用处理。"""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            request = Request(scope)
            # 与路由匹配使用同一个路径，避免两者解析不一致
            path = scope["path"]
            try:
                if path.startswith("/webhook/"):
                    await self._check_webhook(request)
                elif path.startswith("/api/"):
                    await self._check_api(request)
            except HTTPException as exc:
                await http_error_response(exc)(scope, receive, send)
                return
        await self.app(scope, receive, send)

    @staticmethod
    async def _check_webhook(request: Request) -> None:
        async with async_session() as session:
            await get_server_by_token(
                request.headers.get("authorization"),
                request.headers.get("x-webhook-token"),
                request.query_params.get("token"),
                session,
            )

    @staticmethod
    async def _check_api(request: Request) -> None:
        await validate_init_data(request.headers.get("x-telegram-init-data", ""))
        length = request.headers.get("content-length", "")
        if "transfer-encoding" in request.headers and not length:
            raise HTTPException(status_code=411, detail="请求缺少 Content-Length")
        if length.isdecimal() and int(length) > MAX_API_BODY_BYTES:
            raise HTTPException(status_code=413, detail="请求内容过大")
