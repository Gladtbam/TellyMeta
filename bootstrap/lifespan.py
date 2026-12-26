import asyncio
import contextlib
from collections.abc import Awaitable
from contextlib import asynccontextmanager

import httpx2
from fastapi import FastAPI
from loguru import logger

import bot  # noqa: F401  # 登记全部 Telegram 事件处理器
import jobs  # noqa: F401  # 登记全部周期任务
from bootstrap.initialization import (
    check_mkvtoolnix,
    check_required_settings,
    check_sqlite_version,
    initialize_admin,
    protect_stored_secrets,
)
from core.app_context import set_current_app
from core.database import (
    DATABASE_URL,
    IS_SQLITE,
    async_engine,
    async_session,
)
from core.job_store import create_scheduler
from core.task_utils import cancel_background_tasks
from core.telegram_manager import TelethonClientWarper
from core.time_utils import apply_process_timezone
from jobs.account_lifecycle import recover_and_calibrate_account_lifecycles
from jobs.announcements import (
    recover_points_discount_announcement_and_schedules,
    recover_registration_announcements_and_schedules,
)
from jobs.games import recover_active_game_rounds
from jobs.registry import SCHEDULER_JOBS_REGISTRY
from jobs.watch_time import recover_active_emby_heartbeats
from repositories.config_repo import ConfigRepository
from repositories.server_repo import ServerRepository
from services.backup_service import check_copy_dir
from services.games.common import ChatDropState
from services.job_schedule import get_ops_schedule_overrides
from services.request_service import RequestService
from services.score_service import MessageTrackingState
from services.server_clients import (
    init_client_maps,
    register_server_client,
    release_all_server_clients,
)
from services.settings_service import SettingsServices
from services.traffic_service import sync_traffic_listener
from services.verification_audit import get_rejection_digest
from workers.mkv_worker import mkv_merge_task


def _init_app_state(app: FastAPI) -> None:
    """初始化运行期共享状态，并在 mkvtoolnix 可用时启动 MKV 清理协程。"""
    # 启动时检测 mkvtoolnix 可用性并记录状态，供管理面板开关控制使用
    app.state.mkvtoolnix_available = check_mkvtoolnix()
    check_copy_dir()
    app.state.task_queue = None
    app.state.mkv_worker = None
    if app.state.mkvtoolnix_available:
        app.state.task_queue = asyncio.Queue()
        app.state.mkv_worker = asyncio.create_task(
            mkv_merge_task(app.state.task_queue, app_state=app.state)
        )
    app.state.message_tracker = MessageTrackingState()
    app.state.chat_drop_state = ChatDropState()
    app.state.ai_client = None
    app.state.tmdb_client = None
    app.state.tvdb_client = None
    app.state.db_engine = async_engine
    init_client_maps(app)


async def _load_persisted_config(app: FastAPI) -> None:
    """加载管理员、配置缓存、AI/元数据客户端与全部已启用服务器的客户端。"""
    async with async_session() as session:
        app.state.admin_ids, app.state.creator_id = await initialize_admin(
            session, app.state.telethon_client
        )
        await ConfigRepository.load_all_to_cache(session)
        settings_service = SettingsServices(app, session)
        await settings_service.reload_ai_client()
        await settings_service.reload_metadata_clients()

        for server in await ServerRepository(session).get_all_enabled():
            logger.info("正在加载服务器：[{}] {}", server.server_type, server.name)
            try:
                await register_server_client(app, server)
            except (ValueError, httpx2.InvalidURL) as exc:
                logger.error("加载服务器 {} 失败，已跳过: {}", server.name, exc)


def _start_scheduler(app: FastAPI) -> None:
    """创建调度器、注册系统任务（应用运维面板的时间覆盖）并启动。"""
    scheduler = create_scheduler(DATABASE_URL)
    app.state.scheduler = scheduler

    overrides = get_ops_schedule_overrides()
    for job in SCHEDULER_JOBS_REGISTRY:
        job_id = job.kwargs.get("id")
        if job_id and job_id in overrides:
            trigger, trigger_args = overrides[job_id]
            merged_kwargs = {
                k: v
                for k, v in job.kwargs.items()
                if k not in ("day", "hour", "minute", "hours", "minutes")
            }
            merged_kwargs.update(trigger_args)
            try:
                scheduler.add_job(job.func, trigger, **merged_kwargs)
                continue
            except (ValueError, TypeError, OverflowError) as exc:
                logger.error("定时任务 {} 的时间设置无效，改用默认值: {}", job_id, exc)
        scheduler.add_job(job.func, job.trigger, **job.kwargs)
    scheduler.start()


