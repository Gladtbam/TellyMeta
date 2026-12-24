"""外部服务器客户端的唯一构造、注册与释放入口。

启动加载、后台新增、启停切换与配置重载都经由本模块，保证超时、代理、路径映射与告警钩子一致。
"""

import json
from typing import Any

import httpx2
from fastapi import FastAPI
from loguru import logger

from clients.base_client import AuthenticatedClient
from clients.emby_client import EmbyClient
from clients.jellyfin_client import JellyfinClient
from clients.qb_client import QbittorrentClient
from clients.radarr_client import RadarrClient
from clients.sonarr_client import SonarrClient
from core.config import get_settings
from core.url_utils import is_public_http_url
from models.orm import ServerInstance, ServerType
from services.notification_service import attach_external_client_hooks

_CLIENT_MAP_ATTRS: dict[str, str] = {
    ServerType.EMBY: "media_clients",
    ServerType.JELLYFIN: "media_clients",
    ServerType.SONARR: "sonarr_clients",
    ServerType.RADARR: "radarr_clients",
    ServerType.QBITTORRENT: "qb_clients",
}


def create_http_client(base_url: str) -> httpx2.AsyncClient:
    """构造带统一超时与全局代理配置的异步 HTTP 客户端；内网地址不经过代理。"""
    # 代理服务器通常访问不到本机与内网，容器主机名也只有本机能解析
    proxy = get_settings().proxy if is_public_http_url(base_url) else ""
    return httpx2.AsyncClient(
        base_url=base_url,
        timeout=httpx2.Timeout(10.0, read=30.0),
        proxy=proxy or None,
    )


def parse_path_mappings(server: ServerInstance) -> dict[str, str]:
    """解析服务器的路径映射 JSON；内容损坏时记录错误并按无映射处理。"""
    if not server.path_mappings:
        return {}
    try:
        mappings = json.loads(server.path_mappings)
    except (TypeError, ValueError) as exc:
        logger.error("解析服务器 {} 的路径映射失败: {}", server.name, exc)
        return {}
    if not isinstance(mappings, dict):
        logger.error("服务器 {} 的路径映射不是键值对象，已忽略", server.name)
        return {}
    return mappings


def _build_client(server: ServerInstance) -> AuthenticatedClient:
    match server.server_type:
        case ServerType.EMBY:
            return EmbyClient(
                create_http_client(f"{server.url}/emby"), server.api_key, server.name
            )
        case ServerType.JELLYFIN:
            return JellyfinClient(
                create_http_client(server.url), server.api_key, server.name
            )
        case ServerType.SONARR:
            return SonarrClient(
                create_http_client(server.url),
                server.api_key,
                server.name,
                parse_path_mappings(server),
            )
        case ServerType.RADARR:
            return RadarrClient(
                create_http_client(server.url),
                server.api_key,
                server.name,
                parse_path_mappings(server),
            )
        case ServerType.QBITTORRENT:
            # 配置了用户名时 api_key 列存放登录密码，否则视为 API Key
            username = (server.qb_username or "").strip()
            return QbittorrentClient(
                create_http_client(server.url),
                username=username or None,
                password=server.api_key if username else None,
                api_key=None if username else (server.api_key or None),
            )
        case _:
            raise ValueError(f"不支持的服务器类型: {server.server_type}")


def init_client_maps(app: FastAPI) -> None:
    """在应用状态上初始化各类型客户端映射 ``{server_id: client}``。"""
    for attr in set(_CLIENT_MAP_ATTRS.values()):
        setattr(app.state, attr, {})


async def register_server_client(
    app: FastAPI, server: ServerInstance
) -> AuthenticatedClient:
    """构造服务器客户端、挂载告警钩子并登记到应用状态，同时关闭被替换的旧客户端。

    仅登记不发起登录：客户端会在首个请求时自动登录。需要即时校验连通性时由调用方执行 ``login()``。
    """
    client = _build_client(server)
    attach_external_client_hooks(
        client,
        app=app,
        server_id=server.id,
        server_name=server.name,
        server_type=str(server.server_type),
    )
    await release_server_client(app, server.id)
    getattr(app.state, _CLIENT_MAP_ATTRS[server.server_type])[server.id] = client
    return client


async def _close_quietly(client: Any, server_id: int) -> None:
    try:
        await client.close()
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning("关闭服务器 {} 的客户端失败: {}", server_id, exc)


async def release_server_client(app: FastAPI, server_id: int) -> None:
    """移除并关闭指定服务器的客户端；未登记时不做任何事。"""
    for attr in set(_CLIENT_MAP_ATTRS.values()):
        client = getattr(app.state, attr, {}).pop(server_id, None)
        if client is not None:
            await _close_quietly(client, server_id)


async def release_all_server_clients(app: FastAPI) -> None:
    """关闭全部服务器客户端，单个客户端关闭失败不影响其余客户端。"""
    for attr in set(_CLIENT_MAP_ATTRS.values()):
        clients = getattr(app.state, attr, {})
        while clients:
            server_id, client = clients.popitem()
            await _close_quietly(client, server_id)
