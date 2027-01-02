"""新成员入群后的欢迎消息，以及暂时不能发言的时长。"""

import re
from dataclasses import dataclass
from typing import Any

from core.telegram_message import TelegramMessage
from models.schemas import JoinWelcomeConfigUpdateDto
from repositories.config_repo import ConfigRepository
from repositories.settings_schema import (
    MAX_JOIN_MUTE_MINUTES,
    MAX_WELCOME_KEEP_MINUTES,
)

_MAX_TEXT_LENGTH = 1000
_NAME, _CHAT_TITLE, _MUTE_LENGTH = "{昵称}", "{群名}", "{禁言时长}"
_PLACEHOLDER_RE = re.compile(
    "|".join(map(re.escape, (_NAME, _CHAT_TITLE, _MUTE_LENGTH)))
)


def describe_minutes(minutes: int) -> str:
    """用能整除的最大单位表示时长，例如 1440 分钟显示为“1 天”。"""
    for unit, size in (("天", 1440), ("小时", 60)):
        if minutes % size == 0:
            return f"{minutes // size} {unit}"
    return f"{minutes} 分钟"


@dataclass(frozen=True, slots=True)
class JoinWelcome:
    """新成员入群后的设置。"""

    # 没有启用欢迎消息时为空
    text: str
    # 0 表示一直保留
    keep_minutes: int
    # 0 表示不禁言
    mute_minutes: int

    @classmethod
    def load(cls) -> JoinWelcome:
        """读取当前的设置。"""
        config = ConfigRepository.get_join_welcome_config()
        return cls(
            text=config["join_welcome_text"] if config["join_welcome_enabled"] else "",
            keep_minutes=config["welcome_message_keep_minutes"],
            mute_minutes=config["join_mute_minutes"],
        )

    @property
    def needs_chat_title(self) -> bool:
        """欢迎内容是否用到了群名。"""
        return _CHAT_TITLE in self.text

    def render(
        self, user_id: int, name: str, chat_title: str, mute_minutes: int
    ) -> str:
        """生成欢迎消息；没有可发送的内容时返回空字符串。

        Args:
            user_id: 新成员的 Telegram ID。
            name: 新成员的昵称。
            chat_title: 群名。
            mute_minutes: 实际禁言的分钟数；没有禁言时，提到禁言时长的行不显示。
        """
        values = {
            _NAME: TelegramMessage.render_markdown(t"[{name}](tg://user?id={user_id})"),
            _CHAT_TITLE: TelegramMessage.escape_markdown(chat_title),
            _MUTE_LENGTH: describe_minutes(mute_minutes),
        }
        lines = [
            line
            for line in self.text.splitlines()
            if mute_minutes or _MUTE_LENGTH not in line
        ]
        # 一次替换完毕：昵称中可能也有“{群名}”这样的文字
        return TelegramMessage.collapse_blank_lines(
            _PLACEHOLDER_RE.sub(lambda match: values[match[0]], "\n".join(lines))
        )


def normalize_join_welcome(payload: JoinWelcomeConfigUpdateDto) -> dict[str, Any]:
    """校验管理员填写的设置，返回整理后的内容。

    Raises:
        ValueError: 内容无效，说明可直接展示给管理员。
    """
    text = payload.join_welcome_text.strip()
    if payload.join_welcome_enabled and not text:
        raise ValueError("请先填写欢迎内容，再启用欢迎消息")
    if len(text) > _MAX_TEXT_LENGTH:
        raise ValueError(f"欢迎内容不能超过 {_MAX_TEXT_LENGTH} 字")
    if not 0 <= payload.welcome_message_keep_minutes <= MAX_WELCOME_KEEP_MINUTES:
        raise ValueError(f"欢迎消息最多保留 {MAX_WELCOME_KEEP_MINUTES} 分钟")
    if not 0 <= payload.join_mute_minutes <= MAX_JOIN_MUTE_MINUTES:
        raise ValueError("新成员最多禁言 30 天")
    return payload.model_dump() | {"join_welcome_text": text}
