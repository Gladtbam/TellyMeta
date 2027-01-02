"""入群验证页面的接口；打开页面的人通常还没有入群，因此只校验 Telegram 身份。"""

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from models.schemas import (
    JoinCaptchaAnswerDto,
    JoinHumanCheckAnswerDto,
    JoinNoticeConfirmDto,
    JoinPageDto,
    JoinResultDto,
)
from routes.auth import get_current_user_id
from services.join_page import JoinPageService

router = APIRouter(prefix="/api/miniapp/join", tags=["join"])


@router.post("/open", response_model=JoinPageDto)
async def open_join_page(
    request: Request,
    user_id: int = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> JoinPageDto:
    """打开入群验证页面，首次打开时开始计算阅读时长。"""
    return await JoinPageService(request.app, session).open(user_id)


@router.post("/notice", response_model=JoinPageDto)
async def confirm_join_notice(
    request: Request,
    payload: JoinNoticeConfirmDto,
    user_id: int = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> JoinPageDto:
    """确认已读完入群须知并回答题目。"""
    return await JoinPageService(request.app, session).confirm_notice(
        user_id, payload.answer, is_link_opened=payload.is_link_opened
    )


@router.post("/captcha", response_model=JoinResultDto)
async def answer_join_captcha(
    request: Request,
    payload: JoinCaptchaAnswerDto,
    user_id: int = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> JoinResultDto:
    """提交验证码答案；答对后批准入群或解除禁言。"""
    return await JoinPageService(request.app, session).answer_captcha(
        user_id, payload.answer
    )


@router.post("/human_check", response_model=JoinResultDto)
async def answer_join_human_check(
    request: Request,
    payload: JoinHumanCheckAnswerDto,
    user_id: int = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> JoinResultDto:
    """提交真人验证的令牌；通过后批准入群或解除禁言。"""
    return await JoinPageService(request.app, session).answer_human_check(
        user_id, payload.token
    )


@router.post("/help", response_model=JoinResultDto)
async def request_join_help(
    request: Request,
    user_id: int = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> JoinResultDto:
    """无法完成验证时，请管理员处理。"""
    return await JoinPageService(request.app, session).request_help(user_id)
