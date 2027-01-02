import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio.session import AsyncSession

from core.telegram_message import TelegramMessage
from models.orm import ScoreReason
from repositories.config_repo import ConfigRepository
from repositories.telegram_repo import TelegramRepository
from services.group_members import display_name_or_id
from services.notification_renderer import (
    ScoreLeaderboardEntry,
    ScoreSettlementReportPayload,
)
from services.result import Result


@dataclass
class MessageTrackingState:
    last_user_id: int = 0
    consecutive_count: int = 0
    # 当前这一轮连续发言是否已经计过分；换人发言后重新开始
    is_run_counted: bool = False
    last_counted_at: dict[int, datetime] = field(default_factory=dict)
    message_counts: dict[int, int] = field(default_factory=dict)

    def clear_user(self, user_id: int) -> int:
        """成员被警告时清空其尚未结算的发言，返回清空的条数。"""
        return self.message_counts.pop(user_id, 0)


async def save_message_counts(
    session: AsyncSession, state: MessageTrackingState
) -> None:
    """停机时保存尚未结算的发言条数，否则重启会清空上次结算以来的发言积分。"""
    if state.message_counts:
        await ConfigRepository(session).set_settings(
            ConfigRepository.KEY_MESSAGE_COUNTS, json.dumps(state.message_counts)
        )


async def restore_message_counts(
    session: AsyncSession, state: MessageTrackingState
) -> None:
    """启动时取回停机前的发言条数，并清除保存的内容，避免重复计入。"""
    saved = ConfigRepository.get_state(ConfigRepository.KEY_MESSAGE_COUNTS)
    if not saved:
        return
    await ConfigRepository(session).set_settings(
        ConfigRepository.KEY_MESSAGE_COUNTS, ""
    )
    for user_id, count in json.loads(saved).items():
        state.message_counts[int(user_id)] = (
            state.message_counts.get(int(user_id), 0) + count
        )


@dataclass
class SettlementResult:
    """结算结果"""

    total_score_settled: int
    user_score_changes: dict[int, int] = field(default_factory=dict)


