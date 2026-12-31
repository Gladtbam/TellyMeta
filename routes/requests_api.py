"""成员搜索与提交求片。"""

from typing import Any

import httpx2
from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from core.errors import ApiError
from models.schemas import (
    MediaItemDto,
    MyRequestsResponse,
    RequestLibraryDto,
    RequestSubmitDto,
    ToggleResponse,
)
from routes.auth import (
    require_group_member,
    require_owned_media_account,
)
from routes.responses import to_response
from services.request_service import RequestService

router = APIRouter(prefix="/api/miniapp", tags=["miniapp"])


# --- Request API (求片) ---


async def _require_requestable_server(
    request: Request, session: AsyncSession, server_id: int
):
    """校验目标服务器存在、已开启求片且付费求片满足积分权限，否则统一抛出 HTTP 404/403 业务异常。

    Args:
        request: FastAPI 请求对象，用于初始化 ``RequestService`` 解析单服求片定价。
        session: 异步数据库会话。
        server_id: 目标媒体服务器 ID。

    Returns:
        校验通过的目标 ``ServerInstance``。
    """
    service = RequestService(request.app, session)
    server, _, allowed, code, message = await service.resolve_request_cost_and_access(
        server_id
    )
    if not allowed:
        status_code = 404 if code == "SERVER_NOT_FOUND" else 403
        raise ApiError(status_code, code, message)
    return server


@router.get(
    "/tools/{server_id}/request/libraries", response_model=list[RequestLibraryDto]
)
async def get_request_libraries(
    request: Request,
    server_id: int,
    user_id: int = Depends(require_owned_media_account),
    session: AsyncSession = Depends(get_db),
):
    """获取可求片的媒体库列表"""
    await _require_requestable_server(request, session, server_id)

    service = RequestService(request.app, session)
    return await service.get_requestable_libraries(server_id)


@router.get("/tools/{server_id}/request/search", response_model=list[MediaItemDto])
async def search_media(
    request: Request,
    server_id: int,
    library: str,
    query: str,
    user_id: int = Depends(require_owned_media_account),
    session: AsyncSession = Depends(get_db),
):
    """搜索媒体"""
    await _require_requestable_server(request, session, server_id)

    service = RequestService(request.app, session)
    try:
        return await service.search_media_items(server_id, library, query, user_id)
    except httpx2.HTTPStatusError as exc:
        status_code = 503 if exc.response.status_code == 503 else 502
        raise ApiError(
            status_code,
            "REQUEST_SEARCH_UPSTREAM_ERROR",
            f"搜索服务暂时不可用（上游返回 HTTP {exc.response.status_code}），请稍后重试",
        ) from exc
    except httpx2.HTTPError as exc:
        raise ApiError(
            503,
            "REQUEST_SEARCH_UPSTREAM_ERROR",
            "搜索服务连接异常，请稍后重试",
        ) from exc


@router.post("/tools/{server_id}/request/submit", response_model=ToggleResponse)
async def submit_request(
    request: Request,
    server_id: int,
    payload: RequestSubmitDto,
    user_id: int = Depends(require_owned_media_account),
    session: AsyncSession = Depends(get_db),
) -> dict[str, bool | str]:
    """提交求片请求"""
    await _require_requestable_server(request, session, server_id)

    service = RequestService(request.app, session)
    result = await service.submit_request_api(
        user_id, server_id, payload.library_name, payload.media_id
    )
    return to_response(result, "REQUEST_SUBMIT_FAILED")


@router.post(
    "/tools/{server_id}/request/{request_id}/follow", response_model=ToggleResponse
)
async def follow_request(
    request: Request,
    server_id: int,
    request_id: int,
    user_id: int = Depends(require_owned_media_account),
    session: AsyncSession = Depends(get_db),
) -> dict[str, bool | str]:
    """登记“我也想看”，入库或求片关闭时通知"""
    result = await RequestService(request.app, session).follow_request(
        request_id, user_id, server_id
    )
    return to_response(result, "REQUEST_FOLLOW_FAILED")


@router.delete("/tools/requests/{request_id}/follow", response_model=ToggleResponse)
async def unfollow_request(
    request: Request,
    request_id: int,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> dict[str, bool | str]:
    """取消“我也想看”"""
    result = await RequestService(request.app, session).unfollow_request(
        request_id, user_id
    )
    return to_response(result, "REQUEST_UNFOLLOW_FAILED")


@router.get("/tools/requests", response_model=MyRequestsResponse)
async def list_my_requests(
    request: Request,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> MyRequestsResponse:
    """查询本人提交与跟随的求片"""
    service = RequestService(request.app, session)
    return MyRequestsResponse(items=await service.get_user_requests(user_id))


@router.post("/tools/requests/{request_id}/cancel")
async def cancel_my_request(
    request: Request,
    request_id: int,
    user_id: int = Depends(require_group_member),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """申请人撤销待审核求片并释放全部预留积分"""
    service = RequestService(request.app, session)
    result = await service.cancel_request(request_id, user_id)
    return to_response(result, "REQUEST_CANCEL_FAILED")
