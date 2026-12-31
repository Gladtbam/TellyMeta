"""服务器、媒体库与媒体服务器管理员账号的管理。"""

import contextlib
import json

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Body,
    Depends,
    HTTPException,
    Request,
)
from sqlalchemy.ext.asyncio import AsyncSession

from clients.radarr_client import RadarrClient
from clients.sonarr_client import SonarrClient
from clients.tmdb_client import TmdbClient
from clients.tvdb_client import TvdbClient
from core.database import get_db
from models.orm import MEDIA_SERVER_TYPES, ServerInstance, ServerType
from models.schemas import (
    MAX_CODE_EXPIRY_DAYS,
    ArrServerDto,
    BindingUpdate,
    DefaultUserPolicyDto,
    DefaultUserPolicySyncResponse,
    LibraryDto,
    MediaAdminAccountDto,
    MediaAdminBindDto,
    NsfwLibraryDto,
    NsfwLibraryUpdateDto,
    SecurityLockStatusDto,
    ServerCreate,
    ServerDto,
    ServerUpdate,
    ToggleResponse,
)
from models.user_policy import (
    parse_server_default_user_policy,
    serialize_server_default_user_policy,
)
from repositories.server_repo import ServerRepository
from routes.auth import Operator, validate_admin_access
from routes.dependencies import (
    Libraries,
    get_radarr_clients,
    get_sonarr_clients,
    get_tmdb_client,
    get_tvdb_client,
)
from routes.responses import to_response
from services.account_service import AccountService
from services.admin_binding_service import AdminBindingService
from services.security_lock_service import SecurityLockService
from services.server_service import ServerService
from workers.nfo_worker import (
    rebuild_radarr_metadata_task,
    rebuild_sonarr_metadata_task,
)

router = APIRouter(prefix="/api/settings", tags=["settings"])


def mask_server_data(server: ServerInstance) -> dict:
    """脱敏并转换 ServerInstance"""
    data = {c.name: getattr(server, c.name) for c in server.__table__.columns}
    data["api_key"] = "******"
    # 旧版本不限制有效期；超出上限的值原样返回会使整页设置无法保存
    data["code_expiry_days"] = min(data["code_expiry_days"], MAX_CODE_EXPIRY_DAYS)

    # 路径映射 JSON -> List
    pm = data.get("path_mappings")
    mappings_list = []
    if isinstance(pm, str) and pm.strip():
        with contextlib.suppress(json.JSONDecodeError):
            pm_dict = json.loads(pm)
            for remote, local in pm_dict.items():
                mappings_list.append({"remote": remote, "local": local})
    data["path_mappings"] = mappings_list
    data["default_user_policy"] = parse_server_default_user_policy(
        data.get("default_user_policy")
    ).model_dump()
    return data


# --- Server Management APIs ---


@router.get(
    "/servers",
    dependencies=[Depends(validate_admin_access)],
    response_model=list[ServerDto],
)
async def get_servers(session: AsyncSession = Depends(get_db)):
    """获取服务器列表"""
    repo = ServerRepository(session)
    servers = await repo.get_all()
    return [mask_server_data(s) for s in servers]


@router.get(
    "/servers/{server_id}",
    dependencies=[Depends(validate_admin_access)],
    response_model=ServerDto,
)
async def get_server_detail(server_id: int, session: AsyncSession = Depends(get_db)):
    """获取服务器详情"""
    repo = ServerRepository(session)
    server = await repo.get_by_id(server_id)
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    return mask_server_data(server)


