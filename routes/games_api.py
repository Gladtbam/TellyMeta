"""在小程序中进行的小游戏，以及脑筋急转弯的题库。"""

from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from core.errors import ApiError
from models.games import (
    GameSubmitResponseDto,
    MemoryFlipDto,
    MemoryFlipResponseDto,
    MemoryRoundViewDto,
    OrderRoundViewDto,
    OrderSubmitDto,
    SudokuRoundViewDto,
    SudokuSubmitDto,
)
from routes.auth import get_current_user_id, require_group_member
from services.game_service import GameService
from services.group_members import display_name_or_id, find_member_refusal

router = APIRouter(prefix="/api/miniapp/games", tags=["miniapp"])


def _require_round(view: dict[str, Any] | None) -> dict[str, Any]:
    if view is None:
        raise ApiError(404, "GAME_ROUND_NOT_FOUND", "没有找到这一局小游戏。")
    return view


async def _require_player(request: Request, user_id: int) -> str:
    """确认可以参加群活动，返回展示名称。"""
    if refusal := await find_member_refusal(request.app, user_id):
        raise ApiError(403, "GAME_NOT_ALLOWED", refusal)
    return await display_name_or_id(request.app.state.telethon_client, user_id)


def _to_submit_response(
    result: tuple[bool, str, dict[str, Any] | None],
) -> GameSubmitResponseDto:
    _, message, data = result
    if data is None:
        raise ApiError(400, "GAME_SUBMIT_FAILED", message)
    return GameSubmitResponseDto(message=message, **data)


@router.get("/sudoku/current", response_model=SudokuRoundViewDto)
async def get_current_sudoku_round(
    request: Request,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> SudokuRoundViewDto:
    """主群正在进行的数独题面与榜单，不包含答案。"""
    service = GameService(request.app, session)
    view = await service.get_current_sudoku_round_view(user_id)
    if view is None:
        raise ApiError(404, "GAME_ROUND_NOT_FOUND", "当前没有进行中的数独挑战局。")
    return SudokuRoundViewDto(**view)


@router.get("/sudoku/{round_id}", response_model=SudokuRoundViewDto)
async def get_sudoku_round(
    request: Request,
    round_id: int,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> SudokuRoundViewDto:
    """指定一局数独的题面与榜单，不包含答案。"""
    service = GameService(request.app, session)
    view = await service.get_sudoku_round_view(round_id, user_id)
    return SudokuRoundViewDto(**_require_round(view))


@router.post("/sudoku/{round_id}/submit", response_model=GameSubmitResponseDto)
async def submit_sudoku_round(
    request: Request,
    round_id: int,
    payload: SudokuSubmitDto,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> GameSubmitResponseDto:
    """提交数独终盘，按完成的先后发奖。"""
    username = await _require_player(request, user_id)
    return _to_submit_response(
        await GameService(request.app, session).submit_sudoku_solution(
            round_id=round_id, user_id=user_id, username=username, grid=payload.grid
        )
    )


@router.get("/order/{round_id}", response_model=OrderRoundViewDto)
async def get_order_round(
    request: Request,
    round_id: int,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> OrderRoundViewDto:
    """影视排序的题目与榜单。"""
    service = GameService(request.app, session)
    view = await service.get_order_view(round_id, user_id)
    return OrderRoundViewDto(**_require_round(view))


@router.post("/order/{round_id}/submit", response_model=GameSubmitResponseDto)
async def submit_order_round(
    request: Request,
    round_id: int,
    payload: OrderSubmitDto,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> GameSubmitResponseDto:
    """提交影视排序的顺序，按排对的先后发奖。"""
    username = await _require_player(request, user_id)
    return _to_submit_response(
        await GameService(request.app, session).submit_order(
            round_id=round_id, user_id=user_id, username=username, order=payload.order
        )
    )


@router.get("/memory/{round_id}", response_model=MemoryRoundViewDto)
async def get_memory_round(
    request: Request,
    round_id: int,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> MemoryRoundViewDto:
    """海报翻牌的牌面、进度与排名。"""
    service = GameService(request.app, session)
    view = await service.get_memory_view(round_id, user_id)
    return MemoryRoundViewDto(**_require_round(view))


@router.post("/memory/{round_id}/start", status_code=204)
async def start_memory_round(
    request: Request,
    round_id: int,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> None:
    """发一副牌并开始计时；已经开始过时不会重新发牌。"""
    username = await _require_player(request, user_id)
    service = GameService(request.app, session)
    if refusal := await service.start_memory(round_id, user_id, username):
        raise ApiError(400, "GAME_NOT_ALLOWED", refusal)


@router.post("/memory/{round_id}/flip", response_model=MemoryFlipResponseDto)
async def flip_memory_card(
    request: Request,
    round_id: int,
    payload: MemoryFlipDto,
    user_id: int = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> MemoryFlipResponseDto:
    """翻开一张牌。

    翻牌很频繁，不再每次向 Telegram 核验身份：开始时已经核验过，没有开始的人不能翻牌。
    """
    refusal, result = await GameService(request.app, session).flip_card(
        round_id, user_id, payload.index
    )
    if result is None:
        raise ApiError(400, "GAME_NOT_ALLOWED", refusal)
    return MemoryFlipResponseDto(**result)
