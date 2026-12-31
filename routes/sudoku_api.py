"""聊天掉落的数独小游戏。"""

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from core.errors import ApiError
from core.telegram_manager import TelethonClientWarper
from models.schemas import (
    SudokuRoundViewDto,
    SudokuSubmitDto,
    SudokuSubmitResponseDto,
)
from routes.auth import (
    require_group_member,
)
from routes.dependencies import (
    get_telethon_client,
)
from services.game_service import GameService
from services.group_members import display_name_or_id, find_member_refusal

router = APIRouter(prefix="/api/miniapp", tags=["miniapp"])


@router.get("/games/sudoku/current", response_model=SudokuRoundViewDto)
async def get_current_sudoku_round(
    request: Request,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> SudokuRoundViewDto:
    """获取当前主群正在进行的数独游戏局题面与实时榜单（响应严格不暴露答案）。"""
    view = await GameService(request.app, session).get_current_sudoku_round_view(
        user_id
    )
    if view is None:
        raise ApiError(404, "SUDOKU_ROUND_NOT_FOUND", "当前没有进行中的数独挑战局。")
    return SudokuRoundViewDto(**view)


@router.get("/games/sudoku/{round_id}", response_model=SudokuRoundViewDto)
async def get_sudoku_round(
    request: Request,
    round_id: int,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> SudokuRoundViewDto:
    """拉取指定数独游戏局题面与实时完赛榜单（响应严格不暴露答案）。"""
    view = await GameService(request.app, session).get_sudoku_round_view(
        round_id, user_id
    )
    if view is None:
        raise ApiError(404, "SUDOKU_ROUND_NOT_FOUND", "未找到对应的数独挑战局。")
    return SudokuRoundViewDto(**view)


@router.post("/games/sudoku/{round_id}/submit", response_model=SudokuSubmitResponseDto)
async def submit_sudoku_round(
    request: Request,
    round_id: int,
    payload: SudokuSubmitDto,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
    telethon_client: TelethonClientWarper | None = Depends(get_telethon_client),
) -> SudokuSubmitResponseDto:
    """校验并提交 81 格数独终盘，按限时内完成先后发放梯度奖励。"""
    if refusal := await find_member_refusal(request.app, user_id):
        raise ApiError(403, "SUDOKU_SUBMIT_FAILED", refusal)
    username = await display_name_or_id(telethon_client, user_id)
    ok, message, data = await GameService(request.app, session).submit_sudoku_solution(
        round_id=round_id,
        user_id=user_id,
        username=username,
        grid=payload.grid,
    )
    if not ok or data is None:
        raise ApiError(400, "SUDOKU_SUBMIT_FAILED", message)
    return SudokuSubmitResponseDto(
        success=True,
        message=message,
        rank=int(data["rank"]),
        elapsed_seconds=float(data["elapsed_seconds"]),
        reward_summary=str(data["reward_summary"]),
        pending_claim=bool(data["pending_claim"]),
    )
