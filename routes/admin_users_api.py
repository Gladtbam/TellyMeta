"""管理员对单个用户的查询与处理。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from core.telegram_manager import TelethonClientWarper
from models.schemas import (
    AdminAccountStatusDto,
    AdminActionResponse,
    AdminTrafficAdjustDto,
    ChangeScoreDto,
    UserInfoDto,
)
from routes.auth import Operator, validate_admin_access
from routes.dependencies import get_telethon_client
from services.account_service import AccountService
from services.accounts.moderation import AccountModeration
from services.user_profile import UserProfileService
from services.user_service import UserService
from services.verification_service import VerificationService

router = APIRouter(
    prefix="/api/miniapp/admin/user/{target_user_id}",
    tags=["miniapp"],
    dependencies=[Depends(validate_admin_access)],
)

Session = Annotated[AsyncSession, Depends(get_db)]
Telegram = Annotated[TelethonClientWarper, Depends(get_telethon_client)]


@router.get("", response_model=UserInfoDto)
async def get_target_user_info_for_admin(
    request: Request, target_user_id: int, session: Session
) -> UserInfoDto:
    """管理员查看指定用户的资料"""
    return await UserProfileService(request.app, session).get_for_admin(target_user_id)


@router.post("/warn", response_model=AdminActionResponse)
async def admin_warn_user(
    request: Request, target_user_id: int, session: Session, operator: Operator
) -> AdminActionResponse:
    """管理员警告目标用户 (+1)"""
    user = await UserService(request.app, session).warn_user(
        target_user_id, operator_name=operator
    )
    return AdminActionResponse(
        success=True, message=f"已警告用户，当前警告次数: {user.warning_count} 次"
    )


@router.post("/change_score", response_model=AdminActionResponse)
async def admin_change_user_score(
    request: Request,
    target_user_id: int,
    body: ChangeScoreDto,
    session: Session,
    operator: Operator,
) -> AdminActionResponse:
    """管理员修改目标用户积分"""
    result = await UserService(request.app, session).change_user_score(
        target_user_id, body.score_change, operator_name=operator
    )
    return AdminActionResponse(success=result.success, message=result.message)


@router.post("/del", response_model=AdminActionResponse)
async def admin_delete_user_account(
    request: Request, target_user_id: int, session: Session, operator: Operator
) -> AdminActionResponse:
    """管理员删除目标用户的媒体账户"""
    result = await UserService(request.app, session).delete_account(
        target_user_id, "both", operator_name=operator, emit_notification=True
    )
    return AdminActionResponse(
        success=result.success, message=result.message or "媒体账户已成功删除"
    )


@router.post("/kick", response_model=AdminActionResponse)
async def admin_kick_user(
    request: Request,
    target_user_id: int,
    session: Session,
    client: Telegram,
    operator: Operator,
) -> AdminActionResponse:
    """管理员将目标用户踢出群组并删除账户"""
    result = await UserService(request.app, session).kick_and_cleanup_user(
        target_user_id, client=client, operator_name=operator, suppress_kick_error=True
    )
    if not result.extra_data:
        return AdminActionResponse(
            success=False,
            message="未能踢出群组，请检查 Bot 是否有封禁成员的权限。"
            f"媒体账户：{result.message}",
        )
    # 到期的验证会以“封禁后解封”移出成员，从而解除这里的封禁
    await VerificationService(request.app, session).cancel_verification(target_user_id)
    return AdminActionResponse(
        success=result.success, message=f"已踢出群组。媒体账户：{result.message}"
    )


@router.post("/ban", response_model=AdminActionResponse)
async def admin_ban_user(
    request: Request,
    target_user_id: int,
    session: Session,
    client: Telegram,
    operator: Operator,
) -> AdminActionResponse:
    """管理员在群组中封禁目标用户"""
    await VerificationService.mute_member(session, client, target_user_id)
    await UserService(request.app, session).notify_admin_ban_or_kick(
        action_type="ban", target_user_id=target_user_id, operator_name=operator
    )
    return AdminActionResponse(
        success=True, message=f"已成功封禁该用户（ID: {target_user_id}）"
    )


@router.post("/accounts/{server_id}/traffic_adjust", response_model=AdminActionResponse)
async def admin_adjust_account_traffic(
    request: Request,
    target_user_id: int,
    server_id: int,
    body: AdminTrafficAdjustDto,
    session: Session,
    operator: Operator,
) -> AdminActionResponse:
    """管理员调整目标媒体账号当期临时流量额度（±GiB）或清零当期已用流量"""
    result = await AccountService(request.app, session).adjust_account_cycle_traffic(
        target_user_id,
        server_id,
        delta_gib=body.delta_gib,
        reset_cycle_usage=body.reset_cycle_usage,
        operator_name=operator,
    )
    extra = result.extra_data if isinstance(result.extra_data, dict) else {}
    return AdminActionResponse(
        success=result.success,
        message=result.message,
        effective_quota_bytes=extra.get("effective_quota_bytes"),
        cycle_traffic_bytes=extra.get("cycle_traffic_bytes"),
        cycle_traffic_adjustment_bytes=extra.get("cycle_traffic_adjustment_bytes"),
        traffic_remaining_bytes=extra.get("traffic_remaining_bytes"),
        traffic_total_remaining_bytes=extra.get("traffic_total_remaining_bytes"),
        is_traffic_suspended=extra.get("is_traffic_suspended"),
        unsuspended=bool(extra.get("unsuspended", False)),
    )


@router.post("/accounts/{server_id}/status", response_model=AdminActionResponse)
async def admin_change_account_status(
    request: Request,
    target_user_id: int,
    server_id: int,
    body: AdminAccountStatusDto,
    session: Session,
    operator: Operator,
) -> AdminActionResponse:
    """管理员停用、恢复或解锁目标媒体账号"""
    service = AccountModeration(request.app, session)
    if body.action == "suspend":
        result = await service.suspend(
            target_user_id, server_id, operator_name=operator, reason=body.reason
        )
    elif body.action == "restore":
        result = await service.restore(
            target_user_id,
            server_id,
            operator_name=operator,
            extend_days=body.extend_days,
            reason=body.reason,
        )
    else:
        result = await service.unlock(target_user_id, server_id, operator_name=operator)
    return AdminActionResponse(success=result.success, message=result.message)
