"""小游戏的共用常量、掉落计数与定时任务标识。"""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from fastapi import FastAPI

from core.config import get_settings
from models.orm import (
    GameType,
)
from services.games.memory_board import MemoryBoard

# 游戏局单次超时与阶段任务前缀（挂载在 APScheduler 内存 JobStore）
GAME_TIMEOUT_JOB_PREFIX = "game_round_timeout_"
GAME_STAGE_JOB_PREFIX = "game_round_stage_"
GAME_TYPE_LABELS: dict[str, str] = {
    GameType.CHEST: "拼手气开宝箱",
    GameType.QUIZ: "影视片库竞猜",
    GameType.BOMB: "数字炸弹",
    GameType.SUDOKU: "数独挑战",
    GameType.BOSS: "全群打 Boss",
    GameType.RIDDLE: "脑筋急转弯",
    GameType.ORDER: "影视排序",
    GameType.MEMORY: "海报翻牌",
}
# 在小程序中进行的玩法，没有配置小程序地址时不能使用
PAGE_GAMES = frozenset({GameType.SUDOKU, GameType.ORDER, GameType.MEMORY})
RewardTier = Literal["grand", "standard", "bronze", "participation"]


def rank_tier(rank: int) -> RewardTier:
    """按名次发奖的玩法中，第一、第二和之后各名对应的档位。"""
    return "grand" if rank == 1 else "standard" if rank == 2 else "bronze"


@dataclass
class TopicDropBucket:
    """单个话题（普通群以 ``None`` 为键）独立的聊天掉落内存累计状态。"""

    valid_message_count: int = 0
    active_user_ids: set[int] = field(default_factory=set)
    last_counted_user_id: int | None = None
    last_triggered_at: datetime | None = None

    def reset_counter(self) -> None:
        """清空当前话题的有效消息计数与活跃发言人集合（保留最近触发时间戳）。"""
        self.valid_message_count = 0
        self.active_user_ids.clear()
        self.last_counted_user_id = None


@dataclass
class ChatDropState:
    """驻留内存的聊天掉落分话题计数器、活跃局标记、卡片编辑节流与单群互斥锁（不写 SQLite）。"""

    last_round_ended_at: datetime | None = None
    has_active_round: bool = False
    # 进行中的卡片所在的话题、上次发送的时间，以及此后同一话题里的新消息数
    card_topic_id: int | None = None
    card_sent_at: float = 0.0
    messages_below_card: int = 0
    is_card_moving: bool = False
    is_card_refreshing: bool = False
    topic_buckets: dict[int | None, TopicDropBucket] = field(default_factory=dict)
    last_card_edit_at: dict[int, float] = field(default_factory=dict)
    quiz_images: dict[int, bytes] = field(default_factory=dict)
    # 排序与翻牌用到的海报，结束后仍保留，供打开着的页面显示；下一局开始时清空
    posters: dict[int, list[bytes]] = field(default_factory=dict)
    # 翻牌中每个人各自的牌面，以用户 ID 为键
    memory_boards: dict[int, MemoryBoard] = field(default_factory=dict)
    round_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def get_topic_bucket(self, topic_id: int | None) -> TopicDropBucket:
        """获取或初始化指定话题的独立掉落计数桶。"""
        bucket = self.topic_buckets.get(topic_id)
        if bucket is None:
            bucket = TopicDropBucket()
            self.topic_buckets[topic_id] = bucket
        return bucket


def get_or_create_chat_drop_state(app: FastAPI) -> ChatDropState:
    """获取或延迟初始化挂载于 ``app.state`` 的内存热态聊天掉落追踪器。"""
    state = getattr(app.state, "chat_drop_state", None)
    if not isinstance(state, ChatDropState):
        state = ChatDropState()
        app.state.chat_drop_state = state
    return state


def extract_message_topic_id(message: Any) -> int | None:
    """从 Telethon 消息对象安全提取 Forum Topic ID（普通群或 General 话题返回 ``None``）。"""
    reply_to = getattr(message, "reply_to", None)
    if reply_to is None:
        return None
    if getattr(reply_to, "forum_topic", False):
        top_id = getattr(reply_to, "reply_to_top_id", None)
        if isinstance(top_id, int) and top_id > 0:
            return top_id
        msg_id = getattr(reply_to, "reply_to_msg_id", None)
        if isinstance(msg_id, int) and msg_id > 0:
            return msg_id
    return None


def is_webapp_configured() -> bool:
    """是否配置了小程序地址与 Bot 用户名，两者都有才能从群里打开小程序。"""
    settings = get_settings()
    clean_bot_name = (settings.telegram_bot_name or "").lstrip("@").strip()
    webapp_url = (settings.telegram_webapp_url or "").strip()
    return bool(clean_bot_name and webapp_url)


def build_game_link(game_type: str, round_id: int) -> str | None:
    """打开小程序中某一局页面的链接；没有配置小程序时返回 ``None``。"""
    if not is_webapp_configured():
        return None
    clean_bot_name = (get_settings().telegram_bot_name or "").lstrip("@").strip()
    return f"https://t.me/{clean_bot_name}?startapp={game_type}_{round_id}"


def game_timeout_job_id(round_id: int) -> str:
    """生成指定游戏局超时自动结算任务的 APScheduler 任务 ID。"""
    return f"{GAME_TIMEOUT_JOB_PREFIX}{round_id}"


def game_stage_job_id(round_id: int, stage: int) -> str:
    """生成指定游戏局阶段线索推送任务的 APScheduler 任务 ID。"""
    return f"{GAME_STAGE_JOB_PREFIX}{round_id}_{stage}"


def remove_game_round_jobs(scheduler: Any, round_id: int) -> None:
    """移除指定游戏局关联的全部内存定时任务（超时结算与阶段线索）。"""
    if scheduler is None:
        return
    job_ids = [game_timeout_job_id(round_id)] + [
        game_stage_job_id(round_id, s) for s in (2, 3)
    ]
    for jid in job_ids:
        with contextlib.suppress(Exception):
            # 指定 memory 避免对持久化 JobStore 做同步 SQL 查询
            if scheduler.get_job(jid, jobstore="memory") is not None:
                scheduler.remove_job(jid, jobstore="memory")


def parse_json_dict(raw: str | None) -> dict[str, Any]:
    """安全反序列化 JSON 字典，异常或非字典时返回空字典。"""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError, TypeError, ValueError:
        return {}
