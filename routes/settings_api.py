"""系统设置与 Bot 管理员。"""

from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
)
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import errors

from clients.bot_api import BotApiError, allow_join_queries
from core.config import get_settings
from core.crontab import CrontabError, normalize_crontab
from core.database import get_db
from core.telegram_manager import TelethonClientWarper
from core.time_utils import get_configured_timezone
from models.blind_boxes import BlindBoxConfigDto, BoxValuesDto
from models.games import RiddleBankResponse, RiddleBankUpdateDto, RiddleDto
from models.giveaways import GiveawayConfigDto
from models.schemas import (
    AdminDto,
    ChatDropGamesConfigResponse,
    ChatDropGamesConfigUpdateDto,
    ChatDropGamesStatusDto,
    CrontabPreviewResponse,
    GroupFilterConfigUpdateDto,
    HumanCheckConfigUpdateDto,
    JoinGuardDto,
    JoinNoticeConfigUpdateDto,
    JoinWelcomeConfigUpdateDto,
    LeaderboardConfigUpdateDto,
    LlmConfigUpdateDto,
    MetadataConfigUpdateDto,
    MkvConfigUpdateDto,
    OpsConfigUpdateDto,
    PointsConfigUpdateDto,
    PolicyConfigUpdateDto,
    SubtitleConfigUpdateDto,
    SystemConfigResponse,
    ToggleResponse,
    TrafficConfigUpdateDto,
    UsernameConfigUpdateDto,
    WatchTimeConfigUpdateDto,
)
from repositories import settings_schema as schema
from repositories.config_repo import ConfigRepository
from routes.auth import validate_admin_access
from routes.dependencies import Settings, get_telethon_client
from routes.responses import to_response
from services.game_service import GameService
from services.games.riddle_rules import list_builtin_riddles
from services.giveaways.blind_boxes import BlindBoxService
from services.human_check import HumanCheck
from services.job_schedule import preview_crontab

router = APIRouter(prefix="/api/settings", tags=["settings"])


settings = get_settings()


# --- System & Admin APIs ---