class ScoreService:
    def __init__(self, session: AsyncSession, state: MessageTrackingState) -> None:
        self.state = state
        self.config_repo = ConfigRepository(session)
        self.telegram_repo = TelegramRepository(session)

    async def process_message(
        self,
        user_id: int,
        admin_ids: list | set,
        count_score: bool = True,
        *,
        client: Any,
        sent_at: datetime,
    ) -> Result | None:
        """处理群聊用户消息，按需累计发言积分并检测连续刷屏行为。

        Args:
            user_id: 发送消息的 Telegram 用户 ID。
            admin_ids: 管理员 ID 列表或集合。
            count_score: 调用方判定的是否允许计分标记（如过滤水贴或已关闭群聊积分）。
            client: Telegram 客户端，仅在警告时用于查询昵称。
            sent_at: 消息的发送时间，用于判断是否到了计分间隔。

        Returns:
            仅在触发连续刷屏警告门槛时返回带警告文案的 ``Result``，否则返回 ``None``。

        副作用：更新内存连续发言计数；超过刷屏阈值时调用仓储记录警告。
        """
        if self.state.last_user_id != user_id:
            self.state.last_user_id = user_id
            self.state.consecutive_count = 1
            self.state.is_run_counted = False
        elif user_id not in admin_ids:
            self.state.consecutive_count += 1

        points_cfg = self.config_repo.get_points_config()
        # 即使直调服务，也需受总开关与群聊发言积分开关控制
        if (
            count_score
            and user_id not in admin_ids
            and self.config_repo.is_points_feature_enabled(
                ConfigRepository.KEY_ENABLE_POINTS_CHAT
            )
        ):
            self._count_message(
                user_id,
                sent_at,
                interval=timedelta(
                    seconds=points_cfg["points_message_interval_seconds"]
                ),
            )

        spam_threshold = int(points_cfg["points_spam_threshold"])
        if spam_threshold > 0 and self.state.consecutive_count > spam_threshold:
            # 重置状态以防止重复处罚
            self.state.consecutive_count = 0

            return await self.warn_member(
                user_id,
                client=client,
                penalty_switch=ConfigRepository.KEY_ENABLE_POINTS_SPAM,
                reason="刷屏行为",
                detail="刷屏",
            )

        return None

    def _count_message(
        self, user_id: int, sent_at: datetime, *, interval: timedelta
    ) -> None:
        """累计一条计分的发言：连续发言只计一条，且距上次计分不短于 ``interval``。"""
        if self.state.is_run_counted:
            return
        last_counted_at = self.state.last_counted_at.get(user_id)
        if last_counted_at is not None and sent_at - last_counted_at < interval:
            return
        self.state.is_run_counted = True
        self.state.last_counted_at[user_id] = sent_at
        self.state.message_counts[user_id] = (
            self.state.message_counts.get(user_id, 0) + 1
        )

    async def warn_member(
        self,
        user_id: int,
        *,
        client: Any,
        penalty_switch: str,
        reason: str,
        detail: str,
    ) -> Result:
        """自动警告群成员一次并清空其尚未结算的发言，返回要发到群里的提示。

        Args:
            user_id: 被警告的成员。
            client: Telegram 客户端，用于查询昵称；查不到时显示 ID。
            penalty_switch: 控制是否连带扣分的开关；它与积分总开关都开启时才扣分。
            reason: 群内提示显示的原因。
            detail: 写入积分明细的说明。
        """
        has_penalty = self.config_repo.is_points_feature_enabled(penalty_switch)
        if has_penalty:
            user = await self.telegram_repo.update_warn_and_score(
                user_id, detail=detail
            )
        else:
            user = await self.telegram_repo.update_warn_only(user_id)
        cleared = self.state.clear_user(user_id)
        name = await display_name_or_id(client, user_id)
        score_line = f"\n当前积分: **{int(user.score)}**" if has_penalty else ""
        if cleared:
            score_line += f"\n尚未结算的 {cleared} 条发言不再计入积分。"
        return Result(
            success=True,
            message=TelegramMessage.render_markdown(t"""\
                用户 [{name}](tg://user?id={user_id}) 由于{reason}已被警告一次。

                当前警告次数: **{user.warning_count}**{score_line:raw}
            """),
        )

    @staticmethod
    def _calculate_distribution(counts: dict[int, int]) -> dict[int, int]:
        """按设置的方式把计分的发言条数换算为积分，每人不超过单次结算上限。

        ``count`` 方式每条 1 分。``share`` 方式限定发放总量，总量随当次发言的人数增加：
        全群条数不超过总量时仍是每条 1 分，超过后按各人条数的占比分，舍去小数，
        不足 1 分的按 1 分算。
        """
        points_cfg = ConfigRepository.get_points_config()
        cap = points_cfg["points_message_daily_cap"]
        scores = counts
        if points_cfg["points_message_mode"] == "share":
            per_speaker = points_cfg["points_message_pool_per_speaker"]
            pool = points_cfg["points_message_pool"] + per_speaker * len(counts)
            total = sum(counts.values())
            scores = {
                user_id: min(count, max(1, pool * count // total))
                for user_id, count in counts.items()
            }
        return {
            user_id: score
            for user_id, earned in scores.items()
            if (score := min(earned, cap)) > 0
        }

    async def settle_and_clear_scores(self) -> SettlementResult | None:
        """结算每日群聊发言积分并清理统计队列。

        Returns:
            成功发放积分时返回 ``SettlementResult``；若无待结算计数或开关已关闭则返回 ``None``。

        副作用：开关放行时批量累加用户积分并清空计数队列；开关关闭时直接清空暂存计数不发分。
        """
        # 在首个 await 之前整体取走计数：并发结算不会重复发放，结算期间的新消息计入下一轮
        counts = dict(self.state.message_counts)
        self.state.message_counts.clear()
        try:
            if not self.config_repo.is_points_feature_enabled(
                ConfigRepository.KEY_ENABLE_POINTS_CHAT
            ):
                return None
            score_deltas = self._calculate_distribution(counts)
            if not score_deltas:
                return None
            await self.telegram_repo.batch_update_scores(
                score_deltas, reason=ScoreReason.CHAT
            )
        except BaseException:
            for user_id, count in counts.items():
                self.state.message_counts[user_id] = (
                    self.state.message_counts.get(user_id, 0) + count
                )
            raise

        return SettlementResult(
            total_score_settled=sum(score_deltas.values()),
            user_score_changes=score_deltas,
        )


async def build_score_settlement_payload(
    score_service: ScoreService,
    client: Any,
    result: SettlementResult | None,
    *,
    is_manual: bool,
) -> ScoreSettlementReportPayload:
    """根据结算结果与总榜数据构造强类型社区积分结算播报载荷。

    Args:
        score_service: 积分服务实例（用于查询总榜前 10 名用户）。
        client: Telethon 客户端包装或测试替身（用于解析用户显示名称）。
        result: 本次结算结果；为 ``None`` 时生成“今日无活跃积分变动”空报。
        is_manual: 是否由管理员 ``/settle`` 手动触发。

    Returns:
        ``ScoreSettlementReportPayload`` 强类型载荷实例。
    """
    if result is None:
        return ScoreSettlementReportPayload(
            total_score_settled=0,
            daily_top=(),
            overall_top=(),
            is_manual=is_manual,
        )

    # 构建今日积分飙升榜 (Top 10)
    sorted_changes = sorted(
        result.user_score_changes.items(), key=lambda item: item[1], reverse=True
    )[:10]
    daily_top: list[ScoreLeaderboardEntry] = []
    for uid, score_change in sorted_changes:
        daily_top.append(
            ScoreLeaderboardEntry(
                user_id=uid,
                user_name=await display_name_or_id(client, uid),
                score=int(score_change),
            )
        )

    # 构建积分总榜 (Top 10)
    top_users = await score_service.telegram_repo.get_top_users(10)
    overall_top: list[ScoreLeaderboardEntry] = []
    for user in top_users:
        overall_top.append(
            ScoreLeaderboardEntry(
                user_id=user.id,
                user_name=await display_name_or_id(client, user.id),
                score=int(user.score),
            )
        )

    return ScoreSettlementReportPayload(
        total_score_settled=int(result.total_score_settled),
        daily_top=tuple(daily_top),
        overall_top=tuple(overall_top),
        is_manual=is_manual,
    )
