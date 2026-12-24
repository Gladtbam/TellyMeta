"""小程序接口：TRaSH Guides 推荐配置同步。"""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from core.database import get_db
from core.errors import ApiError
from core.webapp_auth import validate_admin_access
from models.trash_guides import (
    TrashActionResponse,
    TrashApplyRequest,
    TrashGuideStatusDto,
    TrashPreviewResponse,
    TrashSyncResponse,
    TrashSyncSettings,
)
from services.trash_guides import TrashGuidesService, TrashSyncError

router = APIRouter(
    prefix="/api/settings",
    tags=["settings"],
    dependencies=[Depends(validate_admin_access)],
)


def _get_service(
    request: Request, session: Annotated[AsyncSession, Depends(get_db)]
) -> TrashGuidesService:
    return TrashGuidesService(request.app, session)


Service = Annotated[TrashGuidesService, Depends(_get_service)]


@contextmanager
def _api_errors() -> Iterator[None]:
    try:
        yield
    except TrashSyncError as exc:
        raise ApiError(exc.status_code, "TRASH_SYNC_FAILED", str(exc)) from exc


@router.get("/trash_guides", response_model=TrashGuideStatusDto)
async def get_trash_guide_status(service: Service) -> TrashGuideStatusDto:
    """查询本地指南的版本与下载进度"""
    await service.store.load()
    return service.status()


@router.post("/trash_guides/refresh", response_model=TrashGuideStatusDto)
async def refresh_trash_guide(service: Service) -> TrashGuideStatusDto:
    """在后台检查并下载新版指南；进度通过查询接口获取"""
    service.store.refresh()
    return service.status()


@router.get("/servers/{server_id}/trash", response_model=TrashSyncResponse)
async def get_trash_sync(server_id: int, service: Service) -> TrashSyncResponse:
    """获取一台 Sonarr / Radarr 的同步选择与可用选项"""
    with _api_errors():
        return await service.describe(server_id)


@router.put("/servers/{server_id}/trash", response_model=TrashActionResponse)
async def save_trash_sync(
    server_id: int, payload: TrashSyncSettings, service: Service
) -> TrashActionResponse:
    """保存同步选择；不会修改 Sonarr / Radarr"""
    with _api_errors():
        await service.save(server_id, payload)
    return TrashActionResponse(message="同步选择已保存")


@router.post("/servers/{server_id}/trash/preview", response_model=TrashPreviewResponse)
async def preview_trash_sync(server_id: int, service: Service) -> TrashPreviewResponse:
    """计算将要写入的改动，不做修改"""
    with _api_errors():
        return await service.preview(server_id)


@router.post("/servers/{server_id}/trash/apply", response_model=TrashActionResponse)
async def apply_trash_sync(
    server_id: int, payload: TrashApplyRequest, service: Service
) -> TrashActionResponse:
    """写入管理员确认过的改动"""
    with _api_errors():
        return TrashActionResponse(
            message=await service.apply(server_id, payload.fingerprint)
        )


@router.post("/servers/{server_id}/trash/restore", response_model=TrashActionResponse)
async def restore_trash_sync(server_id: int, service: Service) -> TrashActionResponse:
    """恢复到首次同步前的配置"""
    with _api_errors():
        return TrashActionResponse(message=await service.restore(server_id))
