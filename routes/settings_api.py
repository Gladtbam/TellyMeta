import contextlib
import json
from datetime import datetime, timedelta
from typing import Annotated

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Body,
    Depends,
    HTTPException,
    Query,
    Request,
)
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import errors

from clients.bot_api import BotApiError, allow_join_queries
from clients.radarr_client import RadarrClient
from clients.sonarr_client import SonarrClient
from clients.tmdb_client import TmdbClient
from clients.tvdb_client import TvdbClient
from core.config import get_settings
from core.crontab import CrontabError, normalize_crontab
from core.database import get_db
from core.telegram_manager import TelethonClientWarper
from core.time_utils import get_configured_timezone, utc_now
from models.blind_boxes import BlindBoxConfigDto
from models.events import (
    ADMIN_DM_ALLOWED_CATEGORIES,
    DEFAULT_GLOBAL_ROUTE_TARGETS,
    GLOBAL_ROUTE_CATEGORIES,
    OPTIONAL_EVENT_LABELS,
    OPTIONAL_EVENT_SERVER_TYPES,
    ROUTE_CATEGORY_LABELS,
    SERVER_INHERITABLE_ROUTE_CATEGORIES,
    SERVER_OWNED_ROUTE_CATEGORIES,
    SERVER_ROUTE_CATEGORIES,
    SERVER_ROUTE_CATEGORY_LABELS,
    SERVER_TYPE_ROUTE_CATEGORIES,
    SERVER_TYPE_ROUTE_CATEGORY_LABELS,
    NotificationRouteCategory,
    NotificationRouteScope,
    NotificationTargetType,
    get_event_spec,
    get_optional_events_for_category,
)
from models.giveaways import GiveawayConfigDto
from models.orm import MEDIA_SERVER_TYPES, NotificationRoute, ServerInstance, ServerType
from models.schemas import (
    MAX_CODE_EXPIRY_DAYS,
    AdminDto,
    ArrServerDto,
    BindingUpdate,
    ChatDropGamesConfigResponse,
    ChatDropGamesConfigUpdateDto,
    ChatDropGamesStatusDto,
    CrontabPreviewResponse,
    DefaultUserPolicyDto,
    DefaultUserPolicySyncResponse,
    GroupFilterConfigUpdateDto,
    JoinGuardDto,
    JoinNoticeConfigUpdateDto,
    LeaderboardConfigUpdateDto,
    LibraryDto,
    LlmConfigUpdateDto,
    MediaAdminAccountDto,
    MediaAdminBindDto,
    MetadataConfigUpdateDto,
    MkvConfigUpdateDto,
    NotificationRouteDeleteResponse,
    NotificationRouteDto,
    NotificationRouteMutationResponse,
    NotificationRoutesResponse,
    NotificationRouteTestRequest,
    NotificationRouteTestResponse,
    NotificationRouteUpsertDto,
    NsfwLibraryDto,
    OpsAlertLogDto,
    OpsAlertLogsPageResponse,
    OpsConfigUpdateDto,
    OptionalEventOptionDto,
    PointsConfigUpdateDto,
    PolicyConfigUpdateDto,
    RouteAdminDto,
    RouteCategoryLabelOverrideDto,
    RouteCategoryMetaDto,
    SecurityLockStatusDto,
    ServerCategoryRouteStateDto,
    ServerCreate,
    ServerDto,
    ServerRouteOverviewDto,
    ServerUpdate,
    SubtitleConfigUpdateDto,
    SystemConfigResponse,
    ToggleResponse,
    TrafficConfigUpdateDto,
    WatchTimeConfigUpdateDto,
)
from models.user_policy import (
    parse_server_default_user_policy,
    serialize_server_default_user_policy,
)
from repositories.config_repo import ConfigRepository
from repositories.notification_repo import (
    NotificationRouteRepository,
    OpsAlertRepository,
)
from repositories.server_repo import ServerRepository
from routes.auth import validate_admin_access
from routes.dependencies import (
    get_notification_service,
    get_radarr_clients,
    get_sonarr_clients,
    get_telethon_client,
    get_tmdb_client,
    get_tvdb_client,
)
from services.account_service import AccountService
from services.admin_binding_service import AdminBindingService
from services.game_service import GameService
from services.job_schedule import preview_crontab
from services.notification_service import (
    NotificationService,
    resolve_server_route_precedence,
    resolve_tg_display_names,
)
from services.points_discount_announcement_service import (
    sync_points_discount_announcement,
)
from services.security_lock_service import SecurityLockService
from services.server_service import ServerService
from services.settings_service import SettingsServices
from services.user_service import UserService
from workers.nfo_worker import (
    rebuild_radarr_metadata_task,
    rebuild_sonarr_metadata_task,
)

settings = get_settings()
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


# --- System & Admin APIs ---

SYSTEM_KEY_MAP = {
    "enable_points": ConfigRepository.KEY_ENABLE_POINTS,
    "enable_verification": ConfigRepository.KEY_ENABLE_VERIFICATION,
    "enable_cleanup_inactive_users": ConfigRepository.KEY_ENABLE_CLEANUP_INACTIVE_USERS,
    "enable_mkv_process": ConfigRepository.KEY_ENABLE_MKV_PROCESS,
    "enable_llm_translate": ConfigRepository.KEY_ENABLE_LLM_TRANSLATE,
    "enable_leaderboards": ConfigRepository.KEY_ENABLE_LEADERBOARDS,
    "enable_watch_time_leaderboard": ConfigRepository.KEY_ENABLE_WATCH_TIME_LEADERBOARD,
    "enable_watch_time": ConfigRepository.KEY_ENABLE_WATCH_TIME,
    "enable_traffic": ConfigRepository.KEY_ENABLE_TRAFFIC,
    "enable_chat_drop_games": ConfigRepository.KEY_ENABLE_CHAT_DROP_GAMES,
    **{
        field: db_key
        for field, (db_key, _) in ConfigRepository.POINTS_SUB_SWITCHES.items()
    },
}


def _is_mkvtoolnix_available(app) -> bool:
    """判断当前运行环境是否已检测到 mkvtoolnix（优先读取启动时缓存的状态）"""
    state = getattr(app, "state", None)
    if state is None:
        return False
    if hasattr(state, "mkvtoolnix_available"):
        return bool(state.mkvtoolnix_available)
    return getattr(state, "task_queue", None) is not None


