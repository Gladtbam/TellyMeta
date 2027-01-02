"""盲盒：成员在群里请求，花积分打开，内容随机。"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta
from typing import NamedTuple

from fastapi import FastAPI
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import async_session
from core.economy_policy import (
    calculate_traffic_pack_points_cost,
    is_traffic_quota_limited,
)
from core.job_store import schedule_once
from core.randomness import choices, randint
from core.task_utils import create_background_task
from core.telegram_message import TelegramMessage
from core.time_utils import local_day_start_utc, utc_now
from models.blind_boxes import (
    BLANKS,
    DEFAULT_BLIND_BOX_CONFIG,
    BlindBoxConfigDto,
    BlindBoxDto,
    BlindBoxesResponse,
    BlindBoxFailureDto,
    BoxOddsDto,
    BoxPrizeDto,
    BoxValuesDto,
)
from models.giveaways import ACCOUNT_PRIZES, CODE_PRIZES, PrizeCodeDto
from models.orm import (
    ActiveCode,
    BlindBox,
    BoxPrizeKind,
    BoxStatus,
    ScoreReason,
    ServerInstance,
)
from repositories.blind_box_repo import BlindBoxRepository
from repositories.config_repo import ConfigRepository
from repositories.score_repo import ScoreRepository
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from services.giveaways.common import (
    Card,
    delete_from_group,
    edit_in_group,
    get_member_name,
    send_to_group,
    target_chat,
)
from services.giveaways.prizes import (
    INTERRUPTED,
    UNAVAILABLE,
    create_code,
    describe_prize,
    grant_to_account,
    read_code,
    render_code,
)
from services.group_members import find_reward_refusal
from services.notification_renderer import (
    ExternalServerErrorPayload,
    SelfActionReceiptPayload,
)
from services.notification_service import NotificationService, emit_notification_safely
from services.result import Result
from services.reward_service import CommunityRewardService

OPEN_CALLBACK = "blind_box"
_CLEAN_JOB = "jobs.giveaways:clean_blind_box"
_OPEN_MINUTES = 5
_OPEN_WITHIN = timedelta(minutes=_OPEN_MINUTES)
# 停机更久之前的卡片不再清理
_CLEAN_SINCE = timedelta(days=2)
_LISTED = 20
# 续期按自然月计算，估算价值时统一按 30 天
_MONTH_DAYS = 30
_GONE = "这个盲盒已经失效，请发送 /box 重新请求。"
_NO_PRIZES = "现在没有您能开出的奖品，请稍后再试。"
_AMOUNT_KINDS = ACCOUNT_PRIZES | {BoxPrizeKind.POINTS, BoxPrizeKind.PENALTY}


class _Option(NamedTuple):
    """盲盒里的一种内容，以及对某个成员是否可用"""

    prize: BoxPrizeDto
    label: str
    server: ServerInstance | None = None
    unavailable: str = ""


class _Draw(NamedTuple):
    """一次抽取的结果"""

    kind: BoxPrizeKind
    label: str
    amount: int
    server: ServerInstance | None


def is_open() -> bool:
    """盲盒是否开放；关闭积分功能后同样不能开。"""
    return (
        ConfigRepository.get_blind_box_config().enabled
        and ConfigRepository.is_points_enabled()
    )


def _describe(
    kind: BoxPrizeKind, low: int, high: int, server: ServerInstance | None
) -> str:
    """盲盒内容的名称。"""
    if kind == BoxPrizeKind.EMPTY:
        return "空盒"
    name = describe_prize(kind, low, high, server_name=server.name if server else "")
    return (f"扣 {name}" if kind == BoxPrizeKind.PENALTY else name)[:128]


def _describe_risk() -> str:
    """提醒成员花了积分也可能没有收获；不公开内容时同样要说明。"""
    kinds = {prize.kind for prize in ConfigRepository.get_blind_box_config().prizes}
    match BoxPrizeKind.EMPTY in kinds, BoxPrizeKind.PENALTY in kinds:
        case True, True:
            return "可能开出空盒，也可能倒扣积分。"
        case True, False:
            return "可能开出空盒。"
        case False, True:
            return "可能倒扣积分。"
    return ""


def _can_win(options: Iterable[_Option]) -> bool:
    """成员是否有机会得到奖品；只剩空盒与扣分时不能让人花积分打开。"""
    return any(
        not option.unavailable and option.prize.kind not in BLANKS for option in options
    )


def _is_outdated(card_price: int, price: int) -> bool:
    """卡片上的价格是否已经不能使用。

    内容总是按最新的设置，不能再用相差较多的旧价格打开。按比例计价时，价格会随成员的
    积分小幅变化，不必为此重新请求。
    """
    is_ratio = ConfigRepository.get_blind_box_config().points_mode == "ratio"
    slack = max(1, card_price // 20) if is_ratio else 0
    return abs(price - card_price) > slack


def draw(options: Sequence[_Option]) -> _Draw:
    """按权重抽取一种内容，并在范围内随机决定数量。"""
    weights = [option.prize.weight for option in options]
    [option] = choices(options, weights)
    prize = option.prize
    amount = randint(prize.min_amount, prize.max_amount)
    if prize.kind not in _AMOUNT_KINDS:
        amount = 0
    label = _describe(prize.kind, amount, amount, option.server)
    return _Draw(prize.kind, label, amount, option.server)


def _describe_outcome(box: BlindBox) -> str:
    """群里和弹窗中显示的结果，不含激活码。"""
    match box.status:
        case BoxStatus.DELIVERING:
            return f"🎉 开出 {box.label}，正在发放"
        case BoxStatus.FAILED:
            return f"🎉 开出 {box.label}，发放中断，等待管理员核对"
        case BoxStatus.REFUNDED:
            return f"🎉 开出 {box.label}，但没能发放，已退回 {box.price} 积分"
    match box.kind:
        case BoxPrizeKind.EMPTY:
            return "💨 是空盒，什么都没有"
        case BoxPrizeKind.PENALTY:
            return f"💥 踩中陷阱，{box.label}"
    return f"🎉 开出 {box.label}"


class BlindBoxService:
    """请求、打开与清理盲盒。"""

    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
        self.session = session
        self.repo = BlindBoxRepository(session)

    async def read_config(self) -> BlindBoxConfigDto:
        """读取设置，按比例设置的价格与数量已经折算成积分。"""
        config = ConfigRepository.get_blind_box_config()
        if config.points_mode == "fixed":
            return config
        return config.in_points(
            await TelegramRepository(self.session).get_renew_score()
        )

    async def request(self, user_id: int, *, topic_id: int | None) -> str | None:
        """在群里发出一个待打开的盲盒，此时不扣积分；不能请求时返回原因。"""
        config = await self.read_config()
        if refusal := await self._find_refusal(user_id, config):
            return refusal
        # 查询 Telegram 期间不占用数据库连接
        await self.session.commit()
        if refusal := await find_reward_refusal(self.app, user_id):
            return refusal
        now = utc_now()
        if await self.repo.has_waiting(user_id, now - _OPEN_WITHIN):
            return "您还有一个没打开的盲盒，请先打开它。"
        if not _can_win(await self._list_options(user_id, config)):
            return _NO_PRIZES
        box = BlindBox(
            user_id=user_id,
            name=await get_member_name(self.app, user_id),
            price=config.price,
            status=BoxStatus.WAITING,
            chat_id=target_chat(),
            created_at=now,
        )
        await self.repo.add(box)
        box_id = box.id
        message_id = await send_to_group(
            self.app, self._render(box), chat_id=box.chat_id, reply_to=topic_id
        )
        if message_id is None:
            await self.repo.discard(box_id)
            return "盲盒没能发出，请稍后再试。"
        await self.repo.set_message(box_id, message_id)
        self._schedule_clean(box_id, now + _OPEN_WITHIN)
        # 保存消息 ID 之前可能已经打开
        latest = await self.repo.get(box_id)
        if latest and latest.status != BoxStatus.WAITING:
            await self._show(latest)
        return None

    async def open(self, box_id: int, user_id: int) -> Result:
        """扣除积分并打开盲盒，返回显示给点击者的文字。"""
        box = await self.repo.get(box_id)
        if (
            box is None
            or box.status != BoxStatus.WAITING
            or box.created_at + _OPEN_WITHIN <= utc_now()
        ):
            return Result(False, _GONE)
        if box.user_id != user_id:
            return Result(False, "这是别人的盲盒，发送 /box 请求自己的。")
        if not is_open():
            return Result(False, "盲盒已经关闭。")
        config = await self.read_config()
        if _is_outdated(box.price, config.price):
            # 内容总是按最新的设置，因此不能再用旧的价格
            if await self.repo.discard(box_id) and box.message_id is not None:
                await delete_from_group(self.app, box.chat_id, box.message_id)
            return Result(
                False, f"盲盒价格已改为 {config.price} 积分，请重新发送 /box。"
            )
        options = await self._list_options(user_id, config)
        if not _can_win(options):
            return Result(False, _NO_PRIZES)
        options = [option for option in options if not option.unavailable]
        # 结束读取时打开的事务，否则 SQLite 不能接着写入
        await self.session.commit()
        if refusal := await self._settle(box, draw(options)):
            return Result(False, refusal)
        opened = await self._deliver(box_id)
        await self._show(opened)
        text = _describe_outcome(opened)
        if opened.active_code_id is not None:
            create_background_task(self._send_code(opened))
            text += "。激活码会私聊发给您，也可以在小程序「盲盒」中查看"
        return Result(True, text)

    async def _settle(self, box: BlindBox, result: _Draw) -> str | None:
        """在同一事务中扣除价格、写入结果并结算积分；不能打开时返回原因。"""
        limit = ConfigRepository.get_blind_box_config().daily_limit
        scores = ScoreRepository(self.session)
        now = utc_now()
        refusal = None
        # 先扣分以锁定余额，同一个人同时打开的另一个盲盒要等这里提交后才能计数
        if not await scores.charge(
            box.user_id, box.price, reason=ScoreReason.BLIND_BOX
        ):
            refusal = f"积分不足，打开需要 {box.price} 积分。"
        elif limit and await self._count_today(box.user_id) >= limit:
            refusal = self._limit_refusal(limit)
        else:
            code_id = (
                await create_code(self.session, result.kind, result.server)
                if result.server is not None
                else None
            )
            is_opened = await self.repo.change(
                box.id,
                BoxStatus.WAITING,
                status=(
                    BoxStatus.DELIVERING
                    if result.kind in ACCOUNT_PRIZES
                    else BoxStatus.OPENED
                ),
                kind=result.kind,
                label=result.label,
                amount=result.amount,
                active_code_id=code_id,
                opened_at=now,
            )
            if not is_opened:
                refusal = _GONE
            elif result.kind in {BoxPrizeKind.POINTS, BoxPrizeKind.PENALTY}:
                sign = 1 if result.kind == BoxPrizeKind.POINTS else -1
                await scores.change(
                    box.user_id,
                    sign * result.amount,
                    reason=ScoreReason.BLIND_BOX_PRIZE,
                )
        if refusal:
            await self.session.rollback()
        else:
            await self.session.commit()
        return refusal

    async def _deliver(self, box_id: int) -> BlindBox:
        """发放有效期与流量包，返回最新状态；其他内容打开时已经结算。

        没有生效时退回积分。发放途中出错时无法确定是否已经生效，交给管理员核对。
        """
        box = await self._read(box_id)
        if box.status != BoxStatus.DELIVERING:
            return box
        user_id, kind, amount, price = (
            box.user_id,
            box.kind or "",
            box.amount,
            box.price,
        )
        try:
            granted = await grant_to_account(
                self.app,
                self.session,
                user_id,
                kind,
                amount,
                log_context="盲盒奖品恢复媒体账号",
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            await self.session.rollback()
            logger.exception("发放盲盒 {} 的奖品失败: {}", box_id, exc)
            values = {"status": BoxStatus.FAILED, "detail": INTERRUPTED}
            create_background_task(self._alert_admins(1, source=str(box_id)))
        else:
            values = (
                {"status": BoxStatus.OPENED, "detail": granted.summary_text[:256]}
                if granted
                else {"status": BoxStatus.REFUNDED, "detail": UNAVAILABLE}
            )
        if (
            await self.repo.change(box_id, BoxStatus.DELIVERING, **values)
            and values["status"] == BoxStatus.REFUNDED
        ):
            await ScoreRepository(self.session).change(
                user_id, price, reason=ScoreReason.BLIND_BOX
            )
        await self.session.commit()
        return await self._read(box_id)

    async def retry(self, box_id: int) -> Result:
        """管理员核对后重新发放中断的奖品。"""
        if not await self.repo.change(
            box_id, BoxStatus.FAILED, status=BoxStatus.DELIVERING, detail=""
        ):
            await self.session.rollback()
            return Result(False, "这份奖品已经处理过了。")
        await self.session.commit()
        box = await self._deliver(box_id)
        await self._show(box)
        if box.status == BoxStatus.REFUNDED:
            return Result(True, f"仍然没能发放，已向成员退回 {box.price} 积分。")
        if box.status == BoxStatus.FAILED:
            return Result(False, "发放再次中断，请查看服务器状态后重试。")
        return Result(True, "奖品已重新发放。")

    async def mark_delivered(self, box_id: int) -> Result:
        """管理员确认奖品已经生效。"""
        is_changed = await self.repo.change(
            box_id,
            BoxStatus.FAILED,
            status=BoxStatus.OPENED,
            detail="由管理员确认已发放",
        )
        await self.session.commit()
        if not is_changed:
            return Result(False, "这份奖品已经处理过了。")
        await self._show(await self._read(box_id))
        return Result(True, "已标记为发放完成。")

    async def clean(self, box_id: int) -> None:
        """收回没有打开的盲盒，或删除已经展示够久的结果。"""
        box = await self.repo.get(box_id)
        if box is None:
            return
        chat_id, message_id = box.chat_id, box.message_id
        if box.status == BoxStatus.WAITING:
            if not await self.repo.discard(box_id):
                return  # 刚好在此时打开，由打开后登记的任务清理
        else:
            keep = ConfigRepository.get_blind_box_config().keep_minutes
            if not keep:
                return
            due = (box.opened_at or box.created_at) + timedelta(minutes=keep)
            if due > utc_now():  # 登记之后延长了保留时间
                self._schedule_clean(box_id, due)
                return
            await self.repo.set_message(box_id, None)
        if message_id is not None:
            await delete_from_group(self.app, chat_id, message_id)

    async def recover(self) -> None:
        """启动时处理发放中断的奖品，并重新登记清理任务。"""
        if count := await self.repo.fail_interrupted(INTERRUPTED):
            logger.warning(
                "有 {} 份盲盒奖品在上次停机时发放到一半，请管理员核对", count
            )
            create_background_task(self._alert_admins(count, source="restart"))
        opened = []
        for box in await self.repo.list_unfinished(utc_now() - _CLEAN_SINCE):
            if box.status == BoxStatus.WAITING:
                self._schedule_clean(box.id, box.created_at + _OPEN_WITHIN)
            else:
                opened.append(box.id)
        if opened:  # 停机前可能还没来得及更新卡片
            create_background_task(_show_again(self.app, opened))

    async def is_visible_to(self, user_id: int) -> bool:
        """是否在小程序首页显示盲盒入口；关闭后仍能查看打开过的盲盒。"""
        return is_open() or bool(await self.repo.list_opened(user_id, 1))

    async def get_page(self, user_id: int, *, is_admin: bool) -> BlindBoxesResponse:
        """返回盲盒页的内容。"""
        config = await self.read_config()
        user = await TelegramRepository(self.session).get_or_create(user_id)
        options = await self._list_options(user_id, config)
        total = sum(option.prize.weight for option in options if not option.unavailable)
        return BlindBoxesResponse(
            refusal=await self._find_refusal(user_id, config) or "",
            price=config.price,
            daily_limit=config.daily_limit,
            opened_today=await self._count_today(user_id),
            score=user.score,
            risk=_describe_risk(),
            is_odds_public=config.show_odds,
            odds=[
                BoxOddsDto(
                    label=option.label,
                    percent=(
                        0.0
                        if option.unavailable
                        else round(option.prize.weight / total * 100, 2)
                    ),
                    unavailable=option.unavailable,
                )
                for option in (options if config.show_odds or is_admin else ())
            ],
            items=[
                BlindBoxDto(
                    id=box.id,
                    label=box.label,
                    price=box.price,
                    status=BoxStatus(box.status),
                    # 中断的原因写给管理员看，不展示给成员
                    detail="" if box.status == BoxStatus.FAILED else box.detail,
                    has_code=box.active_code_id is not None,
                    opened_at=box.opened_at or box.created_at,
                )
                for box in await self.repo.list_opened(user_id, _LISTED)
            ],
            failures=[
                BlindBoxFailureDto(
                    id=box.id,
                    user_id=box.user_id,
                    name=box.name,
                    label=box.label,
                    detail=box.detail,
                    opened_at=box.opened_at or box.created_at,
                )
                for box in (await self.repo.list_failed(_LISTED) if is_admin else ())
            ],
        )

    async def get_values(self) -> BoxValuesDto:
        """按折扣前的兑换价格，返回各种奖品折合的积分。"""
        renew_score = await TelegramRepository(self.session).get_renew_score()
        servers = await ServerRepository(self.session).get_enabled_media_servers()
        has_traffic = ConfigRepository.is_traffic_enabled()
        return BoxValuesDto(
            code=renew_score,
            extend=[
                renew_score / (max(1, server.registration_expiry_months) * _MONTH_DAYS)
                for server in servers
                if renew_score > 0
            ],
            traffic=[
                calculate_traffic_pack_points_cost(server, renew_score)
                for server in servers
                if is_traffic_quota_limited(has_traffic, server)
            ],
            recommended=DEFAULT_BLIND_BOX_CONFIG,
        )

    async def read_code(self, box_id: int, user_id: int) -> PrizeCodeDto | str:
        """返回本人开出的激活码；不能领取时返回原因。"""
        box = await self.repo.get(box_id)
        if box is None or box.user_id != user_id:
            return await read_code(self.session, None)
        return await read_code(self.session, box.active_code_id)

    async def _read(self, box_id: int) -> BlindBox:
        box = await self.repo.get(box_id)
        if box is None:
            raise LookupError(f"盲盒 {box_id} 不存在")
        return box

    async def _count_today(self, user_id: int) -> int:
        return await self.repo.count_opened(user_id, local_day_start_utc())

    @staticmethod
    def _limit_refusal(limit: int) -> str:
        return f"每天最多开 {limit} 次，请明天再来。"

    async def _find_refusal(
        self, user_id: int, config: BlindBoxConfigDto
    ) -> str | None:
        """返回成员现在不能开盲盒的原因。"""
        if not is_open():
            return "盲盒没有开放。"
        limit = config.daily_limit
        if limit and await self._count_today(user_id) >= limit:
            return self._limit_refusal(limit)
        user = await TelegramRepository(self.session).get_or_create(user_id)
        if user.score < config.price:
            return f"积分不足，打开需要 {config.price} 积分，您有 {user.score} 积分。"
        return None

    async def _list_options(
        self, user_id: int, config: BlindBoxConfigDto
    ) -> list[_Option]:
        """列出盲盒里的内容，并标出成员不能获得的部分；已停用的功能不列出。"""
        prizes = config.prizes
        servers = {
            server.id: server
            for server in await ServerRepository(self.session).get_all_enabled()
        }
        has_traffic = ConfigRepository.is_traffic_enabled()
        eligibility = None
        if any(prize.kind in ACCOUNT_PRIZES for prize in prizes):
            eligibility = await CommunityRewardService(
                self.app, self.session
            ).collect_eligibility(user_id)
        options = []
        for prize in prizes:
            if prize.kind == BoxPrizeKind.TRAFFIC and not has_traffic:
                continue
            server = None
            if prize.kind in CODE_PRIZES:
                server = servers.get(prize.server_id or 0)
                if server is None:
                    continue
            unavailable = ""
            if eligibility is not None:
                if prize.kind == BoxPrizeKind.EXTEND and not eligibility.extend_targets:
                    unavailable = "需要有媒体账号"
                elif (
                    prize.kind == BoxPrizeKind.TRAFFIC
                    and not eligibility.traffic_targets
                ):
                    unavailable = "需要有限制流量的媒体账号"
            label = _describe(prize.kind, prize.min_amount, prize.max_amount, server)
            options.append(_Option(prize, label, server, unavailable))
        return options

    async def _show(self, box: BlindBox) -> None:
        """在群里显示结果，并按设置稍后删除；卡片已经删除时什么也不做。"""
        if box.message_id is None:
            return
        keep = ConfigRepository.get_blind_box_config().keep_minutes
        if keep and box.opened_at is not None:
            self._schedule_clean(box.id, box.opened_at + timedelta(minutes=keep))
        is_shown = await edit_in_group(
            self.app, box.chat_id, box.message_id, self._render(box)
        )
        if is_shown and not keep and box.status != BoxStatus.FAILED:
            # 卡片一直保留，之后不再更新；不清除的话每次启动都要重新编辑一遍
            await self.repo.set_message(box.id, None)

    async def _send_code(self, box: BlindBox) -> None:
        """私聊发送激活码；送达不了时改为站内通知，其中不含激活码。"""
        async with async_session() as session:
            code = await session.get(ActiveCode, box.active_code_id)
            if code is None:
                return
            label = box.label
            lines = [
                TelegramMessage.render_markdown(t"🎁 您开盲盒开出 **{label}**"),
                *await render_code(session, code, "盲盒"),
            ]
        await NotificationService(self.app).deliver_direct_dm(
            user_id=box.user_id,
            message="\n".join(lines),
            parse_mode="markdown",
            fallback_payload=SelfActionReceiptPayload(
                action_type="other",
                summary=f"您开盲盒开出 {box.label}，请在小程序「盲盒」中查看。",
            ),
        )

    async def _alert_admins(self, count: int, *, source: str) -> None:
        """通知管理员核对；``source`` 相同的提醒短时间内只发一次。"""
        await emit_notification_safely(
            self.app,
            ExternalServerErrorPayload(
                server_name="盲盒",
                server_type="奖品发放",
                operation="延长有效期或发放流量包",
                error_message=(
                    f"有 {count} 份奖品发放中断，不确定是否已经生效。"
                    "请核对成员的媒体账号，再到小程序「盲盒」中处理。"
                ),
            ),
            source_key=f"blind_box:{source}",
        )

    def _schedule_clean(self, box_id: int, run_date: datetime) -> None:
        schedule_once(self.app, f"blind_box_{box_id}", _CLEAN_JOB, run_date, box_id)

    @staticmethod
    def _render(box: BlindBox) -> Card:
        """生成群里的卡片。"""
        name = box.name
        if box.status == BoxStatus.WAITING:
            title = TelegramMessage.render_markdown(t"🎁 **{name}** 请求了一个盲盒")
            notes = _describe_risk()
            if ConfigRepository.get_blind_box_config().show_odds:
                notes += "内容和概率见小程序「盲盒」。"
            return Card(
                f"{title}\n\n打开需要 {box.price} 积分，{_OPEN_MINUTES} 分钟内有效。"
                f"\n{notes}".rstrip(),
                (f"打开（{box.price} 积分）", f"{OPEN_CALLBACK}:{box.id}"),
            )
        title = TelegramMessage.render_markdown(t"🎁 **{name}** 打开了盲盒")
        outcome = TelegramMessage.escape_markdown(_describe_outcome(box))
        return Card(f"{title}\n\n{outcome}")


async def _show_again(app: FastAPI, box_ids: Sequence[int]) -> None:
    async with async_session() as session:
        service = BlindBoxService(app, session)
        for box_id in box_ids:
            if box := await service.repo.get(box_id):
                await service._show(box)
