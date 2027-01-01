"""小程序接口：红包、抽奖与盲盒。"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from core.errors import ApiError
from models.blind_boxes import BlindBoxesResponse
from models.giveaways import (
    LotteriesResponse,
    LotteryCreatedResponse,
    LotteryCreateDto,
    LotteryDetailDto,
    PrizeCodeDto,
    RedPacketCreateDto,
    RedPacketsResponse,
)
from models.schemas import ToggleResponse
from routes.auth import require_group_member, validate_admin_access
from routes.idempotency import IdempotencyKey, run_idempotent
from routes.responses import to_response
from services.giveaways.blind_boxes import BlindBoxService
from services.giveaways.lotteries import LotteryService
from services.giveaways.prizes import PrizeDelivery
from services.giveaways.red_packets import RedPacketService

router = APIRouter(prefix="/api/miniapp", tags=["miniapp"])

Session = Annotated[AsyncSession, Depends(get_db)]
Member = Annotated[int, Depends(require_group_member)]
Admin = Annotated[int, Depends(validate_admin_access)]


@router.get("/red_packets", response_model=RedPacketsResponse)
async def list_red_packets(
    request: Request, user_id: Member, session: Session
) -> RedPacketsResponse:
    """查询能否发红包，以及正在进行和与本人有关的红包"""
    return await RedPacketService(request.app, session).get_page(user_id)


@router.post("/red_packets", response_model=ToggleResponse)
async def send_red_packet(
    request: Request,
    payload: RedPacketCreateDto,
    user_id: Member,
    session: Session,
    key: IdempotencyKey = None,
) -> dict[str, Any]:
    """发红包"""

    async def _run() -> dict[str, Any]:
        result = await RedPacketService(request.app, session).send(user_id, payload)
        return to_response(result, "RED_PACKET_REFUSED", key="red_packet")

    return await run_idempotent(
        request,
        user_id=user_id,
        action="red_packet",
        target="",
        key=key,
        executor=_run,
    )


@router.post("/red_packets/{packet_id}/close", response_model=ToggleResponse)
async def close_red_packet(
    request: Request, packet_id: int, user_id: Member, session: Session
) -> dict[str, Any]:
    """提前结束红包，退回没抢完的积分"""
    result = await RedPacketService(request.app, session).close(packet_id, user_id)
    return to_response(result, "RED_PACKET_REFUSED", key="red_packet")


@router.get("/lotteries", response_model=LotteriesResponse)
async def list_lotteries(
    request: Request, user_id: Member, session: Session
) -> LotteriesResponse:
    """查询抽奖与本人的奖品"""
    is_admin = user_id in request.app.state.admin_ids
    service = LotteryService(request.app, session)
    return await service.get_page(user_id, is_admin=is_admin)


@router.post("/lotteries", response_model=LotteryCreatedResponse)
async def create_lottery(
    request: Request,
    payload: LotteryCreateDto,
    user_id: Admin,
    session: Session,
    key: IdempotencyKey = None,
) -> dict[str, Any]:
    """发起抽奖"""

    async def _run() -> dict[str, Any]:
        created = await LotteryService(request.app, session).create(user_id, payload)
        if isinstance(created, str):
            raise ApiError(400, "LOTTERY_REFUSED", created)
        return {"success": True, **created.model_dump()}

    return await run_idempotent(
        request,
        user_id=user_id,
        action="lottery",
        target="",
        key=key,
        executor=_run,
    )


@router.get("/lotteries/{lottery_id}", response_model=LotteryDetailDto)
async def get_lottery(
    request: Request, lottery_id: int, user_id: Member, session: Session
) -> LotteryDetailDto:
    """查询抽奖详情与中奖名单"""
    detail = await LotteryService(request.app, session).get_detail(
        lottery_id, user_id, is_admin=user_id in request.app.state.admin_ids
    )
    if detail is None:
        raise ApiError(404, "LOTTERY_NOT_FOUND", "这次抽奖不存在")
    return detail


@router.post("/lotteries/{lottery_id}/draw", response_model=ToggleResponse)
async def draw_lottery_now(
    request: Request, lottery_id: int, _: Admin, session: Session
) -> dict[str, Any]:
    """立即开奖"""
    result = await LotteryService(request.app, session).draw_now(lottery_id)
    return to_response(result, "LOTTERY_REFUSED", key="lottery")


@router.post("/lotteries/{lottery_id}/cancel", response_model=ToggleResponse)
async def cancel_lottery(
    request: Request, lottery_id: int, _: Admin, session: Session
) -> dict[str, Any]:
    """取消抽奖"""
    result = await LotteryService(request.app, session).cancel(lottery_id)
    return to_response(result, "LOTTERY_REFUSED", key="lottery")


@router.get("/lottery_prizes/{winner_id}/code", response_model=PrizeCodeDto)
async def read_prize_code(
    request: Request, winner_id: int, user_id: Member, session: Session
) -> PrizeCodeDto:
    """查看本人抽中的激活码"""
    code = await PrizeDelivery(request.app, session).read_code(winner_id, user_id)
    if isinstance(code, str):
        raise ApiError(400, "PRIZE_CODE_UNAVAILABLE", code)
    return code


@router.post("/lottery_prizes/{winner_id}/retry", response_model=ToggleResponse)
async def retry_prize(
    request: Request, winner_id: int, _: Admin, session: Session
) -> dict[str, Any]:
    """重新发放失败的奖品"""
    result = await LotteryService(request.app, session).retry_prize(winner_id)
    return to_response(result, "LOTTERY_REFUSED", key="lottery")


@router.post("/lottery_prizes/{winner_id}/delivered", response_model=ToggleResponse)
async def mark_prize_delivered(
    request: Request, winner_id: int, _: Admin, session: Session
) -> dict[str, Any]:
    """标记为已由管理员发放"""
    result = await LotteryService(request.app, session).mark_delivered(winner_id)
    return to_response(result, "LOTTERY_REFUSED", key="lottery")


@router.get("/blind_boxes", response_model=BlindBoxesResponse)
async def list_blind_boxes(
    request: Request, user_id: Member, session: Session
) -> BlindBoxesResponse:
    """查询盲盒的价格、本人打开过的盲盒，以及公开时的内容与概率"""
    is_admin = user_id in request.app.state.admin_ids
    return await BlindBoxService(request.app, session).get_page(
        user_id, is_admin=is_admin
    )


@router.get("/blind_boxes/{box_id}/code", response_model=PrizeCodeDto)
async def read_blind_box_code(
    request: Request, box_id: int, user_id: Member, session: Session
) -> PrizeCodeDto:
    """查看本人开出的激活码"""
    code = await BlindBoxService(request.app, session).read_code(box_id, user_id)
    if isinstance(code, str):
        raise ApiError(400, "PRIZE_CODE_UNAVAILABLE", code)
    return code


@router.post("/blind_boxes/{box_id}/retry", response_model=ToggleResponse)
async def retry_blind_box(
    request: Request, box_id: int, _: Admin, session: Session
) -> dict[str, Any]:
    """重新发放中断的奖品"""
    result = await BlindBoxService(request.app, session).retry(box_id)
    return to_response(result, "BLIND_BOX_REFUSED", key="blind_box")


@router.post("/blind_boxes/{box_id}/delivered", response_model=ToggleResponse)
async def mark_blind_box_delivered(
    request: Request, box_id: int, _: Admin, session: Session
) -> dict[str, Any]:
    """核对后标记为已发放"""
    result = await BlindBoxService(request.app, session).mark_delivered(box_id)
    return to_response(result, "BLIND_BOX_REFUSED", key="blind_box")
