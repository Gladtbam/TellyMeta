"""通知路由、测试消息与运维告警记录。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from models.events import NotificationRouteCategory
from models.schemas import (
    NotificationRouteDeleteResponse,
    NotificationRouteMutationResponse,
    NotificationRoutesResponse,
    NotificationRouteTestRequest,
    NotificationRouteTestResponse,
    NotificationRouteUpsertDto,
    OpsAlertLogsPageResponse,
)
from routes.auth import validate_admin_access
from routes.dependencies import get_notification_service
from services.notification_route_service import NotificationRouteService
from services.notification_service import NotificationService

router = APIRouter(
    prefix="/api/settings",
    tags=["settings"],
    dependencies=[Depends(validate_admin_access)],
)


def _get_service(
    session: Annotated[AsyncSession, Depends(get_db)],
    notifications: Annotated[NotificationService, Depends(get_notification_service)],
) -> NotificationRouteService:
    return NotificationRouteService(session, notifications)


Service = Annotated[NotificationRouteService, Depends(_get_service)]


@router.get("/notification_routes", response_model=NotificationRoutesResponse)
async def get_notification_routes(service: Service) -> NotificationRoutesResponse:
    """获取全局通知路由、各服务器的独立路由与实际生效的结果"""
    return await service.describe()


@router.put("/notification_routes", response_model=NotificationRouteMutationResponse)
async def upsert_notification_route(
    data: NotificationRouteUpsertDto, service: Service
) -> NotificationRouteMutationResponse:
    """新增或更新全局或单台服务器的通知路由"""
    return NotificationRouteMutationResponse(
        success=True, message="通知路由配置已保存", route=await service.save(data)
    )


@router.delete(
    "/notification_routes/server/{server_id}/{category}",
    response_model=NotificationRouteDeleteResponse,
)
async def delete_server_notification_route(
    server_id: int, category: NotificationRouteCategory, service: Service
) -> NotificationRouteDeleteResponse:
    """删除服务器的独立路由，恢复为全局设置或关闭"""
    return await service.reset_server_route(server_id, category)


@router.post("/notifications/test", response_model=NotificationRouteTestResponse)
async def test_notification_route(
    data: NotificationRouteTestRequest,
    service: Service,
    admin_id: Annotated[int, Depends(validate_admin_access)],
) -> NotificationRouteTestResponse:
    """发送测试消息，确认已保存或正在填写的目标能够送达"""
    return await service.send_test(data, admin_id)


@router.get("/notifications/ops_logs", response_model=OpsAlertLogsPageResponse)
async def get_settings_ops_logs(
    service: Service,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
    event_type: str | None = None,
    severity: str | None = None,
    server_id: int | None = None,
) -> OpsAlertLogsPageResponse:
    """分页查询近 30 天的运维告警记录，可按事件、级别与服务器筛选"""
    return await service.list_ops_logs(
        limit=limit,
        offset=offset,
        event_type=event_type,
        severity=severity,
        server_id=server_id,
    )
