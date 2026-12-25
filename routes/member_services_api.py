"""小程序接口：积分明细、片源报错、服务状态、播放设备与运营概览。"""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from core.errors import ApiError
from models.orm import ScoreReason
from models.schemas import (
    AccountState,
    AdminMediaIssueDto,
    AnnouncementPublishDto,
    MediaDeviceDto,
    MediaIssueCreateDto,
    MediaIssueDto,
    MediaIssueHandleDto,
    OverviewDto,
    ScoreRecordDto,
    ScoreRecordsResponse,
    ServerBlockDto,
    ServiceStatusDto,
    ToggleResponse,
    UserLookupResponse,
)
from repositories.media_repo import MediaRepository
from repositories.score_repo import ScoreRepository
from routes.auth import (
    get_current_user_id,
    require_group_member,
    require_owned_media_account,
    validate_admin_access,
)
from services.accounts.moderation import AccountModeration
from services.device_service import DeviceService
from services.media_issue_service import MediaIssueService
from services.overview_service import build_overview
from services.result import Result
from services.server_status_service import ServerStatusService
from services.user_lookup_service import UserLookupService

router = APIRouter(prefix="/api/miniapp", tags=["miniapp"])

_SCORE_PAGE_SIZE = 30

Session = Annotated[AsyncSession, Depends(get_db)]
CurrentUser = Annotated[int, Depends(get_current_user_id)]
Member = Annotated[int, Depends(require_group_member)]
AccountOwner = Annotated[int, Depends(require_owned_media_account)]
Admin = Annotated[int, Depends(validate_admin_access)]
BeforeId = Annotated[int | None, Query(ge=1)]


def _to_response(result: Result, code: str) -> dict[str, Any]:
    if not result.success:
        raise ApiError(400, code, result.message)
    return {"success": True, "message": result.message}


async def _get_score_records(
    session: AsyncSession, user_id: int, before_id: int | None
) -> ScoreRecordsResponse:
    records = await ScoreRepository(session).list_records(
        user_id, limit=_SCORE_PAGE_SIZE + 1, before_id=before_id
    )
    return ScoreRecordsResponse(
        items=[
            ScoreRecordDto(
                id=record.id,
                delta=record.delta,
                balance=record.balance,
                reason=ScoreReason(record.reason),
                detail=record.detail,
                created_at=record.created_at,
            )
            for record in records[:_SCORE_PAGE_SIZE]
        ],
        has_more=len(records) > _SCORE_PAGE_SIZE,
    )


@router.get("/score_records", response_model=ScoreRecordsResponse)
async def list_my_score_records(
    user_id: Member, session: Session, before_id: BeforeId = None
) -> ScoreRecordsResponse:
    """查询本人的积分明细"""
    return await _get_score_records(session, user_id, before_id)


@router.get(
    "/admin/user/{target_user_id}/score_records", response_model=ScoreRecordsResponse
)
async def list_user_score_records(
    target_user_id: int, _: Admin, session: Session, before_id: BeforeId = None
) -> ScoreRecordsResponse:
    """管理员查询指定用户的积分明细"""
    return await _get_score_records(session, target_user_id, before_id)


@router.get("/issues", response_model=list[MediaIssueDto])
async def list_my_issues(
    request: Request, user_id: Member, session: Session
) -> list[MediaIssueDto]:
    """查询本人提交的片源报错"""
    return await MediaIssueService(request.app, session).list_own(user_id)


@router.post("/issues", response_model=ToggleResponse)
async def submit_issue(
    request: Request, payload: MediaIssueCreateDto, user_id: Member, session: Session
) -> dict[str, Any]:
    """提交片源报错；只能针对自己有账号的服务器"""
    await require_owned_media_account(payload.server_id, user_id, session)
    result = await MediaIssueService(request.app, session).submit(user_id, payload)
    return _to_response(result, "ISSUE_SUBMIT_FAILED")


@router.get("/admin/issues", response_model=list[AdminMediaIssueDto])
async def list_issues_for_admin(
    request: Request, _: Admin, session: Session, is_open: bool = True
) -> list[AdminMediaIssueDto]:
    """管理员查询待处理或最近处理的片源报错"""
    return await MediaIssueService(request.app, session).list_for_admin(is_open=is_open)