@router.get(
    "/system",
    dependencies=[Depends(validate_admin_access)],
    response_model=SystemConfigResponse,
)
async def get_system_config(request: Request, session: AsyncSession = Depends(get_db)):
    """获取管理后台系统配置快照（包含总开关、6 项积分细粒度子开关、生效态及策略参数）。

    Args:
        request: FastAPI 请求对象，用于读取运行时应用状态（如 mkvtoolnix 可用性）。
        session: 异步数据库会话。

    Returns:
        匹配 ``SystemConfigResponse`` 契约的系统配置字典。
    """
    repo = ConfigRepository(session)
    llm_cfg = await repo.get_llm_config()
    meta_cfg = await repo.get_metadata_config()
    points_cfg = await repo.get_points_config()
    discount_snapshot = await repo.get_points_discount_snapshot()
    policy_cfg = await repo.get_policy_config()
    ops_cfg = await repo.get_ops_config()
    watch_time_cfg = await repo.get_watch_time_config()
    traffic_cfg = await repo.get_traffic_config()
    games_cfg = await repo.get_chat_drop_games_config()
    games_status = await GameService(request.app, session).get_effective_games_status(
        games_cfg
    )
    return {
        "enable_points": await repo.get_settings(
            ConfigRepository.KEY_ENABLE_POINTS, "true"
        )
        == "true",
        "enable_verification": await repo.get_settings(
            ConfigRepository.KEY_ENABLE_VERIFICATION, "true"
        )
        == "true",
        "enable_cleanup_inactive_users": await repo.get_settings(
            ConfigRepository.KEY_ENABLE_CLEANUP_INACTIVE_USERS, "false"
        )
        == "true",
        "enable_mkv_process": await repo.get_settings(
            ConfigRepository.KEY_ENABLE_MKV_PROCESS, "true"
        )
        == "true",
        "enable_leaderboards": await repo.is_leaderboards_enabled(),
        "enable_watch_time_leaderboard": await repo.get_settings(
            ConfigRepository.KEY_ENABLE_WATCH_TIME_LEADERBOARD, "false"
        )
        == "true",
        "enable_watch_time": await repo.is_watch_time_enabled(),
        "enable_traffic": await repo.is_traffic_enabled(),
        "enable_chat_drop_games": games_cfg["enable_chat_drop_games"],
        "chat_drop_games_status": ChatDropGamesStatusDto(**games_status),
        "mkvtoolnix_available": _is_mkvtoolnix_available(request.app),
        "mkv_exclude_keywords": await repo.get_settings(
            ConfigRepository.KEY_MKV_EXCLUDE_KEYWORDS, ""
        )
        or "",
        "enable_llm_translate": llm_cfg["enable_llm_translate"],
        "ai_api_key_masked": "******" if llm_cfg["ai_api_key"] else "",
        "ai_base_url": llm_cfg["ai_base_url"],
        "ai_model": llm_cfg["ai_model"],
        "ai_temperature": llm_cfg["ai_temperature"],
        "ai_rpm": llm_cfg["ai_rpm"],
        "ai_rpd": llm_cfg["ai_rpd"],
        "ai_tpm": llm_cfg["ai_tpm"],
        "ai_concurrency": llm_cfg["ai_concurrency"],
        "tmdb_api_key_masked": "******" if meta_cfg["tmdb_api_key"] else "",
        "tvdb_api_key_masked": "******" if meta_cfg["tvdb_api_key"] else "",
        "effective_points_switches": await repo.get_effective_points_switches(),
        "points_discount_active": discount_snapshot.active,
        "points_discount_scheduled": discount_snapshot.scheduled,
        "points_discount_label": discount_snapshot.label,
        **points_cfg,
        **repo.get_group_filter_config(),
        **repo.get_join_notice_config(),
        "subtitle_formats": repo.get_subtitle_formats(),
        **repo.get_subtitle_limits(),
        "giveaways": repo.get_giveaway_config(),
        "blind_box": repo.get_blind_box_config(),
        **policy_cfg,
        **ops_cfg,
        **watch_time_cfg,
        **traffic_cfg,
    }


@router.get(
    "/system/games",
    dependencies=[Depends(validate_admin_access)],
    response_model=ChatDropGamesConfigResponse,
)
async def get_chat_drop_games_config_endpoint(
    request: Request,
    session: AsyncSession = Depends(get_db),
) -> ChatDropGamesConfigResponse:
    """获取聊天掉落与限时小游戏全量配置及 ADR-0004/WebApp 实时有效可用态。"""
    repo = ConfigRepository(session)
    cfg = await repo.get_chat_drop_games_config()
    status = await GameService(request.app, session).get_effective_games_status(cfg)
    return ChatDropGamesConfigResponse(
        **cfg,
        status=ChatDropGamesStatusDto(**status),
    )


