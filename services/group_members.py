"""群成员的状态与昵称；查询昵称失败不影响调用方的主流程。"""

import asyncio
import contextlib
import math
import time
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, Literal, NamedTuple

from loguru import logger
from telethon import errors
from telethon.tl.types import ChannelParticipantAdmin, ChannelParticipantCreator

from core.telegram_manager import is_muted
from core.time_utils import utc_now
from repositories.config_repo import ConfigRepository

_CACHE_SECONDS = 3600.0
_BATCH_SECONDS = 5.0

TELEGRAM_ERRORS = (errors.RPCError, ConnectionError, TimeoutError, ValueError)

type MemberState = Literal["ok", "unknown", "left", "muted"]

_MEMBER_REFUSALS: dict[MemberState, str] = {
    "unknown": "暂时无法核验您的群成员身份，请稍后再试。",
    "left": "加入群组后才能参与。",
    "muted": "您目前被禁言，不能参与。",
}


async def _query_member(app: Any, user_id: int) -> tuple[MemberState, Any | None]:
    """返回成员在群里的状态，以及 Telegram 提供的成员信息。"""
    try:
        member = await app.state.telethon_client.get_participant(user_id)
    except TELEGRAM_ERRORS as exc:
        logger.warning("无法核验用户 {} 的群成员身份: {}", user_id, exc)
        return "unknown", None
    if member is None:
        return "left", None
    participant = member.participant
    return ("muted" if is_muted(participant) else "ok"), participant


async def get_member_state(app: Any, user_id: int) -> MemberState:
    """查询成员在群里的状态；还没通过入群验证的人同样处于禁言状态。"""
    state, _ = await _query_member(app, user_id)
    return state


class Membership(NamedTuple):
    """成员在群里的状态与入群时间；时间未知时为 ``None``。"""

    state: MemberState
    joined_at: datetime | None


def _read_joined_at(participant: Any | None) -> datetime | None:
    # 管理员的日期是任命的时间，群主没有日期
    if isinstance(participant, (ChannelParticipantAdmin, ChannelParticipantCreator)):
        return None
    return getattr(participant, "date", None)


async def get_membership(app: Any, user_id: int) -> Membership:
    """查询成员在群里的状态与入群时间。"""
    state, participant = await _query_member(app, user_id)
    return Membership(state, _read_joined_at(participant))


async def find_member_refusal(app: Any, user_id: int) -> str | None:
    """返回不能参加群活动的原因：不在群里、被禁言，或还没通过入群验证。"""
    return _MEMBER_REFUSALS.get(await get_member_state(app, user_id))


async def find_reward_refusal(app: Any, user_id: int) -> str | None:
    """返回不能领取群内奖励的原因：不能参加群活动，或入群还没满规定的天数。"""
    state, participant = await _query_member(app, user_id)
    if refusal := _MEMBER_REFUSALS.get(state):
        return refusal
    days = ConfigRepository.get_policy_config()["newcomer_wait_days"]
    if not days or user_id in app.state.admin_ids:
        return None
    joined_at = _read_joined_at(participant)
    if joined_at is None:
        return None
    left = joined_at + timedelta(days=days) - utc_now()
    if left <= timedelta():
        return None
    hours = math.ceil(left.total_seconds() / 3600)
    wait = f"{math.ceil(hours / 24)} 天" if hours > 24 else f"{hours} 小时"
    return f"入群满 {days} 天后才能参与，您还需要等 {wait}。"


async def _query(client: Any, user_id: int | None, *, need_username: bool) -> str:
    if client is None or user_id is None:
        return ""
    try:
        name = await client.get_user_name(user_id, need_username=need_username)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.debug("查询 Telegram 用户 {} 名称失败: {}", user_id, exc)
        return ""
    return name.strip() if isinstance(name, str) else ""


def _client(app: Any) -> Any:
    return getattr(getattr(app, "state", None), "telethon_client", None)


async def resolve_tg_display_name(app: Any, user_id: int | None) -> str:
    """返回 Telegram 昵称；客户端不可用或查询失败时返回空字符串。"""
    return await _query(_client(app), user_id, need_username=False)


async def resolve_tg_username(app: Any, user_id: int | None) -> str:
    """返回 Telegram 用户名；未设置用户名或查询失败时返回空字符串。"""
    return await _query(_client(app), user_id, need_username=True)


async def display_name_or_id(client: Any, user_id: int) -> str:
    """返回 Telegram 昵称；查不到时以 ID 代替。"""
    return await _query(client, user_id, need_username=False) or str(user_id)


async def resolve_tg_display_names(app: Any, user_ids: Sequence[int]) -> list[str]:
    """批量查询 Telegram 昵称；无法及时查到时以 ID 代替。

    查到的昵称缓存一小时，避免频繁打开榜单等页面时触发 Telegram 限流。
    """
    cache: dict[int, tuple[str, float]] | None = getattr(
        app.state, "_tg_display_names", None
    )
    if cache is None:
        cache = app.state._tg_display_names = {}
    now = time.monotonic()

    async def refresh(user_id: int) -> None:
        if name := await resolve_tg_display_name(app, user_id):
            cache[user_id] = (name, now + _CACHE_SECONDS)

    expired = [uid for uid in user_ids if cache.get(uid, ("", 0.0))[1] <= now]
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(_BATCH_SECONDS):
            await asyncio.gather(*map(refresh, expired))
    return [cache.get(uid, (f"ID {uid}", 0.0))[0] for uid in user_ids]
