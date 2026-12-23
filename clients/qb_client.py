import json
from typing import override

import httpx2
from loguru import logger

from clients.base_client import (
    AuthenticatedClient,
    RequestErrorHook,
    RequestRecoveredHook,
)
from models.qbittorrent import BuildInfo, Preference, TorrentProperties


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
    async def _apply_auth(self) -> dict:
        if self.api_key:
            return {"Authorization": f"Bearer {self.api_key}"}
        return {}

    async def app_version(self):
        """获取 qBittorrent 的版本信息"""
        response = await self.get("/api/v2/app/version", raw=True)
        return tuple(map(int, response.text.strip("vV").split(".")))

    async def app_webapi_version(self):
        """获取 qBittorrent Web API 的版本信息"""
        response = await self.get("/api/v2/app/webapiVersion", raw=True)
        return tuple(map(int, response.text.split(".")))

    async def app_build_info(self) -> BuildInfo | None:
        """获取 qBittorrent 的构建信息"""
        return await self.get("/api/v2/app/buildInfo", response_model=BuildInfo)

    async def app_shutdown(self) -> None:
        """关闭 qBittorrent"""
        await self.post("/api/v2/app/shutdown")

    async def app_preferences(self) -> Preference | None:
        """获取 qBittorrent 的首选项"""
        return await self.get("/api/v2/app/preferences", response_model=Preference)

    async def app_set_preferences(self, preferences: Preference) -> None:
        """设置 qBittorrent 的首选项"""
        payload = preferences.model_dump(exclude_unset=True, mode="json")
        if not payload:
            raise ValueError("无设置首选项设置")
        data = {"json": json.dumps(payload)}
        await self.post("/api/v2/app/setPreferences", data=data)

    async def torrents_properties(self, torrent_hash: str) -> TorrentProperties | None:
        """获取指定 torrent 的属性"""
        return await self.get(
            "/api/v2/torrents/properties",
            params={"hash": torrent_hash},
            response_model=TorrentProperties,
        )

    async def torrents_stop(self, torrent_hash: list[str] | str) -> None:
        """停止指定的 torrent"""
        if not torrent_hash:
            raise ValueError("请提供 torrent 哈希值")

        hashes = [torrent_hash] if isinstance(torrent_hash, str) else torrent_hash
        if not all(isinstance(h, str) for h in hashes):
            raise ValueError("torrent 哈希值必须是字符串")
        params = {"hashes": "|".join(hashes)}
        await self.post("/api/v2/torrents/stop", params=params)

    async def torrents_start(self, torrent_hash: list[str] | str) -> None:
        """恢复指定的 torrent"""
        if not torrent_hash:
            raise ValueError("请提供 torrent 哈希值")

        hashes = [torrent_hash] if isinstance(torrent_hash, str) else torrent_hash
        if not all(isinstance(h, str) for h in hashes):
            raise ValueError("torrent 哈希值必须是字符串")
        params = {"hashes": "|".join(hashes)}
        await self.post("/api/v2/torrents/start", params=params)

    async def torrents_delete(
        self, torrent_hash: list[str] | str, delete_files: bool = False
    ) -> None:
        """删除指定的 torrent"""
        if not torrent_hash:
            raise ValueError("请提供 torrent 哈希值")

        hashes = [torrent_hash] if isinstance(torrent_hash, str) else torrent_hash
        if not all(isinstance(h, str) for h in hashes):
            raise ValueError("torrent 哈希值必须是字符串")
        params = {
            "hashes": "|".join(hashes),
            "deleteFiles": "true" if delete_files else "false",
        }
        await self.post("/api/v2/torrents/delete", params=params)

    async def torrents_download_limit(
        self, torrent_hash: list[str] | str
    ) -> dict[str, int] | None:
        """获取指定 torrent 的下载限速"""
        if not torrent_hash:
            raise ValueError("请提供 torrent 哈希值")

        hashes = [torrent_hash] if isinstance(torrent_hash, str) else torrent_hash
        if not all(isinstance(h, str) for h in hashes):
            raise ValueError("torrent 哈希值必须是字符串")
        params = {"hashes": "|".join(hashes)}
        response = await self.get(
            "/api/v2/torrents/downloadLimit", params=params, raw=True
        )
        return response.json() if response else None

    async def torrents_set_download_limit(
        self, torrent_hash: list[str] | str, limit: int
    ) -> None:
        """设置指定 torrent 的下载限速"""
        if not torrent_hash:
            raise ValueError("请提供 torrent 哈希值")

        hashes = [torrent_hash] if isinstance(torrent_hash, str) else torrent_hash
        if not all(isinstance(h, str) for h in hashes):
            raise ValueError("torrent 哈希值必须是字符串")
        if not isinstance(limit, int) or limit < 0:
            raise ValueError("下载限制必须是非负整数")
        params = {"hashes": "|".join(hashes), "limit": limit}
        await self.post("/api/v2/torrents/setDownloadLimit", params=params)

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
