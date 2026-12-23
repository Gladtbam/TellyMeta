from typing import override

import httpx2
from loguru import logger

from clients.api_key_client import probe_status
from clients.base_client import (
    AuthenticatedClient,
    RequestErrorHook,
    RequestRecoveredHook,
)


class QbittorrentClient(AuthenticatedClient):
    def __init__(
        self,
        client: httpx2.AsyncClient,
        username: str | None,
        password: str | None,
        api_key: str | None,
        *,
        on_request_error: RequestErrorHook | None = None,
        on_request_recovered: RequestRecoveredHook | None = None,
    ):
        """初始化 qBittorrent WebUI 异步客户端。

        Args:
            client: 底层异步 HTTP 客户端实例。
            username: WebUI 登录用户名（配置 ``api_key`` 时可为空）。
            password: WebUI 登录密码。
            api_key: 反代或 API Key 鉴权凭据；非空时跳过表单登录。
            on_request_error: 请求异常时触发的运维告警钩子。
            on_request_recovered: 请求恢复正常时触发的恢复通知钩子。
        """
        super().__init__(
            client,
            on_request_error=on_request_error,
            on_request_recovered=on_request_recovered,
        )
        self.username = username
        self.password = password
        self.api_key = api_key

    @override
    async def _login(self) -> str | None:
        """执行 qBittorrent 认证登录，触发异常/恢复钩子并返回会话凭据文本。

        Returns:
            使用 API Key 认证时标记已登录并返回 ``None``；表单登录成功时返回会话 Cookie 文本。
        """
        if self.api_key:
            self._is_logged_in = True
            return None
        data = {"username": self.username, "password": self.password}
        if self._client is None:
            logger.warning("Qbittorrent 客户端未初始化。请先调用 login()。")
            raise RuntimeError("Qbittorrent 客户端未初始化。请先调用 login()。")
        operation = "POST /api/v2/auth/login"
        try:
            response = await self._client.post("/api/v2/auth/login", data=data)
            response.raise_for_status()
            # 凭据错误时 qBittorrent 仍返回 200，仅以正文 "Fails." 表示失败
            if response.text.strip() == "Fails.":
                error = "qBittorrent 用户名或密码错误"
                await self._notify_request_error(
                    operation=operation,
                    status_code=401,
                    error_message=error,
                    service_down=True,
                )
                raise httpx2.HTTPStatusError(
                    error, request=response.request, response=response
                )
            await self._notify_request_recovered(operation=operation)
            return response.text  # 登录成功时返回会话 Cookie 文本
        except (httpx2.HTTPStatusError, httpx2.RequestError) as e:
            await self._notify_http_exception(operation, e)
            raise

    @override
    async def check_connection(self) -> None:
        await self.login()
        if self.api_key:
            await probe_status(
                self._client, "/api/v2/app/version", await self._apply_auth()
            )

    @override
    async def _apply_auth(self) -> dict:
        if self.api_key:
            return {"Authorization": f"Bearer {self.api_key}"}
        return {}

    async def app_version(self):
        """获取 qBittorrent 的版本信息"""
        response = await self.get("/api/v2/app/version", raw=True)
        return tuple(map(int, response.text.strip("vV").split(".")))

    async def torrents_set_share_limits(
        self,
        torrent_hash: list[str] | str,
        ratio_limit: float = -2.0,
        seeding_time_limit: int = -2,
        inactive_seeding_time_limit: int = -2,
    ) -> None:
        """设置指定 torrent 的分享限制"""
        if not torrent_hash:
            raise ValueError("请提供 torrent 哈希值")

        hashes = [torrent_hash] if isinstance(torrent_hash, str) else torrent_hash
        if not all(isinstance(h, str) for h in hashes):
            raise ValueError("torrent 哈希值必须是字符串")

        if getattr(self, "_app_version", None) is None:
            self._app_version = await self.app_version()

        app_version = self._app_version

        data = {
            "hashes": "|".join(hashes),
            "ratioLimit": ratio_limit if ratio_limit is not None else "",
            "seedingTimeLimit": (
                seeding_time_limit if seeding_time_limit is not None else ""
            ),
            "inactiveSeedingTimeLimit": (
                inactive_seeding_time_limit
                if inactive_seeding_time_limit is not None
                else ""
            ),
        }

        if app_version >= (5, 2, 0):
            data.update({"shareLimitsMode": -1, "shareLimitAction": -1})
        await self.post("/api/v2/torrents/setShareLimits", data=data)
