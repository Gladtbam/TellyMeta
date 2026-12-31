"""发放抽奖的奖品，保证同一份奖品不会发两次。"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

from fastapi import FastAPI
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from core.telegram_message import TelegramMessage
from core.time_utils import format_local, utc_now
from models.giveaways import CODE_PRIZES, PrizeCodeDto
from models.orm import ActiveCode, PrizeKind, PrizeStatus, ScoreReason
from repositories.code_repo import CodeRepository
from repositories.lottery_repo import LotteryRepository, Win
from repositories.score_repo import ScoreRepository
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from services.notification_renderer import SelfActionReceiptPayload
from services.notification_service import NotificationService
from services.reward_service import CommunityRewardService, GrantedReward

INTERRUPTED = "发放中断，请先核对该成员的媒体账号，再决定是否重新发放"
_UNAVAILABLE = "没有可以发放的媒体账号，或媒体服务器暂时异常"
_SERVER_GONE = "媒体服务器已停用或删除"
_LOG_CONTEXT = "抽奖奖品恢复媒体账号"


@dataclass(frozen=True, slots=True)
class _Prize:
    """待发放奖品的快照；发放过程中会提交事务，不能依赖数据库对象。"""

    winner_id: int
    user_id: int
    kind: PrizeKind
    label: str
    amount: int
    server_id: int | None
    title: str

    @classmethod
    def from_win(cls, win: Win) -> _Prize:
        return cls(
            winner_id=win.winner.id,
            user_id=win.winner.user_id,
            kind=PrizeKind(win.prize.kind),
            label=win.prize.label,
            amount=win.prize.amount,
            server_id=win.prize.server_id,
            title=win.lottery.title,
        )


def describe_code(code: ActiveCode, server_name: str) -> str:
    """激活码的说明，不含激活码本身。"""
    name = "注册码" if code.type == "signup" else "续期码"
    return f"{server_name} {name}，有效期至 {format_local(code.expires_at, '%Y-%m-%d')}"


class PrizeDelivery:
    """发放奖品并私聊通知中奖者。"""

    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
        self.session = session
        self.repo = LotteryRepository(session)

    async def deliver(
        self, winner_id: int, *, expected: Collection[PrizeStatus]
    ) -> PrizeStatus | None:
        """发放一份奖品并通知中奖者。

        Args:
            winner_id: 中奖记录的编号。
            expected: 允许发放的当前状态，用于防止重复发放。

        Returns:
            发放后的状态；不存在或当前状态不允许发放时返回 ``None``。
        """
        wins = await self.repo.list_wins(winner_id=winner_id)
        if not wins or wins[0].winner.status not in expected:
            return None
        prize = _Prize.from_win(wins[0])
        if prize.kind == PrizeKind.CUSTOM:
            status = await self._finish(prize, PrizeStatus.MANUAL, expected=expected)
        elif prize.kind == PrizeKind.POINTS:
            status = await self._deliver_points(prize, expected)
        elif prize.kind in CODE_PRIZES:
            status = await self._deliver_code(prize, expected)
        else:
            status = await self._deliver_to_account(prize, expected)
        if status is not None:
            await self._notify_winner(prize.winner_id)
        return status

    async def read_code(self, winner_id: int, user_id: int) -> PrizeCodeDto | str:
        """返回本人抽中的激活码；不能领取时返回原因。"""
        wins = await self.repo.list_wins(winner_id=winner_id, user_id=user_id)
        code_id = wins[0].winner.active_code_id if wins else None
        code = await self.session.get(ActiveCode, code_id) if code_id else None
        if code is None:
            return "没有找到您的激活码。"
        if code.used_at is not None:
            return "这个激活码已经使用过了。"
        if code.expires_at <= utc_now():
            return "这个激活码已经过期。"
        server = await ServerRepository(self.session).get_by_id(code.server_id)
        return PrizeCodeDto(
            code=code.code, message=describe_code(code, server.name if server else "")
        )

    async def _deliver_points(
        self, prize: _Prize, expected: Collection[PrizeStatus]
    ) -> PrizeStatus | None:
        await TelegramRepository(self.session).get_or_create(prize.user_id)
        # 状态与余额在同一事务中更新，中途退出时两者都不会生效
        if not await self.repo.update_winner(
            prize.winner_id, PrizeStatus.DELIVERED, expected=expected
        ):
            await self.session.rollback()
            return None
        await ScoreRepository(self.session).change(
            prize.user_id, prize.amount, reason=ScoreReason.LOTTERY, detail=prize.title
        )
        await self.session.commit()
        return PrizeStatus.DELIVERED

    async def _deliver_code(
        self, prize: _Prize, expected: Collection[PrizeStatus]
    ) -> PrizeStatus | None:
        server = (
            await ServerRepository(self.session).get_by_id(prize.server_id)
            if prize.server_id is not None
            else None
        )
        if server is None or not server.is_enabled:
            return await self._finish(
                prize, PrizeStatus.FAILED, expected=expected, detail=_SERVER_GONE
            )
        code = await CodeRepository(self.session).add(
            "signup" if prize.kind == PrizeKind.SIGNUP_CODE else "renew",
            server.code_expiry_days,
            server.id,
        )
        return await self._finish(
            prize, PrizeStatus.DELIVERED, expected=expected, active_code_id=code.id
        )

    async def _deliver_to_account(
        self, prize: _Prize, expected: Collection[PrizeStatus]
    ) -> PrizeStatus | None:
        """延长有效期与发放流量包会自行提交事务，因此先标记为正在发放。

        发放途中程序退出时无法确定是否已经生效，启动后标为失败，交给管理员核对。
        """
        if (
            await self._finish(prize, PrizeStatus.DELIVERING, expected=expected)
        ) is None:
            return None
        granted: GrantedReward | None = None
        failure = _UNAVAILABLE
        try:
            granted = await self._grant_to_account(prize)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            await self.session.rollback()
            logger.exception("发放抽奖奖品 {} 失败: {}", prize.winner_id, exc)
            failure = INTERRUPTED
        return await self._finish(
            prize,
            PrizeStatus.DELIVERED if granted else PrizeStatus.FAILED,
            expected=(PrizeStatus.DELIVERING,),
            detail=granted.summary_text if granted else failure,
        )

    async def _grant_to_account(self, prize: _Prize) -> GrantedReward | None:
        service = CommunityRewardService(self.app, self.session)
        eligibility = await service.collect_eligibility(prize.user_id)
        if prize.kind == PrizeKind.EXTEND:
            return await service.grant_extend(
                eligibility, extend_days=prize.amount, log_context=_LOG_CONTEXT
            )
        return await service.grant_traffic_pack(
            eligibility,
            traffic_pack_ratio=prize.amount / 100,
            log_context=_LOG_CONTEXT,
        )

    async def _finish(
        self,
        prize: _Prize,
        status: PrizeStatus,
        *,
        expected: Collection[PrizeStatus],
        detail: str = "",
        active_code_id: int | None = None,
    ) -> PrizeStatus | None:
        """更新发放状态并提交；状态已被改变时放弃本次发放。"""
        if not await self.repo.update_winner(
            prize.winner_id,
            status,
            expected=expected,
            detail=detail,
            active_code_id=active_code_id,
        ):
            await self.session.rollback()
            return None
        await self.session.commit()
        return status

    async def _notify_winner(self, winner_id: int) -> None:
        """私聊通知中奖者；送达不了时改为站内通知，其中不含激活码。"""
        [win] = await self.repo.list_wins(winner_id=winner_id)
        winner, prize, lottery = win
        code = (
            await self.session.get(ActiveCode, winner.active_code_id)
            if winner.active_code_id
            else None
        )
        lines = [
            TelegramMessage.render_markdown(
                t"🎉 您在「{lottery.title}」中抽中 **{prize.label}**"
            )
        ]
        if winner.status == PrizeStatus.FAILED:
            lines.append("自动发放没有成功，管理员会尽快处理。")
        elif winner.status == PrizeStatus.MANUAL:
            lines.append("请等待管理员联系您发放。")
        elif code is not None:
            server = await ServerRepository(self.session).get_by_id(code.server_id)
            description = describe_code(code, server.name if server else "")
            lines += [
                TelegramMessage.escape_markdown(description),
                f"代码：`{code.code}`",
                "请妥善保管，也可以在小程序「抽奖」中再次查看。",
            ]
        elif winner.detail:
            lines.append(TelegramMessage.escape_markdown(winner.detail))
        else:
            lines.append("已自动发放。")
        user_id = winner.user_id
        summary = f"您在「{lottery.title}」中抽中 {prize.label}，详情见小程序「抽奖」。"
        # 私聊较慢，先归还数据库连接
        await self.session.commit()
        await NotificationService(self.app).deliver_direct_dm(
            user_id=user_id,
            message="\n".join(lines),
            parse_mode="markdown",
            fallback_payload=SelfActionReceiptPayload(
                action_type="other", summary=summary
            ),
        )
