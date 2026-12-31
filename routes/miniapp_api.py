"""成员首页信息、榜单与站内通知。"""

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from core.time_utils import utc_now
from models.schemas import (
    LeaderboardBoard,
    LeaderboardDto,
    LeaderboardPeriod,
    MiniAppNotificationsResponse,
    NotificationInboxItemDto,
    NotificationMarkReadDto,
    NotificationMarkReadResponse,
    UserInfoDto,
    UserNotificationPreferencesDto,
    UserNotificationPreferencesResponse,
    UserNotificationPreferencesUpdateDto,
)
from repositories.notification_repo import (
    NotificationInboxRepository,
    UserNotificationPreferenceRepository,
)
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from routes.auth import (
    get_current_user_id,
    require_group_member,
)
from services.leaderboard_service import LeaderboardService
from services.user_profile import UserProfileService

router = APIRouter(prefix="/api/miniapp", tags=["miniapp"])


@router.get("/me", response_model=UserInfoDto)
async def get_my_info(
    request: Request,
    user_id: int = Depends(get_current_user_id),
    session: AsyncSession = Depends(get_db),
) -> UserInfoDto:
    """获取当前用户的资料与首页入口"""
    return await UserProfileService(request.app, session).get_home(user_id)


@router.get("/leaderboards/{board}", response_model=LeaderboardDto)
async def get_leaderboard(
    request: Request,
    board: LeaderboardBoard,
    period: LeaderboardPeriod = "total",
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> LeaderboardDto:
    """获取榜单前 20 名与当前用户的名次，仅对群成员开放。"""
    service = LeaderboardService(request.app, session)
    if board not in await service.available_boards():
        raise HTTPException(status_code=404, detail="该榜单未开放")
    result = await service.get_board(board, period, user_id)
    if result is None:
        raise HTTPException(status_code=400, detail="该榜单没有这个统计范围")
    return result


@router.get("/notifications", response_model=MiniAppNotificationsResponse)
async def get_my_notifications(
    request: Request,
    unread_only: bool = Query(default=False),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> MiniAppNotificationsResponse:
    """获取当前成员近 30 天站内兜底收件箱、未读汇总、个人提醒偏好及管理员运维告警。"""
    now = utc_now()
    since = now - timedelta(days=30)

    inbox_repo = NotificationInboxRepository(session)
    pref_repo = UserNotificationPreferenceRepository(session)
    items = await inbox_repo.list_user_items(
        user_id,
        unread_only=unread_only,
        limit=limit,
        offset=offset,
        since=since,
    )
    unread_count, has_mandatory = await inbox_repo.get_unread_summary(
        user_id, since=since
    )
    pref_flags = await pref_repo.get_effective_flags(user_id)

    servers = await ServerRepository(session).get_all()
    server_names = {srv.id: srv.name for srv in servers}
    item_dtos = [
        NotificationInboxItemDto(
            id=item.id,
            server_id=item.server_id,
            server_name=(
                server_names.get(item.server_id) if item.server_id is not None else None
            ),
            event_type=str(item.event_type),
            category=str(item.category),
            severity=str(item.severity),
            title=item.title,
            body_text=item.body_text,
            action_url=item.action_url,
            is_mandatory=bool(item.is_mandatory),
            is_read=bool(item.is_read),
            delivery_error=item.delivery_error,
            created_at=item.created_at,
            read_at=item.read_at,
        )
        for item in items
    ]

    admin_ids = getattr(request.app.state, "admin_ids", set())
    is_admin = user_id in admin_ids

    return MiniAppNotificationsResponse(
        items=item_dtos,
        unread_count=unread_count,
        has_unread_mandatory=has_mandatory,
        preferences=UserNotificationPreferencesDto(**pref_flags),
        is_admin=is_admin,
    )


@router.post("/notifications/read", response_model=NotificationMarkReadResponse)
async def mark_my_notifications_read(
    request: Request,
    body: NotificationMarkReadDto,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> NotificationMarkReadResponse:
    """将当前用户的单条或全部未读站内兜底通知标记为已读（严格限定本人作用域）。"""
    now = utc_now()
    since = now - timedelta(days=30)
    inbox_repo = NotificationInboxRepository(session)
    marked_count = await inbox_repo.mark_read(
        user_id,
        item_id=None if body.mark_all else body.item_id,
        now=now,
        since=since,
    )
    unread_count, has_mandatory = await inbox_repo.get_unread_summary(
        user_id, since=since
    )
    return NotificationMarkReadResponse(
        success=True,
        marked_count=marked_count,
        unread_count=unread_count,
        has_unread_mandatory=has_mandatory,
    )


@router.get(
    "/notifications/preferences",
    response_model=UserNotificationPreferencesResponse,
)
async def get_my_notification_preferences(
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> UserNotificationPreferencesResponse:
    """获取当前用户的 5 项可选通知提醒偏好设置。"""
    flags = await UserNotificationPreferenceRepository(session).get_effective_flags(
        user_id
    )
    return UserNotificationPreferencesResponse(
        success=True,
        mandatory_notice_locked=True,
        **flags,
    )


@router.put(
    "/notifications/preferences",
    response_model=UserNotificationPreferencesResponse,
)
async def update_my_notification_preferences(
    request: Request,
    body: UserNotificationPreferencesUpdateDto,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> UserNotificationPreferencesResponse:
    """更新当前用户的可选通知提醒偏好设置（不影响必达通知投递）。"""
    now = utc_now()
    # 防止首次直调偏好接口时因尚未访问 /me 而缺少 TelegramUser 外键记录
    await TelegramRepository(session).get_or_create(user_id)
    updated = await UserNotificationPreferenceRepository(session).update_preferences(
        user_id,
        allow_watch_time_milestone=body.allow_watch_time_milestone,
        allow_pre_expiry_reminder=body.allow_pre_expiry_reminder,
        allow_traffic_80_alert=body.allow_traffic_80_alert,
        allow_cycle_reset=body.allow_cycle_reset,
        allow_self_action_receipt=body.allow_self_action_receipt,
        now=now,
    )
    return UserNotificationPreferencesResponse(
        success=True,
        allow_watch_time_milestone=bool(updated.allow_watch_time_milestone),
        allow_pre_expiry_reminder=bool(updated.allow_pre_expiry_reminder),
        allow_traffic_80_alert=bool(updated.allow_traffic_80_alert),
        allow_cycle_reset=bool(updated.allow_cycle_reset),
        allow_self_action_receipt=bool(updated.allow_self_action_receipt),
        mandatory_notice_locked=True,
    )