@router.post("/admin/issues/{issue_id}", response_model=ToggleResponse)
async def handle_issue(
    request: Request,
    issue_id: int,
    payload: MediaIssueHandleDto,
    admin_id: Admin,
    session: Session,
) -> dict[str, Any]:
    """管理员处理片源报错并通知提交人"""
    result = await MediaIssueService(request.app, session).handle(
        issue_id, status=payload.status, operator_id=admin_id, reply=payload.reply
    )
    return _to_response(result, "ISSUE_HANDLE_FAILED")


@router.get("/service_status", response_model=ServiceStatusDto)
async def get_service_status(
    request: Request, user_id: Member, session: Session
) -> ServiceStatusDto:
    """查询当前公告，以及本人所在媒体服务器是否在线"""
    service = ServerStatusService(request.app, session)
    return ServiceStatusDto(
        announcement=await service.get_announcement(),
        servers=await service.get_member_servers(user_id),
    )


@router.put("/admin/announcement", response_model=ToggleResponse)
async def publish_announcement(
    request: Request, payload: AnnouncementPublishDto, _: Admin, session: Session
) -> dict[str, Any]:
    """发布公告，替换现有公告"""
    result = await ServerStatusService(request.app, session).publish(payload)
    return _to_response(result, "ANNOUNCEMENT_FAILED")


@router.delete("/admin/announcement", response_model=ToggleResponse)
async def end_announcement(
    request: Request, _: Admin, session: Session, notify_group: bool = False
) -> dict[str, Any]:
    """结束当前公告"""
    result = await ServerStatusService(request.app, session).end(
        notify_group=notify_group
    )
    return _to_response(result, "ANNOUNCEMENT_FAILED")


@router.get("/accounts/{server_id}/devices", response_model=list[MediaDeviceDto])
async def list_devices(
    request: Request, server_id: int, user_id: AccountOwner, session: Session
) -> list[MediaDeviceDto]:
    """查询最近使用本人媒体账号的设备"""
    service = DeviceService(request.app.state.media_clients, session)
    return await service.list_devices(user_id, server_id)


@router.delete(
    "/accounts/{server_id}/devices/{session_id}", response_model=ToggleResponse
)
async def sign_out_device(
    request: Request,
    server_id: int,
    session_id: str,
    user_id: AccountOwner,
    session: Session,
) -> dict[str, Any]:
    """停止设备播放并使其退出登录"""
    service = DeviceService(request.app.state.media_clients, session)
    if not await service.sign_out(user_id, server_id, session_id):
        raise ApiError(404, "DEVICE_NOT_FOUND", "这台设备已经不在线了。")
    return {"success": True, "message": "已让该设备退出登录。"}


@router.get("/server_blocks", response_model=list[ServerBlockDto])
async def list_server_blocks(
    request: Request, user_id: CurrentUser, session: Session
) -> list[ServerBlockDto]:
    """查询本人在媒体服务器上被停用的账号，如多次输错密码后被锁定"""
    accounts = await MediaRepository(session).get_all_by_id(user_id)
    blocks = await AccountModeration(request.app, session).find_server_blocks(
        accounts, release_session=True
    )
    return [
        ServerBlockDto(server_id=server_id, reason=reason)
        for server_id, reason in blocks.items()
    ]


@router.get("/admin/overview", response_model=OverviewDto)
async def get_overview(request: Request, _: Admin, session: Session) -> OverviewDto:
    """管理员运营概览"""
    return await build_overview(request.app, session)


@router.get("/admin/users", response_model=UserLookupResponse)
async def find_users(
    request: Request,
    _: Admin,
    session: Session,
    query: Annotated[str, Query(max_length=100)] = "",
    state: AccountState | None = None,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> UserLookupResponse:
    """管理员按 Telegram 资料或媒体账号名查找用户"""
    return await UserLookupService(request.app, session).search(
        query, state=state, offset=offset
    )
