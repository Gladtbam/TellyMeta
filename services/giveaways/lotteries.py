"""群抽奖：发起、参加、开奖与公布结果。"""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Sequence
from datetime import timedelta
from secrets import SystemRandom
from typing import NamedTuple

from fastapi import FastAPI
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import async_session
from core.job_store import schedule_once
from core.task_utils import create_background_task
from core.telegram_message import TelegramMessage
from core.time_utils import format_local, utc_now
from models.giveaways import (
    ACCOUNT_PRIZES,
    LotteriesResponse,
    LotteryCreatedResponse,
    LotteryCreateDto,
    LotteryDetailDto,
    LotteryDto,
    LotteryPrizeDto,
    LotteryPrizeInput,
    LotteryWinDto,
    LotteryWinnerDto,
)
from models.orm import (
    MEDIA_SERVER_TYPES,
    GiveawayAudience,
    GiveawayStatus,
    Lottery,
    LotteryPrize,
    LotteryWinner,
    PrizeKind,
    PrizeStatus,
)
from repositories.config_repo import ConfigRepository
from repositories.lottery_repo import LotteryRepository, Win
from repositories.server_repo import ServerRepository
from services.giveaways.common import (
    AUDIENCE_LABELS,
    Card,
    build_message_url,
    find_audience_refusal,
    get_card_updater,
    get_member_name,
    has_usable_account,
    send_to_group,
    target_chat,
    target_topic,
)
from services.giveaways.prizes import INTERRUPTED, PrizeDelivery, describe_prize
from services.group_members import find_member_refusal, get_member_state
from services.notification_service import NotificationService
from services.result import Result
from services.reward_service import CommunityRewardService

JOIN_CALLBACK = "lottery"
_DRAW_JOB = "jobs.giveaways:draw_lottery"
_MIN_DURATION = timedelta(minutes=1)
_MAX_DURATION = timedelta(days=90)
_LIST_SINCE = timedelta(days=30)
_LISTED = 20
_random = SystemRandom()


class _Entrant(NamedTuple):
    user_id: int
    name: str


def _mention(name: str, user_id: int) -> str:
    return TelegramMessage.render_markdown(t"[{name}](tg://user?id={user_id})")


def _get_draw_lock(app: FastAPI) -> asyncio.Lock:
    """开奖依次进行，避免定时任务、满员与管理员手动开奖同时处理同一次抽奖。"""
    lock = getattr(app.state, "lottery_draw_lock", None)
    if lock is None:
        lock = app.state.lottery_draw_lock = asyncio.Lock()
    return lock


async def run_draw(app: FastAPI, lottery_id: int) -> None:
    """在独立的数据库会话中开奖并发放奖品。"""
    async with async_session() as session:
        await LotteryService(app, session).draw(lottery_id)


async def _resume_delivery(app: FastAPI, lottery_ids: Sequence[int]) -> None:
    async with async_session() as session:
        for lottery_id in lottery_ids:
            await LotteryService(app, session).deliver_prizes(lottery_id)


