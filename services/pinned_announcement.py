"""主群置顶公告：发布、更新内容，以及活动结束后取消置顶。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from loguru import logger
from telethon import Button, errors

from core.config import get_settings


def build_miniapp_button(label: str) -> list[list[Any]] | None:
    """打开小程序的按钮；没有配置小程序时返回 ``None``。"""
    settings = get_settings()
    bot_name = (settings.telegram_bot_name or "").lstrip("@").strip()
    if not bot_name or not (settings.telegram_webapp_url or "").strip():
        return None
    return [[Button.url(label, f"https://t.me/{bot_name}?startapp")]]


@dataclass
class PinnedAnnouncement:
    """一种活动在主群中的置顶公告，同一时间只有一条。

    各方法返回需要告诉管理员的问题，空字符串表示一切正常。

    Attributes:
        client: Telegram 客户端，尚未就绪时为 ``None``。
        name: 活动名称，用于提示与日志。
        chat_id: 已发布公告所在的群；未发布时为空。
        message_id: 已发布公告的消息 ID；未发布时为空。
        save: 保存公告位置，传入两个 ``None`` 表示清除。
    """

    client: Any
    name: str
    chat_id: int | None
    message_id: int | None
    save: Callable[[int | None, int | None], Awaitable[Any]]

    @property
    def is_published(self) -> bool:
        """群里是否有一条尚未取消置顶的公告。"""
        return bool(self.chat_id and self.message_id)

    async def publish(
        self, text: str, *, buttons: list[list[Any]] | None, notify: bool
    ) -> str:
        """发布公告；已经发布时只更新内容，不再次置顶以免打扰成员。"""
        if not self.is_published:
            return await self._send(text, buttons, notify)
        if self.client is None:
            return ""
        try:
            await self.client.edit_message(
                self.chat_id,
                self.message_id,
                text,
                buttons=buttons,
                parse_mode="markdown",
            )
        except errors.MessageNotModifiedError:
            pass
        except errors.MessageIdInvalidError:
            logger.warning("{}公告已被删除，重新发布", self.name)
            await self.save(None, None)
            return await self._send(text, buttons, notify)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning("更新{}公告失败: {}", self.name, exc)
            return f"更新主群的{self.name}公告失败"
        return ""

    async def _send(
        self, text: str, buttons: list[list[Any]] | None, notify: bool
    ) -> str:
        chat_id = int(get_settings().telegram_chat_id or 0)
        if self.client is None or not chat_id:
            logger.warning("主群或 Telegram 未就绪，未发送{}公告", self.name)
            return f"主群或 Telegram 客户端未就绪，未发送{self.name}公告"
        try:
            message = await self.client.send_message(
                chat_id, text, buttons=buttons, parse_mode="markdown"
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning("发送{}公告失败: {}", self.name, exc)
            return f"发送{self.name}公告失败，请检查机器人在主群的发言权限"

        warning = ""
        try:
            await self.client.pin_message(chat_id, message.id, notify=notify)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning("置顶{}公告失败: {}", self.name, exc)
            warning = (
                f"{self.name}公告已发送到主群，但置顶失败"
                "（请确认机器人具备群消息置顶权限）"
            )
        await self.save(chat_id, message.id)
        return warning

    async def retract(self, closed_text: str | None) -> str:
        """取消置顶；活动确实结束时，把公告改为 ``closed_text``。"""
        if not self.is_published:
            return ""
        problems: list[str] = []
        if self.client is None:
            problems.append(f"Telegram 客户端未就绪，未能取消{self.name}公告的置顶")
        else:
            try:
                await self.client.unpin_message(self.chat_id, self.message_id)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logger.warning("取消{}公告的置顶失败: {}", self.name, exc)
                problems.append(f"取消{self.name}公告的置顶失败")
            if closed_text is not None and not await self._mark_closed(closed_text):
                problems.append(f"没能把{self.name}公告改为已结束")
        await self.save(None, None)
        return "，".join(problems)

    async def _mark_closed(self, text: str) -> bool:
        try:
            await self.client.edit_message(
                self.chat_id,
                self.message_id,
                text,
                clear_buttons=True,
                parse_mode="markdown",
            )
        except errors.MessageNotModifiedError:
            pass
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning("将{}公告改为已结束失败: {}", self.name, exc)
            return False
        return True
