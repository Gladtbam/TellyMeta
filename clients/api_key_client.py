from typing import override

import httpx2

from clients.base_client import AuthenticatedClient


class ApiKeyClient(AuthenticatedClient):
    """使用静态 API Key 请求头鉴权的客户端基类，无需执行登录请求。"""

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
