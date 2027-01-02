"""各玩法的卡片共用的文字与按钮。"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from telethon import Button

from core.telegram_message import TelegramMessage
from core.time_utils import format_local
from models.orm import GameAwardClaimStatus, GameAwardRecord, GameRound
from services.games.common import build_game_link

type Buttons = list[list[Any]]

_MAX_MENTIONS = 10


def deadline(round_obj: GameRound) -> str:
    """本局截止的时刻。"""
    return f"`{format_local(round_obj.expires_at, '%H:%M:%S')}`"


def mention_users(user_ids: Sequence[int], names: Mapping[str, str]) -> str:
    """以顿号分隔的成员名字，点击可以打开资料；人数较多时只列出前几个。"""
    mentions = "、".join(
        TelegramMessage.render_markdown(
            t"[{names.get(str(uid)) or str(uid)}](tg://user?id={uid})"
        )
        for uid in user_ids[:_MAX_MENTIONS]
    )
    count = len(user_ids)
    return f"{mentions} 等 {count} 人" if count > _MAX_MENTIONS else mentions


def claim_note(award: GameAwardRecord) -> str:
    """激活码没能私聊送达时的提示，其余情况为空。"""
    if award.claim_status == GameAwardClaimStatus.PENDING_CLAIM:
        return "（私聊未送达，请先私聊 Bot 发送 /start 后点下方按钮补领）"
    return ""


def reward_note(award: GameAwardRecord | None) -> str:
    """接在名字后面的奖励，没有获奖时为空。"""
    if award is None:
        return ""
    return TelegramMessage.render_markdown(
        t"— **{award.reward_summary}**{claim_note(award)}"
    )


def claim_buttons(awards: Sequence[GameAwardRecord]) -> Buttons:
    """为没能私聊送达的激活码提供「补领」按钮。"""
    return [
        [
            Button.inline(
                f"📩 补领激活码 (#{award.id})", data=f"game:claim:{award.id}".encode()
            )
        ]
        for award in awards
        if award.claim_status == GameAwardClaimStatus.PENDING_CLAIM
        and award.active_code_id is not None
    ]


def page_buttons(round_obj: GameRound, label: str) -> Buttons:
    """打开小程序中本局页面的按钮；没有配置小程序地址时为空。"""
    link = build_game_link(round_obj.game_type, round_obj.id)
    return [[Button.url(label, link)]] if link else []


def ungranted_lines(state: dict[str, Any], names: Mapping[str, str]) -> list[str]:
    """获胜却没有得到奖励的人，以及原因。"""
    lines = []
    if user_ids := state.get("limit_reached_user_ids"):
        lines.append(
            f"ℹ️ {mention_users(user_ids, names)} 今日获奖次数已满，本次没有奖励。"
        )
    if user_ids := state.get("empty_pool_user_ids"):
        lines.append(
            f"ℹ️ {mention_users(user_ids, names)} 当前暂无符合账号资格的可用奖励，本次不消耗今日获奖次数。"
        )
    if user_ids := state.get("upstream_error_user_ids"):
        lines.append(
            f"⚠️ {mention_users(user_ids, names)} 因媒体服务器暂时异常未能发奖，本次不消耗今日获奖次数。"
        )
    return lines


def first_winner_line(
    state: dict[str, Any], awards: Sequence[GameAwardRecord], verb: str
) -> str:
    """抢答类玩法公布的胜者；``verb`` 为猜中或答对。"""
    user_id = state.get("winner_user_id")
    if not user_id:
        return f"本局无人{verb}，下次加油！"
    name = state.get("winner_name") or str(user_id)
    if awards:
        award = awards[0]
        return TelegramMessage.render_markdown(
            t"🏆 恭喜 [{name}](tg://user?id={user_id}) 率先{verb}，获得 **{award.reward_summary}**！{claim_note(award)}"
        )
    note = str(state.get("winner_no_reward_note") or "")
    return TelegramMessage.render_markdown(
        t"🏆 恭喜 [{name}](tg://user?id={user_id}) 率先{verb}！{note}"
    )


def ranked_award_lines(
    awards: Sequence[GameAwardRecord], names: Mapping[str, str]
) -> list[str]:
    """按名次列出获奖者、用时与奖励。"""
    lines = []
    for award in awards:
        name = names.get(str(award.user_id)) or str(award.user_id)
        seconds = (
            f"（用时 {award.elapsed_seconds:.1f}s）"
            if award.elapsed_seconds is not None
            else ""
        )
        lines.append(
            TelegramMessage.render_markdown(
                t"第 {award.rank} 名：[{name}](tg://user?id={award.user_id}){seconds} — **{award.reward_summary}**{claim_note(award)}"
            )
        )
    return lines