class LotteryService:
    """抽奖的业务入口。"""

    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
        self.session = session
        self.repo = LotteryRepository(session)
        self.delivery = PrizeDelivery(app, session)

    async def create(
        self, admin_id: int, payload: LotteryCreateDto
    ) -> LotteryCreatedResponse | str:
        """发起抽奖并发到群里；失败时返回原因。"""
        now = utc_now()
        if not now + _MIN_DURATION <= payload.draw_at <= now + _MAX_DURATION:
            return "开奖时间必须在 1 分钟之后、90 天之内。"
        prizes = []
        for item in payload.prizes:
            prize = await self._build_prize(item)
            if isinstance(prize, str):
                return prize
            prizes.append(prize)
        lottery = Lottery(
            creator_id=admin_id,
            title=payload.title,
            description=payload.description,
            audience=payload.audience,
            draw_at=payload.draw_at,
            max_entrants=payload.max_entrants,
            entrant_count=0,
            status=GiveawayStatus.ACTIVE,
            chat_id=target_chat(),
            topic_id=target_topic(),
            created_at=now,
        )
        lottery_id = await self.repo.create(lottery, prizes)
        self._schedule_draw(lottery)
        message_id = await send_to_group(
            self.app,
            self._render(lottery, prizes),
            chat_id=lottery.chat_id,
            reply_to=lottery.topic_id,
        )
        if message_id is None:
            await self.repo.change_status(lottery_id, GiveawayStatus.CANCELLED)
            await self.session.commit()
            return "抽奖没能发到群里，已自动取消，请稍后重试。"
        await self.repo.set_message(lottery_id, message_id)
        # 保存消息 ID 之前可能已有人参加
        latest = await self.repo.get(lottery_id)
        if latest and latest.entrant_count:
            self.refresh_card(lottery_id)
        return LotteryCreatedResponse(id=lottery_id, message="抽奖已发到群里。")

    async def _build_prize(self, item: LotteryPrizeInput) -> LotteryPrize | str:
        """检查奖品当前能否发放，并生成群里显示的名称。"""
        server_id = None
        is_custom = item.kind == PrizeKind.CUSTOM
        label = item.name if is_custom else describe_prize(item.kind, item.amount)
        match item.kind:
            case PrizeKind.POINTS:
                if not ConfigRepository.is_points_enabled():
                    return "积分功能已关闭，不能用积分作奖品。"
            case PrizeKind.SIGNUP_CODE | PrizeKind.RENEW_CODE:
                server = await ServerRepository(self.session).get_by_id(
                    item.server_id or 0
                )
                if (
                    server is None
                    or not server.is_enabled
                    or server.server_type not in MEDIA_SERVER_TYPES
                ):
                    return "激活码所属的媒体服务器不存在或已停用。"
                server_id = server.id
                label = describe_prize(item.kind, 0, server_name=server.name)
            case PrizeKind.TRAFFIC:
                if not ConfigRepository.is_traffic_enabled():
                    return "流量统计已关闭，不能用流量包作奖品。"
        return LotteryPrize(
            kind=item.kind,
            label=label[:128],
            amount=item.amount,
            server_id=server_id,
            quantity=item.quantity,
        )

    async def join(self, lottery_id: int, user_id: int) -> Result:
        """参加抽奖，返回显示给点击者的文字。"""
        lottery = await self.repo.get(lottery_id)
        if lottery is None:
            return Result(False, "这次抽奖已经不存在了。")
        if await self.repo.has_entry(lottery_id, user_id):
            text = "您已经参加了，请等待开奖。"
            if lottery.status != GiveawayStatus.ACTIVE:
                text = "这次抽奖已经结束，结果见群里的公布。"
                self.refresh_card(lottery_id)
            return Result(False, text)
        if lottery.status == GiveawayStatus.ACTIVE:
            # 查询 Telegram 期间不占用数据库连接
            await self.session.commit()
            refusal = await find_member_refusal(
                self.app, user_id
            ) or await find_audience_refusal(self.session, user_id, lottery.audience)
            if refusal:
                return Result(False, refusal)
            name = await get_member_name(self.app, user_id)
            count = await self.repo.join(lottery_id, user_id, name)
            if count is not None:
                if count == lottery.max_entrants:
                    create_background_task(run_draw(self.app, lottery_id))
                else:
                    self.refresh_card(lottery_id)
                return Result(True, f"✅ 参加成功，您是第 {count} 位。")
        self.refresh_card(lottery_id)
        return Result(False, "来晚了，这次抽奖已经截止。")

    async def draw_now(self, lottery_id: int) -> Result:
        """由管理员提前开奖。"""
        lottery = await self.repo.get(lottery_id)
        if lottery is None or lottery.status not in (
            GiveawayStatus.ACTIVE,
            GiveawayStatus.DRAWING,
        ):
            return Result(False, "这次抽奖已经结束。")
        create_background_task(run_draw(self.app, lottery_id))
        return Result(True, "正在开奖，结果会发到群里。")

    async def cancel(self, lottery_id: int) -> Result:
        """取消尚未开奖的抽奖。"""
        is_cancelled = await self.repo.change_status(
            lottery_id, GiveawayStatus.CANCELLED
        )
        await self.session.commit()
        if not is_cancelled:
            return Result(False, "这次抽奖已经开奖或取消。")
        self.refresh_card(lottery_id)
        return Result(True, "抽奖已取消。")

    async def draw(self, lottery_id: int) -> None:
        """开奖、公布结果并发放奖品；已开奖或取消时不做任何事。

        中途退出时状态停留在正在开奖，启动后会接着处理，已抽出的名单不变。
        """
        async with _get_draw_lock(self.app):
            # 先停止参加，避免抽取期间加入的人没有机会中奖
            await self.repo.change_status(lottery_id, GiveawayStatus.DRAWING)
            await self.session.commit()
            lottery = await self.repo.get(lottery_id)
            if lottery is None or lottery.status != GiveawayStatus.DRAWING:
                return
            if not await self.repo.list_wins(lottery_id=lottery_id, limit=1):
                await self._pick_winners(lottery_id, lottery.audience)
            await self._announce(lottery_id)
            await self.repo.change_status(
                lottery_id, GiveawayStatus.FINISHED, expected=GiveawayStatus.DRAWING
            )
            await self.session.commit()
        self.refresh_card(lottery_id)
        await self.deliver_prizes(lottery_id)

    async def deliver_prizes(self, lottery_id: int) -> None:
        """发放还没有发放的奖品，并把需要人工处理的告诉发起者。"""
        wins = await self.repo.list_wins(lottery_id=lottery_id)
        for winner_id in [win.winner.id for win in wins]:
            await self._deliver_pending(winner_id)
        await self._report_to_creator(lottery_id)

    async def _deliver_pending(self, winner_id: int) -> None:
        """发放一份奖品；出错时标为失败，不影响其他中奖者。"""
        try:
            await self.delivery.deliver(winner_id, expected=(PrizeStatus.PENDING,))
        except Exception as exc:  # pylint: disable=broad-exception-caught
            await self.session.rollback()
            logger.exception("发放抽奖奖品 {} 失败: {}", winner_id, exc)
            # 已经发放、只是通知失败的，状态不再是等待发放，不受影响
            await self.repo.update_winner(
                winner_id,
                PrizeStatus.FAILED,
                expected=(PrizeStatus.PENDING,),
                detail="发放时出错，奖品没有发出，可以重新发放。",
            )
            await self.session.commit()

    async def _pick_winners(self, lottery_id: int, audience: str) -> None:
        """随机排列参加者，按奖品的顺序依次取符合条件的人。"""
        entrants = [
            _Entrant(entry.user_id, entry.name)
            for entry in await self.repo.list_entries(lottery_id)
        ]
        prizes = [
            (prize.id, PrizeKind(prize.kind), prize.quantity)
            for prize in await self.repo.list_prizes([lottery_id])
        ]
        await self.session.commit()
        _random.shuffle(entrants)
        winners = []
        for prize_id, kind, quantity in prizes:
            for _ in range(quantity):
                entrant = await self._take_entrant(entrants, kind, audience)
                if entrant is None:
                    break
                winners.append(
                    LotteryWinner(
                        lottery_id=lottery_id,
                        prize_id=prize_id,
                        user_id=entrant.user_id,
                        name=entrant.name,
                        status=PrizeStatus.PENDING,
                    )
                )
        # 检查资格时可能回滚事务，因此最后才写入
        self.session.add_all(winners)
        await self.session.commit()

    async def _take_entrant(
        self, entrants: list[_Entrant], kind: PrizeKind, audience: str
    ) -> _Entrant | None:
        """取出排在最前、能领这种奖品的人；已不符合参加资格的人从名单中移除。"""
        for entrant in list(entrants):
            state = await get_member_state(self.app, entrant.user_id)
            # 暂时查不到状态时按参加时的资格处理
            is_qualified = state in ("ok", "unknown") and (
                audience != GiveawayAudience.MEDIA
                or await has_usable_account(self.session, entrant.user_id)
            )
            if not is_qualified:
                entrants.remove(entrant)
            elif kind not in ACCOUNT_PRIZES or await self._can_use(
                entrant.user_id, kind
            ):
                entrants.remove(entrant)
                return entrant
        return None

    async def _can_use(self, user_id: int, kind: PrizeKind) -> bool:
        eligibility = await CommunityRewardService(
            self.app, self.session
        ).collect_eligibility(user_id)
        targets = (
            eligibility.extend_targets
            if kind == PrizeKind.EXTEND
            else eligibility.traffic_targets
        )
        return bool(targets)

    async def _announce(self, lottery_id: int) -> None:
        """在群里公布中奖名单，作为抽奖卡片的回复。"""
        lottery = await self.repo.get(lottery_id)
        wins = await self.repo.list_wins(lottery_id=lottery_id)
        if lottery is None or not wins:
            return
        by_prize: dict[str, list[str]] = {}
        for win in wins:
            by_prize.setdefault(win.prize.label, []).append(
                _mention(win.winner.name, win.winner.user_id)
            )
        lines = [
            TelegramMessage.render_markdown(t"🎉 **{lottery.title} 开奖了！**"),
            f"共 {lottery.entrant_count} 人参加，{len(wins)} 人中奖",
            "",
        ]
        for label, names in by_prize.items():
            lines.append(TelegramMessage.render_markdown(t"**{label}**"))
            lines += ["、".join(names), ""]
        lines.append("奖品详情见 Bot 私聊，也可以在小程序「抽奖」中查看。")
        await self.session.commit()
        await send_to_group(
            self.app,
            Card("\n".join(lines)),
            chat_id=lottery.chat_id,
            reply_to=lottery.message_id or lottery.topic_id,
        )

    async def _report_to_creator(self, lottery_id: int) -> None:
        """有奖品需要人工处理或没有抽出时，私聊告诉发起抽奖的管理员。"""
        lottery = await self.repo.get(lottery_id)
        wins = await self.repo.list_wins(lottery_id=lottery_id)
        if lottery is None:
            return
        sections = {
            PrizeStatus.MANUAL: "请您发放以下奖品：",
            PrizeStatus.FAILED: "以下奖品没有发放成功：",
        }
        lines = [TelegramMessage.render_markdown(t"🎁 **{lottery.title}** 已开奖")]
        for status, title in sections.items():
            matched = [win for win in wins if win.winner.status == status]
            if not matched:
                continue
            lines += ["", title]
            for win in matched:
                label = TelegramMessage.escape_markdown(win.prize.label)
                lines.append(
                    f"{_mention(win.winner.name, win.winner.user_id)}：{label}"
                )
        if len(lines) > 1:
            lines += ["", "请到小程序「抽奖」中处理。"]
        won = Counter(win.prize.id for win in wins)
        # 没有人参加时，群里的卡片已经写明
        unclaimed = lottery.entrant_count and [
            f"{TelegramMessage.escape_markdown(prize.label)} × {left}"
            for prize in await self.repo.list_prizes([lottery_id])
            if (left := prize.quantity - won[prize.id]) > 0
        ]
        if unclaimed:
            lines += ["", "以下奖品没有抽出，因为没有更多符合领取条件的人："]
            lines += unclaimed
        if len(lines) == 1:
            return
        await self.session.commit()
        await NotificationService(self.app).deliver_direct_dm(
            user_id=lottery.creator_id,
            message="\n".join(lines),
            parse_mode="markdown",
            skip_inbox_fallback=True,
        )

    async def retry_prize(self, winner_id: int) -> Result:
        """重新发放失败的奖品。"""
        status = await self.delivery.deliver(winner_id, expected=(PrizeStatus.FAILED,))
        if status is None:
            return Result(False, "这份奖品不需要重新发放。")
        if status == PrizeStatus.FAILED:
            return Result(False, "仍然没有发放成功，请查看原因或改为自行发放。")
        return Result(True, "奖品已重新发放。")

    async def mark_delivered(self, winner_id: int) -> Result:
        """管理员自行发放后标记为已发放。"""
        is_updated = await self.repo.update_winner(
            winner_id,
            PrizeStatus.DELIVERED,
            expected=(PrizeStatus.MANUAL, PrizeStatus.FAILED),
            detail="由管理员发放",
        )
        await self.session.commit()
        if not is_updated:
            return Result(False, "这份奖品已经处理过了。")
        return Result(True, "已标记为发放完成。")

    async def recover(self) -> None:
        """启动时重新登记开奖任务，并继续处理停机时没有完成的开奖与发放。"""
        interrupted = await self.repo.fail_interrupted(INTERRUPTED)
        if interrupted:
            logger.warning(
                "有 {} 份抽奖奖品在上次停机时发放到一半，请管理员核对",
                len(interrupted),
            )
        for lottery in await self.repo.list_open():
            if lottery.message_id is None and lottery.status == GiveawayStatus.ACTIVE:
                await self.repo.change_status(lottery.id, GiveawayStatus.CANCELLED)
                await self.session.commit()
                continue
            if lottery.status == GiveawayStatus.DRAWING:
                create_background_task(run_draw(self.app, lottery.id))
            else:
                self._schedule_draw(lottery)
                self.refresh_card(lottery.id)
        # 正在开奖的会在开奖后一并处理
        resumed = {*interrupted, *await self.repo.list_undelivered()} - {
            lottery.id for lottery in await self.repo.list_open()
        }
        if resumed:
            create_background_task(_resume_delivery(self.app, sorted(resumed)))

    async def get_page(self, user_id: int, *, is_admin: bool) -> LotteriesResponse:
        """返回抽奖列表与本人的奖品。"""
        lotteries = await self.repo.list_recent(
            since=utc_now() - _LIST_SINCE, limit=_LISTED
        )
        wins = await self.repo.list_wins(user_id=user_id, limit=_LISTED)
        return LotteriesResponse(
            is_admin=is_admin,
            items=await self._to_dtos(lotteries, user_id),
            wins=[self._to_win_dto(win) for win in wins],
        )

    async def get_detail(
        self, lottery_id: int, user_id: int, *, is_admin: bool
    ) -> LotteryDetailDto | None:
        """返回一次抽奖的详情；发放状态仅管理员可见。"""
        lottery = await self.repo.get(lottery_id)
        if lottery is None:
            return None
        [summary] = await self._to_dtos([lottery], user_id)
        winners = []
        for winner, prize, _ in await self.repo.list_wins(lottery_id=lottery_id):
            item = LotteryWinnerDto(
                id=winner.id,
                name=winner.name,
                prize_label=prize.label,
                is_me=winner.user_id == user_id,
            )
            if is_admin:
                item.status = PrizeStatus(winner.status)
                item.detail = winner.detail
            winners.append(item)
        return LotteryDetailDto(
            **summary.model_dump(), is_admin=is_admin, winners=winners
        )

    async def _to_dtos(
        self, lotteries: Sequence[Lottery], user_id: int
    ) -> list[LotteryDto]:
        ids = [lottery.id for lottery in lotteries]
        prizes: dict[int, list[LotteryPrizeDto]] = {
            lottery_id: [] for lottery_id in ids
        }
        for prize in await self.repo.list_prizes(ids):
            prizes[prize.lottery_id].append(
                LotteryPrizeDto(label=prize.label, quantity=prize.quantity)
            )
        joined = await self.repo.list_joined(user_id, ids)
        return [
            LotteryDto(
                id=lottery.id,
                title=lottery.title,
                description=lottery.description,
                audience=GiveawayAudience(lottery.audience),
                status=GiveawayStatus(lottery.status),
                draw_at=lottery.draw_at,
                ended_at=lottery.ended_at,
                max_entrants=lottery.max_entrants,
                entrant_count=lottery.entrant_count,
                has_joined=lottery.id in joined,
                message_url=build_message_url(lottery.chat_id, lottery.message_id),
                prizes=prizes[lottery.id],
            )
            for lottery in lotteries
        ]

    @staticmethod
    def _to_win_dto(win: Win) -> LotteryWinDto:
        status = PrizeStatus(win.winner.status)
        return LotteryWinDto(
            id=win.winner.id,
            lottery_id=win.lottery.id,
            lottery_title=win.lottery.title,
            prize_label=win.prize.label,
            status=status,
            # 失败原因写给管理员看，不展示给中奖者
            detail="" if status == PrizeStatus.FAILED else win.winner.detail,
            has_code=win.winner.active_code_id is not None,
            won_at=win.winner.won_at,
        )

    def refresh_card(self, lottery_id: int) -> None:
        """安排更新群里的卡片。"""

        async def render() -> tuple[int, int, Card] | None:
            async with async_session() as session:
                repo = LotteryRepository(session)
                lottery = await repo.get(lottery_id)
                if lottery is None or lottery.message_id is None:
                    return None
                prizes = await repo.list_prizes([lottery_id])
                winners = len(await repo.list_wins(lottery_id=lottery_id))
                card = self._render(lottery, prizes, winners)
                return lottery.chat_id, lottery.message_id, card

        get_card_updater(self.app).request(f"lottery:{lottery_id}", render)

    def _schedule_draw(self, lottery: Lottery) -> None:
        schedule_once(
            self.app, f"lottery_{lottery.id}", _DRAW_JOB, lottery.draw_at, lottery.id
        )

    @staticmethod
    def _render(
        lottery: Lottery, prizes: Sequence[LotteryPrize], winner_count: int = 0
    ) -> Card:
        """生成群里的卡片。"""
        lines = [TelegramMessage.render_markdown(t"🎁 **抽奖：{lottery.title}**")]
        if lottery.description:
            lines.append(TelegramMessage.escape_markdown(lottery.description))
        lines += ["", "奖品："]
        lines += [
            f"• {TelegramMessage.escape_markdown(prize.label)} × {prize.quantity}"
            for prize in prizes
        ]
        lines.append("")
        if lottery.audience != GiveawayAudience.ALL:
            lines.append(f"仅限{AUDIENCE_LABELS[GiveawayAudience(lottery.audience)]}")
        entrants = f"{lottery.entrant_count} 人参加"
        if lottery.status == GiveawayStatus.ACTIVE:
            limit = (
                f"，满 {lottery.max_entrants} 人提前开奖"
                if lottery.max_entrants
                else ""
            )
            lines += [
                f"{format_local(lottery.draw_at, '%m-%d %H:%M')} 开奖{limit}",
                f"已有 {entrants}",
            ]
            return Card("\n".join(lines), ("参加抽奖", f"{JOIN_CALLBACK}:{lottery.id}"))
        if lottery.status == GiveawayStatus.CANCELLED:
            lines.append("已取消")
        elif lottery.status == GiveawayStatus.DRAWING:
            lines.append(f"{entrants}，正在开奖…")
        elif not lottery.entrant_count:
            lines.append("已结束，没有人参加")
        else:
            lines.append(f"已开奖：{entrants}，{winner_count} 人中奖")
        return Card("\n".join(lines))