@router.post(
    "/system/games",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_chat_drop_games_config_endpoint(
    request: Request,
    payload: ChatDropGamesConfigUpdateDto,
    session: AsyncSession = Depends(get_db),
):
    """更新聊天掉落与限时小游戏全量配置并即时刷新内存配置缓存。"""
    service = SettingsServices(request.app, session)
    result = await service.update_chat_drop_games_config(payload)
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {
        "success": True,
        "key": "chat_drop_games_config",
        "message": result.message,
    }


@router.get(
    "/system/crontab",
    dependencies=[Depends(validate_admin_access)],
    response_model=CrontabPreviewResponse,
)
async def preview_crontab_endpoint(
    expression: Annotated[str, Query(max_length=200)],
) -> CrontabPreviewResponse:
    """校验 crontab 表达式，并列出接下来的执行时间"""
    try:
        normalized = normalize_crontab(expression)
        runs = preview_crontab(normalized)
    except CrontabError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return CrontabPreviewResponse(
        expression=normalized,
        timezone=str(get_configured_timezone()),
        next_runs=[
            f"{run:%Y-%m-%d} 周{'一二三四五六日'[run.weekday()]} {run:%H:%M}"
            for run in runs
        ],
    )


@router.post(
    "/system/ops",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_ops_config_endpoint(
    request: Request,
    payload: OpsConfigUpdateDto,
    session: AsyncSession = Depends(get_db),
):
    """更新定时任务调度与运维策略配置"""
    service = SettingsServices(request.app, session)
    result = await service.update_ops_config(payload)
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {
        "success": True,
        "key": "ops_config",
        "message": result.message,
    }


@router.post(
    "/system/policy",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_policy_config_endpoint(
    request: Request,
    payload: PolicyConfigUpdateDto,
    session: AsyncSession = Depends(get_db),
):
    """更新入群验证超时与账号/求片宽限期配置"""
    service = SettingsServices(request.app, session)
    result = await service.update_policy_config(payload)
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {
        "success": True,
        "key": "policy_config",
        "message": result.message,
    }


@router.post(
    "/system/group_filter",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_group_filter_config_endpoint(
    request: Request,
    payload: GroupFilterConfigUpdateDto,
    session: AsyncSession = Depends(get_db),
):
    """更新主群的指令黑白名单与消息黑名单"""
    result = await SettingsServices(request.app, session).update_group_filter_config(
        payload
    )
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {"success": True, "key": "group_filter", "message": result.message}


@router.post(
    "/system/join_notice",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_join_notice_config_endpoint(
    request: Request,
    payload: JoinNoticeConfigUpdateDto,
    session: AsyncSession = Depends(get_db),
):
    """更新新成员必须阅读的入群须知"""
    result = await SettingsServices(request.app, session).update_join_notice_config(
        payload
    )
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {"success": True, "key": "join_notice", "message": result.message}


@router.post(
    "/system/subtitles",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_subtitle_config_endpoint(
    request: Request,
    payload: SubtitleConfigUpdateDto,
    session: AsyncSession = Depends(get_db),
):
    """更新允许上传的字幕格式与每人每天的上限"""
    result = await SettingsServices(request.app, session).update_subtitle_config(
        payload
    )
    return {"success": True, "key": "subtitles", "message": result.message}


@router.post(
    "/system/giveaways",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_giveaway_config_endpoint(
    request: Request,
    payload: GiveawayConfigDto,
    session: AsyncSession = Depends(get_db),
):
    """更新红包与抽奖的设置"""
    result = await SettingsServices(request.app, session).update_giveaway_config(
        payload
    )
    return {"success": True, "key": "giveaways", "message": result.message}


@router.post(
    "/system/blind_box",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_blind_box_config_endpoint(
    request: Request,
    payload: BlindBoxConfigDto,
    session: AsyncSession = Depends(get_db),
):
    """更新盲盒的价格、次数与内容"""
    result = await SettingsServices(request.app, session).update_blind_box_config(
        payload
    )
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {"success": True, "key": "blind_box", "message": result.message}


async def _read_join_guard(client: TelethonClientWarper) -> JoinGuardDto:
    try:
        guard = await client.get_join_guard()
    except (errors.RPCError, ConnectionError, TypeError, ValueError) as exc:
        logger.warning("查询审核 Bot 状态失败: {}", exc)
        raise HTTPException(
            status_code=503, detail="暂时无法从 Telegram 读取状态，请稍后重试"
        ) from exc
    return JoinGuardDto(is_allowed=guard.is_allowed, is_assigned=guard.is_assigned)


@router.get(
    "/join_guard",
    dependencies=[Depends(validate_admin_access)],
    response_model=JoinGuardDto,
)
async def get_join_guard_endpoint(
    client: TelethonClientWarper = Depends(get_telethon_client),
) -> JoinGuardDto:
    """查询申请入群时能否直接弹出小程序"""
    return await _read_join_guard(client)


@router.post(
    "/join_guard",
    dependencies=[Depends(validate_admin_access)],
    response_model=JoinGuardDto,
)
async def allow_join_guard_endpoint(
    client: TelethonClientWarper = Depends(get_telethon_client),
) -> JoinGuardDto:
    """允许 Bot 担任审核 Bot；之后仍需由群主在群内指定"""
    app_settings = get_settings()
    try:
        await allow_join_queries(app_settings.telegram_bot_token, app_settings.proxy)
    except BotApiError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return await _read_join_guard(client)


@router.post(
    "/system/leaderboards",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_leaderboard_config_endpoint(
    request: Request,
    payload: LeaderboardConfigUpdateDto,
    session: AsyncSession = Depends(get_db),
):
    """更新观看时长榜的发布时间"""
    result = await SettingsServices(request.app, session).update_leaderboard_config(
        payload
    )
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {"success": True, "key": "leaderboard_config", "message": result.message}


@router.post(
    "/system/watch-time",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_watch_time_config_endpoint(
    request: Request,
    payload: WatchTimeConfigUpdateDto,
    session: AsyncSession = Depends(get_db),
):
    """更新播放时长日上限、Emby 心跳间隔与断线宽限配置

    副作用：持久化配置并刷新缓存，同时热更新运行中 Emby 心跳任务触发周期。

    Args:
        request: FastAPI 请求对象，用于访问运行期应用状态与调度器。
        payload: 播放时长策略配置更新载荷。
        session: 异步数据库会话。

    Returns:
        包含成功状态、配置键 ``watch_time_config`` 与提示文案的字典。
    """
    service = SettingsServices(request.app, session)
    result = await service.update_watch_time_config(payload)
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {
        "success": True,
        "key": "watch_time_config",
        "message": result.message,
    }


@router.post(
    "/system/traffic",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_traffic_config_endpoint(
    request: Request,
    payload: TrafficConfigUpdateDto,
    session: AsyncSession = Depends(get_db),
):
    """更新 Nginx 流量 UDP 监听地址、端口与内存聚合刷盘间隔配置

    副作用：保存配置后按新参数热重载或绑定 ``TrafficService`` UDP 监听套接字。

    Args:
        request: FastAPI 请求对象，用于访问应用状态中的流量采集服务。
        payload: 流量监听及流量包单价配置更新载荷。
        session: 异步数据库会话。

    Returns:
        包含成功状态、配置键 ``traffic_config`` 与提示文案的字典。
    """
    service = SettingsServices(request.app, session)
    result = await service.update_traffic_config(payload)
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {
        "success": True,
        "key": "traffic_config",
        "message": result.message,
    }


@router.post(
    "/system/points",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_points_config_endpoint(
    request: Request,
    payload: PointsConfigUpdateDto,
    session: AsyncSession = Depends(get_db),
):
    """更新积分、签到与定价规则配置"""
    service = SettingsServices(request.app, session)
    result = await service.update_points_config(payload)
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {
        "success": True,
        "key": "points_config",
        "message": result.message,
    }


@router.post(
    "/system/metadata",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_metadata_config_endpoint(
    request: Request,
    payload: MetadataConfigUpdateDto,
    session: AsyncSession = Depends(get_db),
):
    """更新 TMDB/TVDB 元数据 API Key 并热重载客户端"""
    service = SettingsServices(request.app, session)
    result = await service.update_metadata_config(payload)
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {
        "success": True,
        "key": "metadata_config",
        "message": result.message,
    }


@router.post(
    "/system/llm",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_llm_config_endpoint(
    request: Request,
    payload: LlmConfigUpdateDto,
    session: AsyncSession = Depends(get_db),
):
    """更新 LLM 翻译配置并热重载全局 AI 客户端"""
    service = SettingsServices(request.app, session)
    result = await service.update_llm_config(payload)
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {
        "success": True,
        "key": "llm_config",
        "message": result.message,
    }


@router.post(
    "/system/mkv_exclude_keywords",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_mkv_exclude_keywords(
    payload: MkvConfigUpdateDto, session: AsyncSession = Depends(get_db)
):
    """更新 MKV 自动处理排除关键词配置"""
    repo = ConfigRepository(session)
    cleaned = "\n".join(
        ConfigRepository.parse_exclude_keywords(payload.mkv_exclude_keywords)
    )
    await repo.set_settings(ConfigRepository.KEY_MKV_EXCLUDE_KEYWORDS, cleaned)
    return {
        "success": True,
        "key": "mkv_exclude_keywords",
        "db_key": ConfigRepository.KEY_MKV_EXCLUDE_KEYWORDS,
        "message": "MKV 排除关键词已保存",
    }


@router.post(
    "/system/{key}/toggle",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def toggle_system_setting_endpoint(
    request: Request, key: str, session: AsyncSession = Depends(get_db)
):
    """切换系统配置"""
    db_key = SYSTEM_KEY_MAP.get(key)
    if not db_key:
        raise HTTPException(status_code=400, detail=f"Invalid key: {key}")
    # 未检测到 mkvtoolnix 时禁止切换 MKV 自动处理开关
    if key == "enable_mkv_process" and not _is_mkvtoolnix_available(request.app):
        raise HTTPException(
            status_code=400,
            detail="未检测到 mkvtoolnix (mkvmerge)，无法操作 MKV 自动处理开关",
        )
    service = SettingsServices(request.app, session)
    result = await service.toggle_system_setting(db_key)
    if not result.success:
        raise HTTPException(status_code=500, detail=result.message)
    repo = ConfigRepository(session)
    new_value = await repo.get_settings(db_key)
    if key == "enable_points":
        # 全局积分开关变动时同步折扣公告与调度（关闭时立即取消置顶并标记结束）
        await sync_points_discount_announcement(
            request.app,
            session,
            close_reason="points_disabled" if new_value != "true" else "manual",
        )
    return {
        "success": True,
        "key": key,
        "db_key": db_key,
        "new_state": new_value == "true",
        "message": result.message,
    }


@router.get(
    "/admins",
    dependencies=[Depends(validate_admin_access)],
    response_model=list[AdminDto],
)
async def get_admins(request: Request, session: AsyncSession = Depends(get_db)):
    """获取管理员列表"""
    return await SettingsServices(request.app, session).list_admins()


@router.post(
    "/admins/{user_id}/toggle",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def toggle_admin(
    request: Request, user_id: int, session: AsyncSession = Depends(get_db)
):
    """切换管理员状态"""
    service = SettingsServices(request.app, session)
    result = await service.toggle_admin(user_id)
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {"success": True, "message": result.message}


# --- Notification Routing, Test & Ops Alert APIs ---

_GLOBAL_ROUTE_CATEGORY_ORDER: tuple[NotificationRouteCategory, ...] = (
    GLOBAL_ROUTE_CATEGORIES
)
_SERVER_ROUTE_CATEGORY_ORDER: tuple[NotificationRouteCategory, ...] = (
    SERVER_ROUTE_CATEGORIES
)


def _route_orm_to_dto(route: NotificationRoute) -> NotificationRouteDto:
    """将数据库 ``NotificationRoute`` 记录转换为前端可消费的 ``NotificationRouteDto``。"""
    scope: str = (
        "server" if route.scope_type == NotificationRouteScope.SERVER else "global"
    )
    return NotificationRouteDto(
        id=route.id,
        scope_type="server" if scope == "server" else "global",
        server_id=route.server_id,
        category=str(route.category),
        target_type=str(route.target_type),
        target_chat_id=route.target_chat_id,
        target_topic_id=route.target_topic_id,
        escalate_admin_dm=bool(route.escalate_admin_dm),
        admin_ids=NotificationRouteRepository.parse_admin_ids(route.admin_ids_json),
        enabled_events=sorted(
            NotificationRouteRepository.parse_enabled_events(route.enabled_events_json)
        ),
        updated_at=route.updated_at,
    )


def _default_global_route_dto(
    category: NotificationRouteCategory,
) -> NotificationRouteDto:
    """当数据库尚未持久化指定全局类别路由时，生成内置默认路由视图。"""
    return NotificationRouteDto(
        id=None,
        scope_type="global",
        server_id=None,
        category=category.value,
        target_type=DEFAULT_GLOBAL_ROUTE_TARGETS.get(
            category, NotificationTargetType.DISABLED
        ).value,
        target_chat_id=None,
        target_topic_id=None,
        escalate_admin_dm=False,
        enabled_events=[],
        updated_at=None,
    )


def _default_server_disabled_route_dto(
    *,
    server_id: int,
    category: NotificationRouteCategory,
) -> NotificationRouteDto:
    """当单服独立类别尚未配置任何路由时，生成默认关闭态 (disabled) 展示 DTO。"""
    return NotificationRouteDto(
        id=None,
        scope_type="server",
        server_id=server_id,
        category=category.value,
        target_type=NotificationTargetType.DISABLED.value,
        target_chat_id=None,
        target_topic_id=None,
        escalate_admin_dm=False,
        enabled_events=[],
        updated_at=None,
    )


def _legacy_topic_to_route_dto(
    *,
    server_id: int,
    category: NotificationRouteCategory,
    legacy_topic_id: int,
) -> NotificationRouteDto:
    """将 ``ServerInstance`` 遗留话题字段合成为只读展示路由 DTO，与运行时回退语义一致。"""
    if legacy_topic_id > 0:
        return NotificationRouteDto(
            scope_type="server",
            server_id=server_id,
            category=category.value,
            target_type=NotificationTargetType.FORUM_TOPIC.value,
            target_chat_id=None,
            target_topic_id=int(legacy_topic_id),
            escalate_admin_dm=False,
            enabled_events=[],
        )
    return NotificationRouteDto(
        scope_type="server",
        server_id=server_id,
        category=category.value,
        target_type=NotificationTargetType.CHAT_OR_CHANNEL.value,
        target_chat_id=int(legacy_topic_id),
        target_topic_id=None,
        escalate_admin_dm=False,
        enabled_events=[],
    )


def _build_optional_events_catalog() -> dict[str, list[OptionalEventOptionDto]]:
    """构建按路由类别分组的默认关闭可选事件元数据字典（含适用服务器类型标识）。"""
    catalog: dict[str, list[OptionalEventOptionDto]] = {}
    all_categories = list(_GLOBAL_ROUTE_CATEGORY_ORDER) + [
        cat
        for cat in _SERVER_ROUTE_CATEGORY_ORDER
        if cat not in _GLOBAL_ROUTE_CATEGORY_ORDER
    ]
    for category in all_categories:
        options: list[OptionalEventOptionDto] = []
        for event in get_optional_events_for_category(category):
            spec = get_event_spec(event)
            options.append(
                OptionalEventOptionDto(
                    event=event.value,
                    label=OPTIONAL_EVENT_LABELS.get(event, event.value),
                    severity=spec.severity.value,
                    server_types=list(OPTIONAL_EVENT_SERVER_TYPES.get(event, ())),
                )
            )
        catalog[category.value] = options
    return catalog


def _build_category_metas(
    optional_events: dict[str, list[OptionalEventOptionDto]],
) -> list[RouteCategoryMetaDto]:
    """生成全局通知路由矩阵类别的展示标题、说明与允许目标列表。"""
    base_targets = [
        NotificationTargetType.DISABLED.value,
        NotificationTargetType.MAIN_CHAT.value,
        NotificationTargetType.FORUM_TOPIC.value,
        NotificationTargetType.CHAT_OR_CHANNEL.value,
    ]
    metas: list[RouteCategoryMetaDto] = []
    for category in _GLOBAL_ROUTE_CATEGORY_ORDER:
        label, desc = ROUTE_CATEGORY_LABELS[category]
        allowed_targets = list(base_targets)
        if category in ADMIN_DM_ALLOWED_CATEGORIES:
            allowed_targets.append(NotificationTargetType.ADMIN_DM_GROUP.value)
        metas.append(
            RouteCategoryMetaDto(
                category=category.value,
                label=label,
                description=desc,
                allowed_target_types=allowed_targets,
                supports_escalate_admin_dm=(
                    category == NotificationRouteCategory.OPS_ALERT
                ),
                inherits_global=False,
                optional_events=optional_events.get(category.value, []),
            )
        )
    return metas


def _build_server_category_metas(
    optional_events: dict[str, list[OptionalEventOptionDto]],
) -> list[RouteCategoryMetaDto]:
    """生成单服「通知」页签各路由类别的元数据（含按服务器类型定制的标题/说明、允许目标、高危抄送与是否继承全局标识）。"""
    base_targets = [
        NotificationTargetType.DISABLED.value,
        NotificationTargetType.MAIN_CHAT.value,
        NotificationTargetType.FORUM_TOPIC.value,
        NotificationTargetType.CHAT_OR_CHANNEL.value,
    ]
    metas: list[RouteCategoryMetaDto] = []
    for category in _SERVER_ROUTE_CATEGORY_ORDER:
        label, desc = SERVER_ROUTE_CATEGORY_LABELS.get(
            category, ROUTE_CATEGORY_LABELS[category]
        )
        allowed_targets = list(base_targets)
        if category in ADMIN_DM_ALLOWED_CATEGORIES:
            allowed_targets.append(NotificationTargetType.ADMIN_DM_GROUP.value)
        # 收集当前路由类别在各服务器类型下的定制标题与说明
        per_type_labels = {
            srv_type: RouteCategoryLabelOverrideDto(label=t_label, description=t_desc)
            for srv_type, cat_map in SERVER_TYPE_ROUTE_CATEGORY_LABELS.items()
            if category in cat_map
            for t_label, t_desc in (cat_map[category],)
        }
        metas.append(
            RouteCategoryMetaDto(
                category=category.value,
                label=label,
                description=desc,
                allowed_target_types=allowed_targets,
                supports_escalate_admin_dm=(
                    category == NotificationRouteCategory.OPS_ALERT
                ),
                inherits_global=(category in SERVER_INHERITABLE_ROUTE_CATEGORIES),
                optional_events=optional_events.get(category.value, []),
                server_type_labels=per_type_labels,
            )
        )
    return metas


async def _load_route_admins(
    service: NotificationService, session: AsyncSession
) -> list[RouteAdminDto]:
    """列出可指定为接收人的管理员。"""
    admin_ids = sorted(await service.get_admin_ids(session))
    names = await resolve_tg_display_names(service.app, admin_ids)
    return [
        RouteAdminDto(id=uid, name=name)
        for uid, name in zip(admin_ids, names, strict=True)
    ]


async def _ensure_route_admins(
    admin_ids: list[int], service: NotificationService, session: AsyncSession
) -> None:
    """拒绝把非管理员设为管理员私聊的接收人。"""
    if not admin_ids:
        return
    if unknown := set(admin_ids) - await service.get_admin_ids(session):
        ids = "、".join(map(str, sorted(unknown)))
        raise HTTPException(
            status_code=400, detail=f"所选接收人已不是管理员：{ids}，请重新选择"
        )


@router.get(
    "/notification_routes",
    dependencies=[Depends(validate_admin_access)],
    response_model=NotificationRoutesResponse,
)
async def get_notification_routes(
    session: AsyncSession = Depends(get_db),
    notification_service: NotificationService = Depends(get_notification_service),
) -> NotificationRoutesResponse:
    """获取全局通知路由矩阵、各服务器独立通知路由及生效解析视图。"""
    route_repo = NotificationRouteRepository(session)
    server_repo = ServerRepository(session)

    all_routes = await route_repo.get_all_routes()
    servers = await server_repo.get_all()

    global_by_cat: dict[str, NotificationRouteDto] = {}
    server_route_dtos: list[NotificationRouteDto] = []
    server_overrides: dict[tuple[int, str], NotificationRouteDto] = {}

    for route in all_routes:
        dto = _route_orm_to_dto(route)
        if route.scope_type == NotificationRouteScope.GLOBAL:
            global_by_cat[dto.category] = dto
        elif route.scope_type == NotificationRouteScope.SERVER and route.server_id:
            server_route_dtos.append(dto)
            server_overrides[(int(route.server_id), dto.category)] = dto

    global_routes = [
        global_by_cat.get(cat.value) or _default_global_route_dto(cat)
        for cat in _GLOBAL_ROUTE_CATEGORY_ORDER
    ]
    global_lookup = {dto.category: dto for dto in global_routes}

    server_overviews: list[ServerRouteOverviewDto] = []
    for srv in servers:
        categories_state: dict[str, ServerCategoryRouteStateDto] = {}
        applicable_cats = SERVER_TYPE_ROUTE_CATEGORIES.get(
            str(srv.server_type), _SERVER_ROUTE_CATEGORY_ORDER
        )
        for cat in applicable_cats:
            legacy_topic: int | None = None
            if cat == NotificationRouteCategory.MEDIA_LIBRARY and srv.notify_topic_id:
                legacy_topic = int(srv.notify_topic_id)
            elif (
                cat == NotificationRouteCategory.MEDIA_REQUEST
                and srv.request_notify_topic_id
            ):
                legacy_topic = int(srv.request_notify_topic_id)

            override = server_overrides.get((srv.id, cat.value))
            global_dto = global_lookup.get(cat.value)
            source, chosen = resolve_server_route_precedence(
                server_override=override,
                global_route=global_dto,
                legacy_topic_id=legacy_topic,
                category=cat,
            )
            if source == "server_override" and chosen is not None:
                categories_state[cat.value] = ServerCategoryRouteStateDto(
                    category=cat.value,
                    source="server_override",
                    is_override=True,
                    effective=chosen,
                    override=chosen,
                    legacy_topic_id=legacy_topic,
                )
            elif source == "legacy_topic" and legacy_topic:
                categories_state[cat.value] = ServerCategoryRouteStateDto(
                    category=cat.value,
                    source="legacy_topic",
                    is_override=False,
                    effective=_legacy_topic_to_route_dto(
                        server_id=srv.id,
                        category=cat,
                        legacy_topic_id=legacy_topic,
                    ),
                    override=None,
                    legacy_topic_id=legacy_topic,
                )
            elif source == "default_disabled":
                categories_state[cat.value] = ServerCategoryRouteStateDto(
                    category=cat.value,
                    source="default_disabled",
                    is_override=False,
                    effective=_default_server_disabled_route_dto(
                        server_id=srv.id,
                        category=cat,
                    ),
                    override=None,
                    legacy_topic_id=legacy_topic,
                )
            else:
                categories_state[cat.value] = ServerCategoryRouteStateDto(
                    category=cat.value,
                    source="global",
                    is_override=False,
                    effective=chosen or global_dto or _default_global_route_dto(cat),
                    override=None,
                    legacy_topic_id=legacy_topic,
                )

        server_overviews.append(
            ServerRouteOverviewDto(
                server_id=srv.id,
                server_name=srv.name,
                server_type=str(srv.server_type),
                notify_topic_id=srv.notify_topic_id,
                request_notify_topic_id=srv.request_notify_topic_id,
                categories=categories_state,
            )
        )

    optional_events = _build_optional_events_catalog()
    configured_chat_id = int(getattr(settings, "telegram_chat_id", 0) or 0)
    return NotificationRoutesResponse(
        global_routes=global_routes,
        server_routes=server_route_dtos,
        servers=server_overviews,
        categories=_build_category_metas(optional_events),
        server_categories=_build_server_category_metas(optional_events),
        optional_events=optional_events,
        admins=await _load_route_admins(notification_service, session),
        telegram_chat_id_configured=bool(configured_chat_id),
        telegram_chat_id=configured_chat_id if configured_chat_id else None,
    )


@router.put(
    "/notification_routes",
    dependencies=[Depends(validate_admin_access)],
    response_model=NotificationRouteMutationResponse,
)
async def upsert_notification_route(
    data: NotificationRouteUpsertDto,
    session: AsyncSession = Depends(get_db),
    notification_service: NotificationService = Depends(get_notification_service),
) -> NotificationRouteMutationResponse:
    """新增或更新全局默认通知路由或单服覆盖通知路由。"""
    if data.scope_type == NotificationRouteScope.SERVER:
        assert data.server_id is not None
        server = await ServerRepository(session).get_by_id(data.server_id)
        if server is None:
            raise HTTPException(status_code=404, detail="目标服务器不存在")
    await _ensure_route_admins(data.admin_ids, notification_service, session)

    route = await NotificationRouteRepository(session).upsert_route(
        scope_type=data.scope_type,
        server_id=data.server_id,
        category=data.category,
        target_type=data.target_type,
        target_chat_id=data.target_chat_id,
        target_topic_id=data.target_topic_id,
        escalate_admin_dm=data.escalate_admin_dm,
        admin_ids=data.admin_ids,
        enabled_events=data.enabled_events,
    )
    return NotificationRouteMutationResponse(
        success=True,
        message="通知路由配置已保存",
        route=_route_orm_to_dto(route),
    )


@router.delete(
    "/notification_routes/server/{server_id}/{category}",
    dependencies=[Depends(validate_admin_access)],
    response_model=NotificationRouteDeleteResponse,
)
async def delete_server_notification_route(
    request: Request,
    server_id: int,
    category: NotificationRouteCategory,
    session: AsyncSession = Depends(get_db),
) -> NotificationRouteDeleteResponse:
    """删除指定服务器的通知覆盖路由，并清理对应遗留话题字段使其真正恢复继承全局默认规则。"""
    server_repo = ServerRepository(session)
    server = await server_repo.get_by_id(server_id)
    if server is None:
        raise HTTPException(status_code=404, detail="目标服务器不存在")

    deleted = await NotificationRouteRepository(session).delete_server_route(
        server_id, category
    )
    # 同步清理迁移后仍保留的遗留话题列，避免全局路由为 disabled 时错误回退至旧话题
    legacy_cleared = False
    if category == NotificationRouteCategory.MEDIA_LIBRARY and (
        server.notify_topic_id is not None
    ):
        await server_repo.update(server_id, notify_topic_id=None)
        legacy_cleared = True
    elif category == NotificationRouteCategory.MEDIA_REQUEST and (
        server.request_notify_topic_id is not None
    ):
        await server_repo.update(server_id, request_notify_topic_id=None)
        legacy_cleared = True

    if category in SERVER_OWNED_ROUTE_CATEGORIES:
        msg = (
            "已清除本服通知配置，恢复默认关闭状态"
            if (deleted or legacy_cleared)
            else "该服务器当前未配置此类别的独立通知"
        )
    else:
        msg = (
            "已清除单服覆盖，恢复继承全局默认路由"
            if (deleted or legacy_cleared)
            else "该服务器当前未配置此类别的独立覆盖路由"
        )
    return NotificationRouteDeleteResponse(
        success=True,
        deleted=deleted,
        message=msg,
    )


def _parse_ops_targets(raw_json: str | None) -> list[str]:
    """安全解析运维告警日志中序列化的目标列表 JSON。"""
    if not raw_json:
        return []
    with contextlib.suppress(TypeError, ValueError):
        parsed = json.loads(raw_json)
        if isinstance(parsed, list):
            return [str(x) for x in parsed]
    return []


async def query_recent_ops_logs_page(
    session: AsyncSession,
    *,
    now: datetime,
    limit: int = 20,
    offset: int = 0,
    event_type: str | None = None,
    severity: str | None = None,
    server_id: int | None = None,
) -> OpsAlertLogsPageResponse:
    """统一查询近 30 天内分页运维告警日志并关联服务器名称（供后台与 Mini App 管理员共用）。"""
    since = now - timedelta(days=30)
    ops_repo = OpsAlertRepository(session)
    items = await ops_repo.list_logs(
        limit=limit,
        offset=offset,
        event_type=event_type,
        severity=severity,
        server_id=server_id,
        since=since,
    )
    total = await ops_repo.count_logs(
        event_type=event_type,
        severity=severity,
        server_id=server_id,
        since=since,
    )
    servers = await ServerRepository(session).get_all()
    server_names = {srv.id: srv.name for srv in servers}

    dtos = [
        OpsAlertLogDto(
            id=entry.id,
            source_key=entry.source_key,
            server_id=entry.server_id,
            server_name=(
                server_names.get(entry.server_id)
                if entry.server_id is not None
                else None
            ),
            event_type=str(entry.event_type),
            severity=str(entry.severity),
            title=entry.title,
            body_text=entry.body_text,
            delivered_targets=_parse_ops_targets(entry.delivered_targets_json),
            delivery_status=entry.delivery_status,
            error_message=entry.error_message,
            created_at=entry.created_at,
        )
        for entry in items
    ]
    return OpsAlertLogsPageResponse(
        items=dtos,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/notifications/test",
    dependencies=[Depends(validate_admin_access)],
    response_model=NotificationRouteTestResponse,
)
async def test_notification_route(
    request: Request,
    data: NotificationRouteTestRequest,
    session: AsyncSession = Depends(get_db),
    admin_id: int = Depends(validate_admin_access),
    notification_service: NotificationService = Depends(get_notification_service),
) -> NotificationRouteTestResponse:
    """发送 ``SYSTEM_TEST`` 实测通知，验证已保存路由或候选目标参数是否通畅。"""
    server_name = "系统全局"
    if data.server_id is not None:
        server = await ServerRepository(session).get_by_id(data.server_id)
        if server is None:
            raise HTTPException(status_code=404, detail="目标服务器不存在")
        server_name = server.name
    await _ensure_route_admins(data.admin_ids, notification_service, session)

    operator_name = await UserService(request.app, session).resolve_user_display_name(
        admin_id if isinstance(admin_id, int) else None,
        fallback="管理员",
    )
    target_desc = (
        data.target_type.value if data.target_type is not None else "当前生效路由"
    )
    sent = await notification_service.send_test_to_route(
        category=data.category,
        server_id=data.server_id,
        server_name=server_name,
        target_type=data.target_type,
        target_chat_id=data.target_chat_id,
        target_topic_id=data.target_topic_id,
        escalate_admin_dm=data.escalate_admin_dm,
        admin_ids=data.admin_ids,
        operator_name=operator_name,
        target_description=target_desc,
        message=data.message or "这是一条系统通知通路测试消息。",
        session=session,
    )

    report = getattr(notification_service, "last_test_report", None)
    if report is not None:
        delivered = list(report.delivered_targets)
        err_msg = "; ".join(report.errors) if report.errors else None
        if delivered and not err_msg:
            return NotificationRouteTestResponse(
                success=True,
                message=f"测试消息已成功发送至 {len(delivered)} 个目标",
                delivered_targets=delivered,
                error=None,
            )
        if delivered and err_msg:
            return NotificationRouteTestResponse(
                success=True,
                message=f"测试消息已部分送达（{len(delivered)} 个目标成功），部分失败",
                delivered_targets=delivered,
                error=err_msg,
            )
        final_error = err_msg or "测试消息未送达任何目标"
        return NotificationRouteTestResponse(
            success=False,
            message=final_error,
            delivered_targets=[],
            error=final_error,
        )

    if sent is not None:
        return NotificationRouteTestResponse(
            success=True,
            message="测试消息发送成功",
            delivered_targets=[target_desc],
            error=None,
        )
    return NotificationRouteTestResponse(
        success=False,
        message="测试消息发送失败或目标不可用",
        delivered_targets=[],
        error="测试消息发送失败或目标不可用",
    )


@router.get(
    "/notifications/ops_logs",
    dependencies=[Depends(validate_admin_access)],
    response_model=OpsAlertLogsPageResponse,
)
async def get_settings_ops_logs(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    event_type: str | None = Query(default=None),
    severity: str | None = Query(default=None),
    server_id: int | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
) -> OpsAlertLogsPageResponse:
    """分页查询近 30 天系统运维告警记录，支持事件类型、级别与服务器筛选。"""
    now = utc_now()
    return await query_recent_ops_logs_page(
        session,
        now=now,
        limit=limit,
        offset=offset,
        event_type=event_type,
        severity=severity,
        server_id=server_id,
    )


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
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {"success": True, "message": result.message}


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
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {"success": True, "message": result.message}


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


async def _resolve_operator_name(
    request: Request, session: AsyncSession, admin_id: int
) -> str:
    return await UserService(request.app, session).resolve_user_display_name(
        admin_id, fallback="管理员"
    )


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
    admin_id: int = Depends(validate_admin_access),
    session: AsyncSession = Depends(get_db),
):
    """将媒体服务器管理员账号绑定到当前管理员本人"""
    result = await AdminBindingService(request.app, session).bind(
        admin_id,
        server_id,
        payload.media_id,
        operator_name=await _resolve_operator_name(request, session, admin_id),
    )
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {"success": True, "message": result.message}


@router.delete(
    "/servers/{server_id}/admin_accounts/{owner_id}", response_model=ToggleResponse
)
async def unbind_media_admin_account(
    request: Request,
    server_id: int,
    owner_id: int,
    admin_id: int = Depends(validate_admin_access),
    session: AsyncSession = Depends(get_db),
):
    """解除媒体服务器管理员账号绑定，不影响外部账号"""
    result = await AdminBindingService(request.app, session).unbind(
        owner_id,
        server_id,
        operator_name=await _resolve_operator_name(request, session, admin_id),
    )
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {"success": True, "message": result.message}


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
    admin_id: int = Depends(validate_admin_access),
    session: AsyncSession = Depends(get_db),
):
    """一键停用全部媒体账号并通知用户，账号须由用户重置密码后恢复"""
    result = await SecurityLockService(request.app, session).lock_all(
        operator_name=await _resolve_operator_name(request, session, admin_id)
    )
    return {"success": True, "message": result.message}


# --- NSFW Library APIs ---


@router.get(
    "/servers/{server_id}/nsfw_libraries",
    dependencies=[Depends(validate_admin_access)],
    response_model=list[NsfwLibraryDto],
)
async def get_nsfw_libs(
    request: Request, server_id: int, session: AsyncSession = Depends(get_db)
):
    """获取NSFW库列表"""
    service = SettingsServices(request.app, session)
    try:
        return await service.get_nsfw_libraries_data(server_id)
    except Exception as e:  # pylint: disable=broad-exception-caught
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post(
    "/servers/{server_id}/nsfw_libraries/{lib_id}/toggle",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def toggle_nsfw_lib(
    request: Request,
    server_id: int,
    lib_id: str,
    session: AsyncSession = Depends(get_db),
):
    """切换NSFW库状态"""
    service = SettingsServices(request.app, session)
    try:
        result = await service.toggle_nsfw_library(server_id, lib_id)
    except Exception as e:  # pylint: disable=broad-exception-caught
        raise HTTPException(status_code=500, detail=str(e)) from e
    if not result.success:
        raise HTTPException(status_code=400, detail=result.message)
    return {"success": True, "message": result.message}


# --- Library Binding APIs ---


@router.get(
    "/servers/{server_id}/libraries",
    dependencies=[Depends(validate_admin_access)],
    response_model=list[LibraryDto],
)
async def get_libraries(
    request: Request, server_id: int, session: AsyncSession = Depends(get_db)
):
    """获取库列表"""
    service = SettingsServices(request.app, session)
    try:
        return await service.get_libraries_data(server_id)
    except Exception as e:  # pylint: disable=broad-exception-caught
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.get(
    "/bindings/options",
    dependencies=[Depends(validate_admin_access)],
    response_model=list[ArrServerDto],
)
async def get_binding_options(
    request: Request, session: AsyncSession = Depends(get_db)
):
    """获取绑定选项(Arr服务器列表)"""
    service = SettingsServices(request.app, session)
    return await service.get_arr_servers_data()


@router.get("/arr/{server_id}/resources", dependencies=[Depends(validate_admin_access)])
async def get_arr_resources(
    request: Request, server_id: int, session: AsyncSession = Depends(get_db)
):
    """获取Arr资源(质量配置文件和根文件夹)"""
    service = SettingsServices(request.app, session)
    try:
        profiles, folders = await service.get_arr_resources(server_id)
        return {"profiles": profiles, "folders": folders}
    except Exception as e:  # pylint: disable=broad-exception-caught
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.post(
    "/servers/{server_id}/bindings/{library_name}",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def save_binding(
    request: Request,
    server_id: int,
    library_name: str,
    data: BindingUpdate,
    session: AsyncSession = Depends(get_db),
):
    """保存库绑定"""
    service = SettingsServices(request.app, session)
    try:
        await service.save_library_binding(
            library_name,
            server_id,
            data.arr_id,
            data.quality_profile_id,
            data.root_folder,
        )
        return {"success": True, "message": "绑定已保存"}
    except Exception as e:  # pylint: disable=broad-exception-caught
        raise HTTPException(status_code=500, detail=str(e)) from e


@router.delete(
    "/servers/{server_id}/bindings/{library_name}",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def delete_binding(
    request: Request,
    server_id: int,
    library_name: str,
    session: AsyncSession = Depends(get_db),
):
    """解除库绑定"""
    service = SettingsServices(request.app, session)
    try:
        await service.unbind_library(server_id, library_name)
        return {"success": True, "message": "已解除绑定"}
    except Exception as e:  # pylint: disable=broad-exception-caught
        raise HTTPException(status_code=500, detail=str(e)) from e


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