async def _release_interrupted_requests(app: FastAPI) -> None:
    """退回上次进程退出时仍在审批途中的求片积分；失败只记录日志，不阻断启动。"""
    try:
        async with async_session() as session:
            released = await RequestService(app, session).release_interrupted_requests()
        if released:
            logger.warning("已关闭 {} 条因重启中断的求片审批并退回积分", released)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.exception("清理中断的求片审批失败: {}", exc)


async def _recover_runtime_state(app: FastAPI) -> None:
    """恢复停机期间中断的心跳、账号生命周期、公告、小游戏与流量监听。"""
    # 若重启前存在未收尾的 Emby 活跃播放会话，恢复其内存心跳并由对账逻辑兜底结算
    await recover_active_emby_heartbeats(app)
    # 启动恢复校准全部媒体账号的生命周期单次调度节点与停机遗漏状态
    await recover_and_calibrate_account_lifecycles(app)
    # 启动恢复 Emby/Jellyfin 限时开放注册自动关闭调度与主群置顶公告状态
    await recover_registration_announcements_and_schedules(app)
    # 启动恢复积分限时折扣定时启停调度与主群置顶公告状态
    await recover_points_discount_announcement_and_schedules(app)
    await _release_interrupted_requests(app)
    # 启动安全收口重启前遗留进行中的限时小游戏局
    await recover_active_game_rounds(app, session_factory=async_session)

    # 根据全局流量总开关按需绑定 Nginx UDP 日志监听并启动周期刷盘协程
    try:
        await sync_traffic_listener(app)
    except (OSError, ValueError) as exc:
        logger.error("启动 Nginx 流量 UDP 监听失败（已降级跳过）: {}", exc)


async def _cancel_task(task: asyncio.Task | None) -> None:
    """取消后台任务并等待其退出。"""
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


async def _shutdown_step(name: str, step: Awaitable[object]) -> None:
    """执行单个收尾步骤；失败只记录日志，保证后续资源仍被释放。"""
    try:
        await step
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.error("关闭 {} 时出错: {}", name, exc)


async def _shutdown(app: FastAPI) -> None:
    """按依赖顺序释放运行期资源。"""
    state = app.state
    if (traffic_service := getattr(state, "traffic_service", None)) is not None:
        await _shutdown_step("流量监听", traffic_service.stop_listener())
    await _shutdown_step("MKV 工作协程", _cancel_task(state.mkv_worker))
    await _shutdown_step("后台任务", cancel_background_tasks())

    if state.scheduler.running:
        state.scheduler.shutdown(wait=True)
        logger.info("任务计划程序已关闭")

    for attr in ("ai_client", "tmdb_client", "tvdb_client"):
        if (client := getattr(state, attr, None)) is not None:
            await _shutdown_step(attr, client.close())
    await _shutdown_step("服务器客户端", release_all_server_clients(app))

    await _shutdown_step("入群拒审通知", get_rejection_digest(app).flush())
    # 先排空并停止异步通知队列，再断开 Telethon 与释放数据库引擎
    # Docker 默认 10 秒后强制终止，须留出时间让未送达的通知转存到站内收件箱
    runtime = getattr(state, "notification_runtime", None)
    if runtime is not None:
        await _shutdown_step("通知队列", runtime.stop(drain_timeout=5.0))

    # 先停止自动重连，否则断开后会被重新连接
    await _shutdown_step("Telethon 工作协程", _cancel_task(state.telethon_worker))
    await _shutdown_step("Telethon 连接", state.telethon_client.disconnect())

    if state.db_engine:
        await _shutdown_step("数据库引擎", state.db_engine.dispose())


@asynccontextmanager
async def lifespan(app: FastAPI):
    # 尽早应用进程级时区设置（兼容无 tzset 平台）
    applied_tz = apply_process_timezone()
    logger.info("时区已设置为 {}", applied_tz)

    check_required_settings()
    if IS_SQLITE:
        check_sqlite_version()
    await protect_stored_secrets()

    logger.info("启动应用程序生命周期上下文")
    set_current_app(app)
    _init_app_state(app)

    app.state.telethon_client = TelethonClientWarper(app)
    await app.state.telethon_client.connect()
    app.state.telethon_worker = asyncio.create_task(
        app.state.telethon_client.keep_connected()
    )

    await _load_persisted_config(app)
    _start_scheduler(app)
    await _recover_runtime_state(app)

    yield

    logger.info("关闭应用程序生命周期上下文")
    await _shutdown(app)
    logger.info("应用程序生命周期上下文已关闭")