# 前端开关名称对应的数据库键
_SWITCH_KEYS = {
    name: setting.key
    for group in (schema.SWITCHES, schema.POINTS_SWITCHES)
    for name, setting in group.items()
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
    repo = ConfigRepository
    llm = repo.get_llm_config()
    metadata = repo.get_metadata_config()
    discount = repo.get_points_discount_snapshot()
    human_check = HumanCheck.load()
    games_status = await GameService(request.app, session).get_effective_games_status(
        repo.get_chat_drop_games_config()
    )
    return {
        **repo.read_group(schema.SWITCHES),
        "chat_drop_games_status": ChatDropGamesStatusDto(**games_status),
        "mkvtoolnix_available": _is_mkvtoolnix_available(request.app),
        **repo.read_group(schema.MKV),
        **llm,
        "ai_api_key_masked": "******" if llm["ai_api_key"] else "",
        "tmdb_api_key_masked": "******" if metadata["tmdb_api_key"] else "",
        "tvdb_api_key_masked": "******" if metadata["tvdb_api_key"] else "",
        "effective_points_switches": repo.get_effective_points_switches(),
        "points_discount_active": discount.active,
        "points_discount_scheduled": discount.scheduled,
        "points_discount_label": discount.label,
        **repo.get_points_config(),
        **repo.get_group_filter_config(),
        **repo.get_username_config(),
        **repo.get_join_welcome_config(),
        **repo.get_join_notice_config(),
        "turnstile_site_key": human_check.site_key if human_check else "",
        **repo.get_subtitle_config(),
        "giveaways": repo.get_giveaway_config(),
        "blind_box": repo.get_blind_box_config(),
        **repo.get_policy_config(),
        **repo.get_ops_config(),
        **repo.get_watch_time_config(),
        **repo.get_traffic_config(),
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
    cfg = repo.get_chat_drop_games_config()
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
    payload: ChatDropGamesConfigUpdateDto, service: Settings
):
    """更新聊天掉落与限时小游戏全量配置并即时刷新内存配置缓存。"""
    result = await service.update_chat_drop_games_config(payload)
    return to_response(result, key="chat_drop_games_config")


@router.get(
    "/system/riddles",
    dependencies=[Depends(validate_admin_access)],
    response_model=RiddleBankResponse,
)
async def get_riddle_bank_endpoint() -> RiddleBankResponse:
    """脑筋急转弯的题库设置，以及全部自带题。"""
    config = ConfigRepository.get_riddles_config()
    return RiddleBankResponse(
        use_builtin=config["riddle_use_builtin"],
        custom=config["riddle_custom"],
        disabled=config["riddle_disabled"].splitlines(),
        builtin=[RiddleDto(**riddle._asdict()) for riddle in list_builtin_riddles()],
    )


@router.post(
    "/system/riddles",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_riddle_bank_endpoint(payload: RiddleBankUpdateDto, service: Settings):
    """保存脑筋急转弯的题库设置。"""
    result = await service.update_riddle_bank(payload)
    return to_response(result, key="riddles")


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
async def update_ops_config_endpoint(payload: OpsConfigUpdateDto, service: Settings):
    """更新定时任务调度与运维策略配置"""
    result = await service.update_ops_config(payload)
    return to_response(result, key="ops_config")


@router.post(
    "/system/policy",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_policy_config_endpoint(
    payload: PolicyConfigUpdateDto, service: Settings
):
    """更新入群验证超时与账号/求片宽限期配置"""
    result = await service.update_policy_config(payload)
    return to_response(result, key="policy_config")


@router.post(
    "/system/group_filter",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_group_filter_config_endpoint(
    payload: GroupFilterConfigUpdateDto, service: Settings
):
    """更新主群的指令黑白名单与消息黑名单"""
    result = await service.update_group_filter_config(payload)
    return to_response(result, key="group_filter")


@router.post(
    "/system/usernames",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_username_config_endpoint(
    payload: UsernameConfigUpdateDto, service: Settings
):
    """更新不能用作媒体账号用户名的名称"""
    result = await service.update_username_config(payload)
    return to_response(result, key="usernames")


@router.post(
    "/system/join_welcome",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_join_welcome_config_endpoint(
    payload: JoinWelcomeConfigUpdateDto, service: Settings
):
    """更新新成员的欢迎消息与禁言时长"""
    result = await service.update_join_welcome_config(payload)
    return to_response(result, key="join_welcome")


@router.post(
    "/system/human_check",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_human_check_config_endpoint(
    payload: HumanCheckConfigUpdateDto, service: Settings
):
    """启用或停用真人验证"""
    result = await service.update_human_check_config(payload)
    return to_response(result, key="human_check")


@router.post(
    "/system/join_notice",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_join_notice_config_endpoint(
    payload: JoinNoticeConfigUpdateDto, service: Settings
):
    """更新新成员必须阅读的入群须知"""
    result = await service.update_join_notice_config(payload)
    return to_response(result, key="join_notice")


@router.post(
    "/system/subtitles",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_subtitle_config_endpoint(
    payload: SubtitleConfigUpdateDto, service: Settings
):
    """更新允许上传的字幕格式与每人每天的上限"""
    result = await service.update_subtitle_config(payload)
    return to_response(result, key="subtitles")


@router.post(
    "/system/giveaways",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_giveaway_config_endpoint(
    payload: GiveawayConfigDto, service: Settings
):
    """更新红包与抽奖的设置"""
    result = await service.update_giveaway_config(payload)
    return to_response(result, key="giveaways")


@router.post(
    "/system/blind_box",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_blind_box_config_endpoint(
    payload: BlindBoxConfigDto, service: Settings
):
    """更新盲盒的价格、次数与内容"""
    result = await service.update_blind_box_config(payload)
    return to_response(result, key="blind_box")


@router.get(
    "/system/blind_box/values",
    dependencies=[Depends(validate_admin_access)],
    response_model=BoxValuesDto,
)
async def get_blind_box_values_endpoint(
    request: Request, session: AsyncSession = Depends(get_db)
) -> BoxValuesDto:
    """查询各种奖品按积分兑换价格换算的价值"""
    return await BlindBoxService(request.app, session).get_values()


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
    payload: LeaderboardConfigUpdateDto, service: Settings
):
    """更新观看时长榜的发布时间"""
    result = await service.update_leaderboard_config(payload)
    return to_response(result, key="leaderboard_config")


@router.post(
    "/system/watch-time",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_watch_time_config_endpoint(
    payload: WatchTimeConfigUpdateDto, service: Settings
):
    """更新播放时长日上限、Emby 心跳间隔与断线宽限配置

    副作用：持久化配置并刷新缓存，同时热更新运行中 Emby 心跳任务触发周期。

    Args:
        payload: 播放时长策略配置更新载荷。

    Returns:
        包含成功状态、配置键 ``watch_time_config`` 与提示文案的字典。
    """
    result = await service.update_watch_time_config(payload)
    return to_response(result, key="watch_time_config")


@router.post(
    "/system/traffic",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_traffic_config_endpoint(
    payload: TrafficConfigUpdateDto, service: Settings
):
    """更新 Nginx 流量 UDP 监听地址、端口与内存聚合刷盘间隔配置

    副作用：保存配置后按新参数热重载或绑定 ``TrafficService`` UDP 监听套接字。

    Args:
        payload: 流量监听及流量包单价配置更新载荷。

    Returns:
        包含成功状态、配置键 ``traffic_config`` 与提示文案的字典。
    """
    result = await service.update_traffic_config(payload)
    return to_response(result, key="traffic_config")


@router.post(
    "/system/points",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_points_config_endpoint(
    payload: PointsConfigUpdateDto, service: Settings
):
    """更新积分、签到与定价规则配置"""
    result = await service.update_points_config(payload)
    return to_response(result, key="points_config")


@router.post(
    "/system/metadata",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_metadata_config_endpoint(
    payload: MetadataConfigUpdateDto, service: Settings
):
    """更新 TMDB/TVDB 元数据 API Key 并热重载客户端"""
    result = await service.update_metadata_config(payload)
    return to_response(result, key="metadata_config")


@router.post(
    "/system/llm",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def update_llm_config_endpoint(payload: LlmConfigUpdateDto, service: Settings):
    """更新 LLM 翻译配置并热重载全局 AI 客户端"""
    result = await service.update_llm_config(payload)
    return to_response(result, key="llm_config")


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
    await repo.save_group(schema.MKV, {"mkv_exclude_keywords": cleaned})
    return {
        "success": True,
        "key": "mkv_exclude_keywords",
        "db_key": schema.MKV["mkv_exclude_keywords"].key,
        "message": "MKV 排除关键词已保存",
    }


@router.post(
    "/system/{key}/toggle",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def toggle_system_setting_endpoint(
    request: Request,
    key: str,
    service: Settings,
):
    """切换系统配置"""
    db_key = _SWITCH_KEYS.get(key)
    if not db_key:
        raise HTTPException(status_code=400, detail=f"Invalid key: {key}")
    # 未检测到 mkvtoolnix 时禁止切换 MKV 自动处理开关
    if key == "enable_mkv_process" and not _is_mkvtoolnix_available(request.app):
        raise HTTPException(
            status_code=400,
            detail="未检测到 mkvtoolnix (mkvmerge)，无法操作 MKV 自动处理开关",
        )
    result = await service.toggle_system_setting(db_key)
    return to_response(
        result, key=key, db_key=db_key, new_state=ConfigRepository.is_on(db_key)
    )


@router.get(
    "/admins",
    dependencies=[Depends(validate_admin_access)],
    response_model=list[AdminDto],
)
async def get_admins(service: Settings):
    """获取管理员列表"""
    return await service.list_admins()


@router.post(
    "/admins/{user_id}/toggle",
    dependencies=[Depends(validate_admin_access)],
    response_model=ToggleResponse,
)
async def toggle_admin(user_id: int, service: Settings):
    """切换管理员状态"""
    result = await service.toggle_admin(user_id)
    return to_response(result)