@router.post(
    "/servers",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def create_server(
    request: Request, data: ServerCreate, session: AsyncSession = Depends(get_db)
):
    """创建服务器实例并持久化有效期、播放时长保活与流量配额初始配置

    副作用：写入新服务器记录、初始化对应媒体/下载器客户端并刷新流量路由缓存。

    Args:
        request: FastAPI 请求对象。
        data: 创建服务器请求载荷。
        session: 异步数据库会话。

    Returns:
        包含成功状态与提示文案的字典。
    """
    result = await ServerService(request.app, session).add_server(data)
    return to_response(result)


@router.patch(
    "/servers/{server_id}",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_server(
    request: Request,
    server_id: int,
    data: ServerUpdate,
    session: AsyncSession = Depends(get_db),
):
    """按请求中显式传入的字段更新服务器配置，并同步客户端、公告与相关账号状态"""
    server = await ServerRepository(session).get_by_id(server_id)
    if server is None:
        raise HTTPException(status_code=404, detail="服务器不存在")
    result = await ServerService(request.app, session).update_server(server, data)
    return to_response(result)


@router.post(
    "/servers/{server_id}/sync_default_policy",
    dependencies=[Depends(validate_admin_access)],
    response_model=DefaultUserPolicySyncResponse,
)
async def sync_server_default_policy(
    request: Request,
    server_id: int,
    payload: DefaultUserPolicyDto | None = Body(default=None),
    session: AsyncSession = Depends(get_db),
):
    """保存（可选）并将指定服务器的默认 UserPolicy 同步应用至全部存量媒体账号"""
    repo = ServerRepository(session)
    server = await repo.get_by_id(server_id)
    if not server:
        raise HTTPException(status_code=404, detail="服务器不存在")
    if server.server_type not in MEDIA_SERVER_TYPES:
        raise HTTPException(
            status_code=400,
            detail="仅 Emby/Jellyfin 媒体服务器支持同步 UserPolicy",
        )

    if payload is not None:
        try:
            serialized = serialize_server_default_user_policy(
                payload, server.server_type
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        await repo.update(server_id, default_user_policy=serialized)

    result = await AccountService(request.app, session).sync_server_default_user_policy(
        server_id
    )
    extra = result.extra_data if isinstance(result.extra_data, dict) else {}
    if not result.success and "total_count" not in extra:
        status = 404 if extra.get("not_found") else 400
        raise HTTPException(status_code=status, detail=result.message)

    return DefaultUserPolicySyncResponse(
        success=result.success,
        message=result.message,
        total_count=int(extra.get("total_count", 0)),
        synced_count=int(extra.get("synced_count", 0)),
        skipped_count=int(extra.get("skipped_count", 0)),
        failed_count=int(extra.get("failed_count", 0)),
    )


@router.delete(
    "/servers/{server_id}",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def delete_server_endpoint(
    request: Request, server_id: int, session: AsyncSession = Depends(get_db)
):
    """删除服务器"""
    result = await ServerService(request.app, session).delete_server(server_id)
    return {"success": True, "message": result.message}


# --- Media Server Admin Binding APIs ---


@router.get(
    "/servers/{server_id}/admin_accounts",
    dependencies=[Depends(validate_admin_access)],
    response_model=list[MediaAdminAccountDto],
)
async def list_media_admin_accounts(
    request: Request, server_id: int, session: AsyncSession = Depends(get_db)
):
    """列出媒体服务器上的管理员账号及绑定情况"""
    try:
        return await AdminBindingService(request.app, session).list_accounts(server_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/servers/{server_id}/admin_accounts", response_model=ToggleResponse)
async def bind_media_admin_account(
    request: Request,
    server_id: int,
    payload: MediaAdminBindDto,
    operator: Operator,
    admin_id: int = Depends(validate_admin_access),
    session: AsyncSession = Depends(get_db),
):
    """将媒体服务器管理员账号绑定到当前管理员本人"""
    result = await AdminBindingService(request.app, session).bind(
        admin_id,
        server_id,
        payload.media_id,
        operator_name=operator,
    )
    return to_response(result)


@router.delete(
    "/servers/{server_id}/admin_accounts/{owner_id}", response_model=ToggleResponse
)
async def unbind_media_admin_account(
    request: Request,
    server_id: int,
    owner_id: int,
    operator: Operator,
    session: AsyncSession = Depends(get_db),
):
    """解除媒体服务器管理员账号绑定，不影响外部账号"""
    result = await AdminBindingService(request.app, session).unbind(
        owner_id,
        server_id,
        operator_name=operator,
    )
    return to_response(result)


# --- Security Lock APIs ---


@router.get(
    "/security_lock",
    dependencies=[Depends(validate_admin_access)],
    response_model=SecurityLockStatusDto,
)
async def get_security_lock_status(
    request: Request, session: AsyncSession = Depends(get_db)
):
    """获取媒体账号安全锁定概况"""
    status = await SecurityLockService(request.app, session).get_status()
    return SecurityLockStatusDto(
        total=status.total, locked=status.locked, pending=status.pending
    )


@router.post("/security_lock", response_model=ToggleResponse)
async def lock_all_media_accounts(
    request: Request,
    operator: Operator,
    session: AsyncSession = Depends(get_db),
):
    """一键停用全部媒体账号并通知用户，账号须由用户重置密码后恢复"""
    result = await SecurityLockService(request.app, session).lock_all(
        operator_name=operator
    )
    return to_response(result)


# --- NSFW Library APIs ---


@router.get(
    "/servers/{server_id}/nsfw_libraries",
    dependencies=[Depends(validate_admin_access)],
    response_model=list[NsfwLibraryDto],
)
async def get_nsfw_libs(server_id: int, service: Libraries):
    """获取NSFW库列表"""
    return await service.list_nsfw_libraries(server_id)


@router.post(
    "/servers/{server_id}/nsfw_libraries/{lib_id}",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def set_nsfw_library(
    server_id: int, lib_id: str, body: NsfwLibraryUpdateDto, service: Libraries
):
    """设置媒体库是否为 NSFW"""
    await service.set_nsfw(server_id, lib_id, is_nsfw=body.is_nsfw)
    action = "标记为" if body.is_nsfw else "取消"
    return ToggleResponse(success=True, message=f"已{action} NSFW 媒体库")


# --- Library Binding APIs ---


@router.get(
    "/servers/{server_id}/libraries",
    dependencies=[Depends(validate_admin_access)],
    response_model=list[LibraryDto],
)
async def get_libraries(server_id: int, service: Libraries):
    """获取库列表"""
    return await service.list_libraries(server_id)


@router.get(
    "/bindings/options",
    dependencies=[Depends(validate_admin_access)],
    response_model=list[ArrServerDto],
)
async def get_binding_options(service: Libraries):
    """获取绑定选项(Arr服务器列表)"""
    return await service.list_arr_servers()


@router.get("/arr/{server_id}/resources", dependencies=[Depends(validate_admin_access)])
async def get_arr_resources(server_id: int, service: Libraries):
    """获取Arr资源(质量配置文件和根文件夹)"""
    profiles, folders = await service.list_arr_resources(server_id)
    return {"profiles": profiles, "folders": folders}


@router.post(
    "/servers/{server_id}/bindings/{library_name}",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def save_binding(
    server_id: int, library_name: str, data: BindingUpdate, service: Libraries
):
    """保存库绑定"""
    await service.bind(
        server_id,
        library_name,
        arr_id=data.arr_id,
        quality_profile_id=data.quality_profile_id,
        root_folder=data.root_folder,
    )
    return ToggleResponse(success=True, message="绑定已保存")


@router.delete(
    "/servers/{server_id}/bindings/{library_name}",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def delete_binding(server_id: int, library_name: str, service: Libraries):
    """解除库绑定"""
    await service.unbind(server_id, library_name)
    return ToggleResponse(success=True, message="已解除绑定")


@router.post(
    "/servers/{server_id}/rebuild_metadata",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def rebuild_server_metadata(
    request: Request,
    server_id: int,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_db),
    sonarr_clients: dict[int, SonarrClient] = Depends(get_sonarr_clients),
    radarr_clients: dict[int, RadarrClient] = Depends(get_radarr_clients),
    tmdb_client: TmdbClient | None = Depends(get_tmdb_client),
    tvdb_client: TvdbClient | None = Depends(get_tvdb_client),
):
    """触发 Sonarr 元数据重建任务"""
    if not tmdb_client:
        raise HTTPException(
            status_code=400, detail="TMDB API Key 未配置，无法执行 NFO 重建任务"
        )

    repo = ServerRepository(session)
    server = await repo.get_by_id(server_id)

    if not server:
        raise HTTPException(status_code=404, detail="服务器不存在")

    if not server.allow_nfo:
        raise HTTPException(status_code=400, detail="该服务器未启用 NFO 生成功能")

    client = None
    if server.server_type == ServerType.SONARR:
        client = sonarr_clients.get(server_id)
    elif server.server_type == ServerType.RADARR:
        client = radarr_clients.get(server_id)
    else:
        raise HTTPException(
            status_code=400, detail="目前仅支持 Sonarr 和 Radarr 服务器"
        )

    if not client:
        raise HTTPException(status_code=500, detail="客户端未连接")

    # 添加后台任务（传入 server_id 以遵循该 Arr 实例的独立运维告警路由）
    if isinstance(client, SonarrClient):
        background_tasks.add_task(
            rebuild_sonarr_metadata_task,
            client,
            tmdb_client,
            tvdb_client,
            server_id=server_id,
        )
    elif isinstance(client, RadarrClient):
        background_tasks.add_task(
            rebuild_radarr_metadata_task,
            client,
            tmdb_client,
            server_id=server_id,
        )

    return {
        "success": True,
        "message": "元数据重建任务已在后台启动，请查看日志关注进度。",
    }
