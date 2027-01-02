"""BOT 服务重启的群通知：停止前发送，启动完成后删除。"""

from __future__ import annotations

import asyncio
import json

from fastapi import FastAPI
from loguru import logger

from core.database import async_session
from repositories.config_repo import ConfigRepository
from services.giveaways.common import delete_from_group
from services.notification_renderer import ServiceAnnouncementPayload
from services.notification_service import NotificationService

# 断线或被限流时不再等待，以免拖到进程被强制终止
_SEND_TIMEOUT_SECONDS = 5


async def send_restart_notice(app: FastAPI) -> None:
    """开启群聊发言积分时，告诉群成员停机期间的发言不计分，并记下消息位置。

    停机期间的消息不会补收，而停机前尚未结算的发言会保存到重启之后。
    """
    if not ConfigRepository.is_points_feature_enabled(
        ConfigRepository.KEY_ENABLE_POINTS_CHAT
    ):
        return
    try:
        async with asyncio.timeout(_SEND_TIMEOUT_SECONDS):
            sent = await NotificationService(app).emit_sync(
                ServiceAnnouncementPayload(
                    text="BOT服务即将重启，期间的群聊发言不计入积分。\n"
                    "之前尚未结算的发言会保留，重启后继续累计。"
                )
            )
    except TimeoutError:
        logger.warning("未能在 {} 秒内发出重启通知", _SEND_TIMEOUT_SECONDS)
        return
    if sent:
        async with async_session() as session:
            await ConfigRepository(session).set_settings(
                ConfigRepository.KEY_RESTART_NOTICES, json.dumps(sent)
            )


async def remove_restart_notice(app: FastAPI) -> None:
    """删除上次停止前发出的通知。

    删除后才清除记录，中途退出时下次启动会再试；重复删除同一条消息不会报错。
    """
    saved = ConfigRepository.get_state(ConfigRepository.KEY_RESTART_NOTICES)
    if not saved:
        return
    for chat_id, message_id in json.loads(saved):
        await delete_from_group(app, chat_id, message_id)
    async with async_session() as session:
        await ConfigRepository(session).set_settings(
            ConfigRepository.KEY_RESTART_NOTICES, ""
        )
