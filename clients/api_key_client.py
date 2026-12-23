from typing import ClassVar, override

import httpx2

from clients.base_client import (
    USER_AGENT,
    AuthenticatedClient,
    is_cloudflare_block,
)


async def probe_status(
    client: httpx2.AsyncClient, path: str, headers: dict[str, str]
) -> httpx2.Response:
    """直接请求状态接口；不经过统一请求流程，因此不重试也不触发运维告警。

    Raises:
        ValueError: 地址或密钥有误。
        httpx2.HTTPError: 无法连接或服务器报错。
    """
    response = await client.get(path, headers={"User-Agent": USER_AGENT, **headers})
    if is_cloudflare_block(response):
        raise ValueError("请求被 Cloudflare 拦截，请在 Cloudflare 中放行本程序")
    if response.status_code in (401, 403):
        raise ValueError("API Key 无效或权限不足")
    if response.status_code == 404 or response.is_redirect:
        raise ValueError("该地址不是所选类型的服务器，请检查地址与类型")
    response.raise_for_status()
    return response


class ApiKeyClient(AuthenticatedClient):
    """使用静态 API Key 请求头鉴权的客户端基类，无需执行登录请求。"""

    _status_path: ClassVar[str]  # 需要鉴权且开销很小的状态接口，用于校验地址与密钥

    def __init__(self, client: httpx2.AsyncClient, api_key: str) -> None:
        """初始化静态密钥客户端。

        Args:
            client: 底层异步 HTTP 客户端实例。
            api_key: 接口鉴权密钥。
        """
        super().__init__(client)
        self.api_key = api_key

    @override
    async def _login(self) -> None:
        self._is_logged_in = True

    @override
    async def check_connection(self) -> None:
        response = await probe_status(
            self._client, self._status_path, await self._apply_auth()
        )
        # 登录网关或其他网站常以 200 返回网页
        if "json" not in response.headers.get("content-type", ""):
            raise ValueError("该地址不是所选类型的服务器，请检查地址与类型")
