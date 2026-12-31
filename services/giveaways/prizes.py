"""奖品的名称与发放；抽奖的同一份奖品不会发两次。"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass

from fastapi import FastAPI
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from core.telegram_message import TelegramMessage
from core.time_utils import format_local, utc_now
from models.giveaways import CODE_PRIZES, PrizeCodeDto
from models.orm import (
    ActiveCode,
    PrizeKind,
    PrizeStatus,
    ScoreReason,
    ServerInstance,
)
from repositories.code_repo import CodeRepository
from repositories.lottery_repo import LotteryRepository, Win
from repositories.score_repo import ScoreRepository
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from services.notification_renderer import SelfActionReceiptPayload
from services.notification_service import NotificationService
from services.reward_service import CommunityRewardService, GrantedReward

INTERRUPTED = "发放中断，请先核对该成员的媒体账号，再决定是否重新发放"
UNAVAILABLE = "没有可以发放的媒体账号，或媒体服务器暂时异常"
_SERVER_GONE = "媒体服务器已停用或删除"
_CODE_NAMES = {PrizeKind.SIGNUP_CODE: "注册码", PrizeKind.RENEW_CODE: "续期码"}
_CODE_TYPES = {PrizeKind.SIGNUP_CODE: "signup", PrizeKind.RENEW_CODE: "renew"}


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


def describe_prize(
    kind: str, low: int, high: int | None = None, *, server_name: str = ""
) -> str:
    """返回奖品的名称。

    Args:
        kind: 奖品类型。
        low: 积分数、延长的天数，或相对单份流量包的百分比。
        high: 数量随机时的上限；缺省表示数量固定。
        server_name: 激活码所属的媒体服务器。
    """
    if kind in CODE_PRIZES:
        return f"{server_name} {_CODE_NAMES[PrizeKind(kind)]}"
    scale = 100 if kind == PrizeKind.TRAFFIC else 1
    amount = f"{low / scale:g}" if scale > 1 else str(low)
    if high is not None and high != low:
        amount += f"～{high / scale:g}" if scale > 1 else f"～{high}"
    if kind == PrizeKind.EXTEND:
        return f"延长有效期 {amount} 天"
    if kind == PrizeKind.TRAFFIC:
        return f"流量包 {amount} 份"
    return f"{amount} 积分"


async def create_code(session: AsyncSession, kind: str, server: ServerInstance) -> int:
    """在当前事务中创建一个激活码，返回编号，由调用方提交。"""
    code = await CodeRepository(session).add(
        _CODE_TYPES[PrizeKind(kind)], server.code_expiry_days, server.id
    )
    return code.id


async def grant_to_account(
    app: FastAPI,
    session: AsyncSession,
    user_id: int,
    kind: str,
    amount: int,
    *,
    log_context: str,
) -> GrantedReward | None:
    """延长成员的媒体账号，或发放流量包；会自行提交事务。

    Returns:
        没有可以发放的账号，或媒体服务器异常而没有生效时返回 ``None``。
    """
    service = CommunityRewardService(app, session)
    eligibility = await service.collect_eligibility(user_id)
    if kind == PrizeKind.EXTEND:
        return await service.grant_extend(
            eligibility, extend_days=amount, log_context=log_context
        )
    return await service.grant_traffic_pack(
        eligibility, traffic_pack_ratio=amount / 100, log_context=log_context
    )


async def _describe_code(session: AsyncSession, code: ActiveCode) -> str:
    """激活码的说明，不含激活码本身。"""
    server = await ServerRepository(session).get_by_id(code.server_id)
    name = "注册码" if code.type == "signup" else "续期码"
    expires = format_local(code.expires_at, "%Y-%m-%d")
    return f"{server.name if server else ''} {name}，有效期至 {expires}"


async def read_code(session: AsyncSession, code_id: int | None) -> PrizeCodeDto | str:
    """返回激活码；不能使用时返回原因。调用方需要先确认激活码属于本人。"""
    code = await session.get(ActiveCode, code_id) if code_id else None
    if code is None:
        return "没有找到您的激活码。"
    if code.used_at is not None:
        return "这个激活码已经使用过了。"
    if code.expires_at <= utc_now():
        return "这个激活码已经过期。"
    return PrizeCodeDto(code=code.code, message=await _describe_code(session, code))


async def render_code(session: AsyncSession, code: ActiveCode, page: str) -> list[str]:
    """私聊消息中的激活码；``page`` 是能再次查看的小程序页面。"""
    return [
        TelegramMessage.escape_markdown(await _describe_code(session, code)),
        f"代码：`{code.code}`",
        f"请妥善保管，也可以在小程序「{page}」中再次查看。",
    ]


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
        return await read_code(
            self.session, wins[0].winner.active_code_id if wins else None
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
        code_id = await create_code(self.session, prize.kind, server)
        return await self._finish(
            prize, PrizeStatus.DELIVERED, expected=expected, active_code_id=code_id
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
        failure = UNAVAILABLE
        try:
            granted = await grant_to_account(
                self.app,
                self.session,
                prize.user_id,
                prize.kind,
                prize.amount,
                log_context="抽奖奖品恢复媒体账号",
            )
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
            lines += await render_code(self.session, code, "抽奖")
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
