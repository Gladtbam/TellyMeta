"""红包与抽奖共用的参加资格检查、群消息与定时任务。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import Button, errors

from core.config import get_settings
from core.task_utils import create_background_task
from models.orm import GiveawayAudience
from repositories.config_repo import ConfigRepository
from repositories.media_repo import MediaRepository
from services.external_accounts import is_account_unavailable
from services.group_members import TELEGRAM_ERRORS, resolve_tg_display_names

# 群里更新同一张卡片的最短间隔（秒），避免很多人同时点击时触发 Telegram 限流
CARD_INTERVAL = 3.0
_NAME_LENGTH = 32

AUDIENCE_LABELS = {
    GiveawayAudience.ALL: "所有群成员",
    GiveawayAudience.MEDIA: "有可用媒体账号的成员",
}


async def has_usable_account(session: AsyncSession, user_id: int) -> bool:
    """成员是否有至少一个可用的媒体账号。"""
    accounts = await MediaRepository(session).get_all_by_id(user_id)
    return any(not is_account_unavailable(account) for account in accounts)


async def find_audience_refusal(
    session: AsyncSession, user_id: int, audience: str
) -> str | None:
    """返回不符合参加资格的原因。"""
    if audience != GiveawayAudience.MEDIA or await has_usable_account(session, user_id):
        return None
    return "只有拥有可用媒体账号的成员才能参加。"


async def get_member_name(app: FastAPI, user_id: int) -> str:
    """返回用于展示的昵称，查不到时以 ID 代替。"""
    [name] = await resolve_tg_display_names(app, [user_id])
    name = " ".join(name.split())
    return name if len(name) <= _NAME_LENGTH else f"{name[: _NAME_LENGTH - 1]}…"


def build_message_url(chat_id: int, message_id: int | None) -> str | None:
    """返回群消息的链接；普通群不支持消息链接。"""
    chat = str(chat_id)
    if message_id is None or not chat.startswith("-100"):
        return None
    return f"https://t.me/c/{chat[4:]}/{message_id}"


def target_topic() -> int | None:
    """返回设置的话题；没有设置时发到默认话题。"""
    return ConfigRepository.get_giveaway_config().giveaway_topic_id or None


def target_chat() -> int:
    """返回主群 ID。"""
    return int(get_settings().telegram_chat_id)


@dataclass(frozen=True, slots=True)
class Card:
    """群里的一张卡片；没有按钮表示已经结束。"""

    text: str
    button: tuple[str, str] | None = None  # 按钮文字与回调数据

    @property
    def markup(self) -> list[list[Any]] | None:
        """Telegram 按钮布局。"""
        if self.button is None:
            return None
        label, data = self.button
        return [[Button.inline(label, data.encode())]]


class CardUpdater:
    """按最短间隔更新群里的卡片；短时间内的多次变化合并为一次，最终内容不会遗漏。"""

    def __init__(self, app: FastAPI) -> None:
        self.app = app
        self._waiting: set[str] = set()
        self._locks: dict[str, asyncio.Lock] = {}
        self._updated_at: dict[str, float] = {}

    def request(
        self,
        key: str,
        render: Callable[[], Awaitable[tuple[int, int, Card] | None]],
    ) -> None:
        """安排一次更新。

        Args:
            key: 卡片的标识。
            render: 读取最新状态，返回群 ID、消息 ID 与卡片；不需要更新时返回 ``None``。
        """
        if key in self._waiting:
            return
        self._waiting.add(key)
        create_background_task(self._update(key, render))

    async def _update(
        self,
        key: str,
        render: Callable[[], Awaitable[tuple[int, int, Card] | None]],
    ) -> None:
        async with self._locks.setdefault(key, asyncio.Lock()):
            try:
                due = self._updated_at.get(key, 0.0) + CARD_INTERVAL
                await asyncio.sleep(max(0.0, due - time.monotonic()))
            finally:
                # 从读取状态起，之后的变化要另外安排一次更新
                self._waiting.discard(key)
            rendered = await render()
            if rendered is None:
                return
            chat_id, message_id, card = rendered
            self._updated_at[key] = time.monotonic()
            await edit_in_group(self.app, chat_id, message_id, card)
        if card.button is None and key not in self._waiting:
            self._locks.pop(key, None)
            self._updated_at.pop(key, None)


def get_card_updater(app: FastAPI) -> CardUpdater:
    """获取应用共用的卡片更新器。"""
    updater = getattr(app.state, "giveaway_cards", None)
    if updater is None:
        updater = app.state.giveaway_cards = CardUpdater(app)
    return updater


async def send_to_group(
    app: FastAPI, card: Card, *, chat_id: int, reply_to: int | None
) -> int | None:
    """发送群消息，返回消息 ID；发送失败时返回 ``None``。"""
    try:
        message = await app.state.telethon_client.send_message(
            chat_id,
            card.text,
            buttons=card.markup,
            reply_to=reply_to,
            parse_mode="markdown",
            link_preview=False,
        )
    except TELEGRAM_ERRORS as exc:
        logger.warning("发送群消息失败: {}", exc)
        return None
    return message.id


async def edit_in_group(
    app: FastAPI, chat_id: int, message_id: int, card: Card
) -> bool:
    """更新群消息，返回是否已是最新内容；更新失败时不影响调用方。"""
    try:
        await app.state.telethon_client.edit_message(
            chat_id,
            message_id,
            card.text,
            buttons=card.markup,
            clear_buttons=card.button is None,
            link_preview=False,
        )
    except errors.MessageNotModifiedError:
        pass
    except TELEGRAM_ERRORS as exc:
        logger.warning("更新群消息 {} 失败: {}", message_id, exc)
        return False
    return True


async def delete_from_group(app: FastAPI, chat_id: int, message_id: int) -> None:
    """删除群消息；删除失败时不影响调用方。"""
    try:
        await app.state.telethon_client.delete_messages(chat_id, [message_id])
    except TELEGRAM_ERRORS as exc:
        logger.warning("删除群消息 {} 失败: {}", message_id, exc)
