"""统一通知服务：强类型事件的路由解析、偏好过滤、同源冷却与投递入口。"""

from __future__ import annotations

import asyncio
import contextlib
import sys
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from fastapi import FastAPI
from loguru import logger
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from telethon.errors import MessageNotModifiedError, RPCError

from clients.base_client import BaseClient
from core.config import get_settings
from core.time_utils import to_utc, utc_now
from models.events import (
    DEFAULT_GLOBAL_ROUTE_TARGETS,
    SERVER_OWNED_ROUTE_CATEGORIES,
    NotificationAudience,
    NotificationEvent,
    NotificationEventSpec,
    NotificationRouteCategory,
    NotificationRouteScope,
    NotificationTargetType,
    get_event_spec,
)
from repositories.notification_repo import (
    NotificationInboxRepository,
    NotificationRouteRepository,
    OpsAlertRepository,
    UserNotificationPreferenceRepository,
)
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from services.notification_renderer import (
    ExternalServerErrorPayload,
    ExternalServerRecoveredPayload,
    NotificationPayload,
    NotificationRenderer,
    RenderedNotification,
    SystemTestPayload,
    TelegramDeliveryDegradedPayload,
)
from services.notification_runtime import (
    DeliveryJob,
    DeliveryTarget,
    NotificationRuntime,
    OpsAlertBatch,
    normalize_source_key,
)

settings = get_settings()

# 恢复事件到其对应故障事件的映射：恢复时清除故障的冷却窗口
_RECOVERY_CLEAR_MAP: dict[NotificationEvent, NotificationEvent] = {
    NotificationEvent.EXTERNAL_SERVER_RECOVERED: NotificationEvent.EXTERNAL_SERVER_ERROR,
    NotificationEvent.ARR_HEALTH_RESTORED: NotificationEvent.ARR_HEALTH_ISSUE,
}
_ERROR_TO_RECOVERY_MAP: dict[NotificationEvent, NotificationEvent] = {
    err_event: rec_event for rec_event, err_event in _RECOVERY_CLEAR_MAP.items()
}


_DISPLAY_NAME_CACHE_SECONDS = 3600.0
_NAME_LOOKUP_SECONDS = 5.0


def resolve_active_app() -> Any | None:
    """安全读取已加载的全局 FastAPI 应用实例，未初始化或隔离测试时返回 None。"""
    main_mod = sys.modules.get("main")
    if main_mod is None:
        return None
    app = getattr(main_mod, "app", None)
    if app is None or getattr(app, "state", None) is None:
        return None
    return app


async def resolve_tg_display_name(app: Any, user_id: int | None) -> str:
    """解析 Telegram 用户昵称；客户端不可用或查询失败时返回空字符串。"""
    return await _query_tg_name(app, user_id, need_username=False)


async def resolve_tg_display_names(app: Any, user_ids: Sequence[int]) -> list[str]:
    """批量解析 Telegram 昵称；无法及时查到时以 ID 代替。

    查到的昵称缓存一小时，避免频繁打开榜单等页面时触发 Telegram 限流。
    """
    cache: dict[int, tuple[str, float]] | None = getattr(
        app.state, "_tg_display_names", None
    )
    if cache is None:
        cache = app.state._tg_display_names = {}
    now = time.monotonic()

    async def refresh(user_id: int) -> None:
        if name := await resolve_tg_display_name(app, user_id):
            cache[user_id] = (name, now + _DISPLAY_NAME_CACHE_SECONDS)

    expired = [uid for uid in user_ids if cache.get(uid, ("", 0.0))[1] <= now]
    with contextlib.suppress(TimeoutError):
        async with asyncio.timeout(_NAME_LOOKUP_SECONDS):
            await asyncio.gather(*map(refresh, expired))
    return [cache.get(uid, (f"ID {uid}", 0.0))[0] for uid in user_ids]


async def resolve_tg_username(app: Any, user_id: int | None) -> str:
    """解析 Telegram 用户名；未设置用户名或查询失败时返回空字符串。"""
    return await _query_tg_name(app, user_id, need_username=True)


async def _query_tg_name(app: Any, user_id: int | None, *, need_username: bool) -> str:
    client = getattr(getattr(app, "state", None), "telethon_client", None)
    if client is None or user_id is None:
        return ""
    try:
        name = await client.get_user_name(user_id, need_username=need_username)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.debug("查询 Telegram 用户 {} 名称失败: {}", user_id, exc)
        return ""
    return name.strip() if isinstance(name, str) else ""


def resolve_server_route_precedence(
    *,
    server_override: Any | None,
    global_route: Any | None,
    legacy_topic_id: int | None,
    category: NotificationRouteCategory,
) -> tuple[str, Any | None]:
    """按单服独立归属或可继承全局策略解析单台服务器的通知路由生效来源。

    规则：
        - ``media_library``、``media_request`` 与单服 ``ops_alert`` 不设全局总开关：
          仅按「单服显式配置 -> 遗留话题（仅入库/求片）-> 默认关闭 (default_disabled)」解析，绝不回退全局路由；
        - ``account_lifecycle`` 支持单服覆盖，未配置单服覆盖时继承全局默认路由。

    Args:
        server_override: 单服通知路由对象或 DTO。
        global_route: 全局默认路由对象或 DTO。
        legacy_topic_id: ``ServerInstance`` 上的遗留话题 ID。
        category: 当前通知路由类别。

    Returns:
        ``(source, chosen_route)``，其中 ``source`` 为 ``server_override``、``legacy_topic``、
        ``default_disabled`` 或 ``global``。
    """
    if server_override is not None:
        return "server_override", server_override
    if category in SERVER_OWNED_ROUTE_CATEGORIES:
        if (
            category
            in (
                NotificationRouteCategory.MEDIA_LIBRARY,
                NotificationRouteCategory.MEDIA_REQUEST,
            )
            and legacy_topic_id
        ):
            return "legacy_topic", None
        return "default_disabled", None
    return "global", global_route


def _safe_int_ids(raw: Any) -> list[int]:
    """安全提取有效的正整数 Telegram 用户 ID 列表，兼容缺失或 Mock 对象。"""
    if raw is None or isinstance(raw, (str, bytes, int, bool)):
        return []
    if not isinstance(raw, Iterable):
        return []
    result: list[int] = []
    for item in raw:
        if isinstance(item, int) and not isinstance(item, bool) and item > 0:
            result.append(item)
    return result


@dataclass(frozen=True, slots=True)
class _ResolvedRouteConfig:
    """归一化后的生效通知路由规则快照。"""

    target_type: NotificationTargetType
    target_chat_id: int | None
    target_topic_id: int | None
    escalate_admin_dm: bool
    enabled_events: frozenset[str]
    admin_ids: frozenset[int] = frozenset()  # 为空表示全部管理员


_DISABLED_ROUTE = _ResolvedRouteConfig(
    target_type=NotificationTargetType.DISABLED,
    target_chat_id=None,
    target_topic_id=None,
    escalate_admin_dm=False,
    enabled_events=frozenset(),
)


def get_or_create_notification_runtime(app: FastAPI | Any) -> NotificationRuntime:
    """获取或初始化挂载在 ``app.state.notification_runtime`` 上的共享通知运行时。"""
    runtime: NotificationRuntime | None = getattr(
        app.state, "notification_runtime", None
    )
    if runtime is None:
        runtime = NotificationRuntime(app)
        app.state.notification_runtime = runtime
    if runtime.on_channel_failure is None:
        runtime.on_channel_failure = NotificationService(app).report_channel_failure
    return runtime


async def emit_notification_safely(
    app: Any | None,
    payload: NotificationPayload,
    *,
    user_id: int | None = None,
    server_id: int | None = None,
    source_key: str | None = None,
    skip_inbox_fallback: bool = False,
    session: AsyncSession | None = None,
) -> bool:
    """发射通知，应用未就绪或发射失败时仅记录日志，供不应因通知失败而中断的流程使用。

    ``app`` 为 ``None`` 时使用已加载的主应用实例。
    """
    target_app = app if app is not None else resolve_active_app()
    if getattr(target_app, "state", None) is None:
        return False
    try:
        return await NotificationService(target_app).emit(
            payload,
            user_id=user_id,
            server_id=server_id,
            source_key=source_key,
            skip_inbox_fallback=skip_inbox_fallback,
            session=session,
        )
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("发射通知失败: event={}", payload.event.value)
        return False


class SentMessage(NamedTuple):
    """已送达的通知消息位置。"""

    chat_id: int
    message_id: int


@dataclass(slots=True)
class NotificationTestReport:
    """单次 ``SYSTEM_TEST`` 通路实测结果详情。"""

    delivered_targets: list[str]
    errors: list[str]
    disabled: bool = False


class NotificationService:
    """统一强类型通知入口服务（整合分层路由、偏好过滤、冷却与异步投递）。"""

    def __init__(self, app: FastAPI | Any) -> None:
        self.app = app
        self.last_test_report: NotificationTestReport | None = None

    @property
    def runtime(self) -> NotificationRuntime:
        """应用共享的通知投递运行时。"""
        return get_or_create_notification_runtime(self.app)

    @staticmethod
    def _route_to_resolved_config(route: Any) -> _ResolvedRouteConfig:
        """将 ORM 通知路由对象转换为归一化生效路由快照。"""
        return _ResolvedRouteConfig(
            target_type=NotificationTargetType(route.target_type),
            target_chat_id=route.target_chat_id,
            target_topic_id=route.target_topic_id,
            escalate_admin_dm=bool(route.escalate_admin_dm),
            enabled_events=frozenset(
                NotificationRouteRepository.parse_enabled_events(
                    route.enabled_events_json
                )
            ),
            admin_ids=frozenset(
                NotificationRouteRepository.parse_admin_ids(route.admin_ids_json)
            ),
        )

    @staticmethod
    def _synthesize_legacy_topic_route(topic_id: int) -> _ResolvedRouteConfig:
        """将存量 ServerInstance 的正/负话题字段合成为等效通知路由配置。"""
        if topic_id > 0:
            return _ResolvedRouteConfig(
                target_type=NotificationTargetType.FORUM_TOPIC,
                target_chat_id=None,
                target_topic_id=int(topic_id),
                escalate_admin_dm=False,
                enabled_events=frozenset(),
            )
        return _ResolvedRouteConfig(
            target_type=NotificationTargetType.CHAT_OR_CHANNEL,
            target_chat_id=int(topic_id),
            target_topic_id=None,
            escalate_admin_dm=False,
            enabled_events=frozenset(),
        )

    async def _query_route_config(
        self,
        db: AsyncSession,
        *,
        category: NotificationRouteCategory,
        server_id: int | None,
    ) -> _ResolvedRouteConfig | None:
        """按作用域解析通知路由配置：单服独立类别不回退全局，未配置时默认关闭。"""
        route_repo = NotificationRouteRepository(db)

        if server_id is None:
            # 媒体入库与求片审核不设全局总开关，无 server_id 时默认关闭
            if (
                category in SERVER_OWNED_ROUTE_CATEGORIES
                and category != NotificationRouteCategory.OPS_ALERT
            ):
                return _DISABLED_ROUTE
            global_route = await route_repo.get_route(
                scope_type=NotificationRouteScope.GLOBAL,
                category=category,
                server_id=None,
                fresh=True,
            )
            if global_route is not None:
                return self._route_to_resolved_config(global_route)
            return None

        server_route = await route_repo.get_route(
            scope_type=NotificationRouteScope.SERVER,
            category=category,
            server_id=server_id,
            fresh=True,
        )

        # 单服独立类别（入库、求片、服务器运维告警）严禁回退全局路由
        global_route = None
        if category not in SERVER_OWNED_ROUTE_CATEGORIES:
            global_route = await route_repo.get_route(
                scope_type=NotificationRouteScope.GLOBAL,
                category=category,
                server_id=None,
                fresh=True,
            )

        legacy_topic: int | None = None
        if server_route is None and category in (
            NotificationRouteCategory.MEDIA_LIBRARY,
            NotificationRouteCategory.MEDIA_REQUEST,
        ):
            server = await ServerRepository(db).get_by_id(server_id)
            if server is not None:
                legacy_topic = (
                    server.notify_topic_id
                    if category == NotificationRouteCategory.MEDIA_LIBRARY
                    else server.request_notify_topic_id
                )

        source, chosen = resolve_server_route_precedence(
            server_override=server_route,
            global_route=global_route,
            legacy_topic_id=legacy_topic,
            category=category,
        )
        if source == "default_disabled":
            return _DISABLED_ROUTE
        if source == "legacy_topic" and legacy_topic:
            return self._synthesize_legacy_topic_route(int(legacy_topic))
        if chosen is not None:
            return self._route_to_resolved_config(chosen)
        return None

    async def _resolve_route_config(
        self,
        *,
        category: NotificationRouteCategory,
        server_id: int | None,
        session: AsyncSession | None,
    ) -> _ResolvedRouteConfig:
        """解析生效通知路由规则；单服独立类别缺省为禁用，其余全局类别回退内置默认值。"""
        try:
            async with self.runtime.db_session(session) as db:
                resolved = await self._query_route_config(
                    db, category=category, server_id=server_id
                )
            if resolved is not None:
                return resolved
        except (SQLAlchemyError, OSError) as exc:
            logger.warning("查询通知路由失败，回退默认策略: {}", exc)

        if server_id is not None and category in SERVER_OWNED_ROUTE_CATEGORIES:
            return _DISABLED_ROUTE
        return replace(
            _DISABLED_ROUTE,
            target_type=DEFAULT_GLOBAL_ROUTE_TARGETS.get(
                category, NotificationTargetType.DISABLED
            ),
        )

    async def get_admin_ids(self, session: AsyncSession | None = None) -> set[int]:
        """汇总数据库管理员与内存 ``app.state.admin_ids``，返回当前全部管理员 ID。"""
        admin_ids = set(_safe_int_ids(getattr(self.app.state, "admin_ids", None)))
        try:
            async with self.runtime.db_session(session) as db:
                admin_ids.update(
                    _safe_int_ids(await TelegramRepository(db).get_admins())
                )
        except (SQLAlchemyError, OSError) as exc:
            logger.warning("查询管理员 ID 失败: {}", exc)
        return admin_ids

    async def _resolve_admin_targets(
        self, selected: frozenset[int], session: AsyncSession | None
    ) -> list[DeliveryTarget]:
        """返回管理员私聊目标；``selected`` 为空时包含全部管理员。

        已失去管理员权限的指定接收人不再投递；若指定的人均已失去权限，
        则改发全部管理员，避免告警无人接收。
        """
        admin_ids = await self.get_admin_ids(session)
        if selected:
            if active := admin_ids & selected:
                admin_ids = active
            else:
                logger.warning(
                    "通知指定的管理员均已失去权限，改发全部管理员: {}", sorted(selected)
                )
        return [
            DeliveryTarget(
                chat_id=admin_id, reply_to=None, label=f"admin_dm:{admin_id}"
            )
            for admin_id in sorted(admin_ids)
        ]

    async def _resolve_route_targets(
        self,
        *,
        route_cfg: _ResolvedRouteConfig,
        category: NotificationRouteCategory,
        is_critical: bool,
        session: AsyncSession | None,
    ) -> list[DeliveryTarget]:
        """将抽象路由目标规则解析为去重后的具体 Telegram 发送目标列表。"""
        targets: list[DeliveryTarget] = []
        match route_cfg.target_type:
            case NotificationTargetType.DISABLED:
                return []
            case NotificationTargetType.MAIN_CHAT:
                if chat_id := settings.telegram_chat_id:
                    targets.append(
                        DeliveryTarget(chat_id, None, f"main_chat:{chat_id}")
                    )
            case NotificationTargetType.FORUM_TOPIC:
                chat_id = route_cfg.target_chat_id or settings.telegram_chat_id
                topic_id = route_cfg.target_topic_id
                if chat_id and topic_id:
                    targets.append(
                        DeliveryTarget(
                            chat_id, topic_id, f"forum_topic:{chat_id}:{topic_id}"
                        )
                    )
            case NotificationTargetType.CHAT_OR_CHANNEL:
                if chat_id := route_cfg.target_chat_id:
                    targets.append(DeliveryTarget(chat_id, None, f"chat:{chat_id}"))
            case NotificationTargetType.ADMIN_DM_GROUP:
                targets.extend(
                    await self._resolve_admin_targets(route_cfg.admin_ids, session)
                )

        if (
            category == NotificationRouteCategory.OPS_ALERT
            and is_critical
            and route_cfg.escalate_admin_dm
            and route_cfg.target_type != NotificationTargetType.ADMIN_DM_GROUP
        ):
            targets.extend(
                await self._resolve_admin_targets(route_cfg.admin_ids, session)
            )

        # 按 (chat_id, reply_to) 去重，防止管理员私聊与主目标重复发送
        unique: dict[tuple[int | str, int | None], DeliveryTarget] = {}
        for target in targets:
            unique.setdefault((target.chat_id, target.reply_to), target)
        return list(unique.values())

    async def _resolve_event_targets(
        self,
        spec: NotificationEventSpec,
        category: NotificationRouteCategory,
        *,
        server_id: int | None,
        session: AsyncSession | None,
    ) -> tuple[_ResolvedRouteConfig, list[DeliveryTarget] | None]:
        """解析事件的生效路由与目标；事件在该路由下未启用时目标为 ``None``。"""
        route_cfg = await self._resolve_route_config(
            category=category, server_id=server_id, session=session
        )
        if (
            not spec.default_enabled
            and spec.event.value not in route_cfg.enabled_events
        ):
            return route_cfg, None
        targets = await self._resolve_route_targets(
            route_cfg=route_cfg,
            category=category,
            is_critical=spec.severity.value == "critical",
            session=session,
        )
        return route_cfg, targets

    async def emit(
        self,
        payload: NotificationPayload,
        *,
        user_id: int | None = None,
        server_id: int | None = None,
        source_key: str | None = None,
        skip_inbox_fallback: bool = False,
        route_category_override: NotificationRouteCategory | None = None,
        session: AsyncSession | None = None,
    ) -> bool:
        """统一异步非阻塞发射强类型通知事件。

        Args:
            payload: 强类型通知载荷对象。
            user_id: 目标 Telegram 用户 ID（私聊与双发事件使用）。
            server_id: 关联媒体/Arr 服务器实例 ID，用于解析单服覆盖路由。
            source_key: 可选同源冷却去重键。
            skip_inbox_fallback: 为 ``True`` 时私聊失败后不写入站内兜底收件箱。
            route_category_override: 可选路由类别覆盖（如 ``SYSTEM_TEST`` 定向实测）。
            session: 可选异步数据库只读会话（仅在入队前同步检查阶段读取，不跨协程复用）。

        Returns:
            成功接收入队至少一个投递任务返回 ``True``；被偏好/路由/冷却抑制或无目标返回 ``False``。
        """
        spec = get_event_spec(payload.event)
        category = route_category_override or spec.category
        effective_source = normalize_source_key(
            (source_key or "").strip()
            or (str(server_id) if server_id is not None else "global")
        )
        if (error_event := _RECOVERY_CLEAR_MAP.get(spec.event)) is not None:
            self.runtime.clear_cooldown((error_event.value, effective_source))

        rendered = NotificationRenderer.render(payload)
        target_user_id = (
            user_id if user_id is not None else getattr(payload, "target_user_id", None)
        )
        enqueued = False
        if spec.audience != NotificationAudience.USER_DM:
            enqueued = await self._emit_to_route(
                spec,
                category,
                payload,
                rendered,
                user_id=target_user_id,
                source_key=effective_source,
                server_id=server_id,
                session=session,
            )

        if (
            spec.audience in (NotificationAudience.USER_DM, NotificationAudience.BOTH)
            and isinstance(target_user_id, int)
            and target_user_id > 0
            and await self._is_user_dm_allowed(target_user_id, spec, session)
        ):
            self.runtime.enqueue(
                self._build_dm_job(
                    spec,
                    rendered,
                    category=category,
                    user_id=target_user_id,
                    server_id=server_id,
                    skip_inbox_fallback=skip_inbox_fallback,
                )
            )
            enqueued = True
        return enqueued

    async def _emit_to_route(
        self,
        spec: NotificationEventSpec,
        category: NotificationRouteCategory,
        payload: NotificationPayload,
        rendered: RenderedNotification,
        *,
        user_id: int | None,
        source_key: str,
        server_id: int | None,
        session: AsyncSession | None,
    ) -> bool:
        """将事件投递到其路由目标；运维告警按来源冷却去重并记录审计日志。"""
        runtime = self.runtime
        cooldown_key = (spec.event.value, source_key)
        previous = cooldown = None
        if spec.supports_cooldown:
            previous = runtime.get_cooldown(cooldown_key)
            if previous is not None and previous.has_targets:
                return False
            # 须在首次 await 之前登记，避免并发的同源告警重复发出
            cooldown = runtime.begin_cooldown(cooldown_key)

        try:
            if cooldown is not None and previous is None:
                last_alert_at = await self._get_persisted_alert_time(
                    spec.event, source_key, session
                )
                if last_alert_at is not None:
                    cooldown.expires_at = last_alert_at + runtime.cooldown_window
                    return False
            route_cfg, targets = await self._resolve_event_targets(
                spec, category, server_id=server_id, session=session
            )
        except BaseException:
            runtime.discard_cooldown(cooldown_key)
            raise

        if cooldown is not None and not targets:
            # 未发出的告警不占用冷却：启用路由后可立即触达，仅避免重复写入审计日志
            cooldown.has_targets = False
            if previous is not None:
                cooldown.expires_at = previous.expires_at
        if targets is None:
            return False
        if (
            targets
            and user_id is not None
            and NotificationRenderer.has_admin_version(spec.event)
        ):
            [user_name] = await resolve_tg_display_names(self.app, [user_id])
            rendered = NotificationRenderer.render_for_admin(
                payload, user_id=user_id, user_name=user_name
            )

        batch = None
        if category == NotificationRouteCategory.OPS_ALERT:
            batch = OpsAlertBatch(
                source_key=source_key,
                server_id=server_id,
                spec=spec,
                rendered=rendered,
                remaining=len(targets),
            )
            if not targets and previous is None:
                is_disabled = route_cfg.target_type == NotificationTargetType.DISABLED
                runtime.log_undelivered_alert(
                    batch, "suppressed_disabled" if is_disabled else "no_targets"
                )
        for target in targets:
            runtime.enqueue(
                DeliveryJob(
                    spec=spec,
                    category=category,
                    rendered=rendered,
                    target=target,
                    server_id=server_id,
                    ops_batch=batch,
                )
            )
        return bool(targets)

    @staticmethod
    def _build_dm_job(
        spec: NotificationEventSpec,
        rendered: RenderedNotification,
        *,
        user_id: int,
        server_id: int | None,
        category: NotificationRouteCategory | None = None,
        skip_inbox_fallback: bool = False,
    ) -> DeliveryJob:
        """构造用户私聊投递任务。"""
        return DeliveryJob(
            spec=spec,
            category=category or spec.category,
            rendered=rendered,
            target=DeliveryTarget(
                chat_id=user_id,
                reply_to=None,
                label=f"user_dm:{user_id}",
                is_user_dm=True,
            ),
            server_id=server_id,
            user_id=user_id,
            skip_inbox_fallback=skip_inbox_fallback,
        )

    async def _is_user_dm_allowed(
        self,
        user_id: int,
        spec: NotificationEventSpec,
        session: AsyncSession | None,
    ) -> bool:
        """校验非必达私聊事件在目标用户的通知偏好中是否开启；必达事件始终放行。"""
        if spec.is_mandatory or spec.preference_key is None:
            return True
        try:
            async with self.runtime.db_session(session) as db:
                return await UserNotificationPreferenceRepository(db).is_event_enabled(
                    user_id, spec.preference_key, default_enabled=spec.default_enabled
                )
        except (SQLAlchemyError, OSError, ValueError) as exc:
            logger.warning("查询用户通知偏好失败，回退默认开关: {}", exc)
            return spec.default_enabled

    async def _get_persisted_alert_time(
        self,
        event: NotificationEvent,
        source_key: str,
        session: AsyncSession | None,
    ) -> datetime | None:
        """查询冷却窗口内已送达且尚未恢复的同源告警时间（用于进程重启后延续冷却）。"""
        try:
            async with self.runtime.db_session(session) as db:
                repo = OpsAlertRepository(db)
                latest = await repo.get_latest_by_source(
                    event.value, source_key, delivered_only=True
                )
                if (
                    latest is None
                    or latest.created_at < utc_now() - self.runtime.cooldown_window
                ):
                    return None
                cleared_at = self.runtime.cooldown_cleared_at((event.value, source_key))
                recovery_event = _ERROR_TO_RECOVERY_MAP.get(event)
                if recovery_event is not None:
                    recovery = await repo.get_latest_by_source(
                        recovery_event.value, source_key
                    )
                    if recovery is not None:
                        cleared_at = max(
                            cleared_at or recovery.created_at, recovery.created_at
                        )
        except (SQLAlchemyError, OSError) as exc:
            logger.warning("校验运维告警冷却窗口失败: {}", exc)
            return None
        if cleared_at is not None and cleared_at >= latest.created_at:
            return None
        return latest.created_at

    async def report_channel_failure(
        self, job: DeliveryJob, error_message: str
    ) -> None:
        """非个人私聊通道最终投递失败时，向全局 ``ops_alert`` 发射带冷却的投递降级告警。

        用户私聊失败由站内收件箱承接；运维告警自身的失败已记录在审计日志，不再触发二次告警。
        """
        if (
            job.target.is_user_dm
            or job.category == NotificationRouteCategory.OPS_ALERT
            or job.spec.event == NotificationEvent.TELEGRAM_DELIVERY_DEGRADED
        ):
            return
        await emit_notification_safely(
            self.app,
            TelegramDeliveryDegradedPayload(
                target_label=job.target.label,
                event_type=job.spec.event.value,
                failure_count=job.attempts,
                error_message=error_message,
            ),
            source_key=f"tg_degraded:{job.target.label}",
        )

    async def _send_targets_sync(
        self,
        *,
        rendered: RenderedNotification,
        targets: Sequence[DeliveryTarget],
    ) -> tuple[list[SentMessage], NotificationTestReport]:
        """同时向全部目标投递消息，返回已送达的消息与投递报告（均按目标顺序）。"""
        report = NotificationTestReport(delivered_targets=[], errors=[])
        client = self.runtime.get_telethon_client()
        if client is None:
            report.errors.append("Telethon 客户端不可用")
            return [], report

        async def send(target: DeliveryTarget) -> SentMessage | str:
            """返回已送达的消息；失败时返回错误说明。"""
            try:
                message = await self.runtime.send_with_chat_pacing(
                    client,
                    chat_id=target.chat_id,
                    message=rendered.telegram_html,
                    file=rendered.image,
                    buttons=rendered.buttons,
                    reply_to=target.reply_to,
                )
            except (RPCError, ValueError, TypeError, OSError) as exc:
                logger.error(
                    "同步通知投递失败: event={}, target={}, err={}",
                    rendered.event.value,
                    target.label,
                    exc,
                )
                return f"{target.label}: {exc}"
            return SentMessage(int(target.chat_id), message.id)

        sent: list[SentMessage] = []
        results = await asyncio.gather(*map(send, targets))
        for target, result in zip(targets, results, strict=True):
            if isinstance(result, str):
                report.errors.append(result)
            else:
                report.delivered_targets.append(target.label)
                sent.append(result)
        return sent, report

    async def emit_sync(
        self,
        payload: NotificationPayload,
        *,
        server_id: int | None = None,
        session: AsyncSession | None = None,
    ) -> list[SentMessage]:
        """同步投递通知并返回已送达的全部消息，供之后更新这些消息；均未送达时返回空列表。"""
        spec = get_event_spec(payload.event)
        _, targets = await self._resolve_event_targets(
            spec, spec.category, server_id=server_id, session=session
        )
        if not targets:
            return []
        sent, _ = await self._send_targets_sync(
            rendered=NotificationRenderer.render(payload), targets=targets
        )
        return sent

    async def has_route_targets(
        self,
        event: NotificationEvent,
        *,
        server_id: int | None = None,
        session: AsyncSession | None = None,
    ) -> bool:
        """判断指定事件与服务器在当前路由策略下是否存在至少一个有效出站目标。"""
        spec = get_event_spec(event)
        _, targets = await self._resolve_event_targets(
            spec, spec.category, server_id=server_id, session=session
        )
        return bool(targets)

    async def edit_messages(
        self,
        messages: Iterable[tuple[int, int]],
        new_content: str,
        *,
        buttons: list[Any] | None = None,
    ) -> None:
        """将已发出的 ``(会话 ID, 消息 ID)`` 全部更新为指定 HTML。

        未传入 ``buttons`` 时移除原有按钮。单条失败只记录日志，不影响其余消息与调用方事务。
        """
        client = self.runtime.get_telethon_client()
        if client is None:
            return

        async def edit(chat_id: int, message_id: int) -> None:
            try:
                await client.edit_message(
                    chat_id,
                    message_id,
                    new_content,
                    buttons=buttons,
                    clear_buttons=buttons is None,
                    parse_mode="html",
                )
            except MessageNotModifiedError:
                pass
            except (RPCError, ValueError, TypeError, OSError) as exc:
                logger.warning(
                    "更新通知消息失败: chat={}, msg_id={}, err={}",
                    chat_id,
                    message_id,
                    exc,
                )

        await asyncio.gather(*(edit(*message) for message in messages))

    async def get_route_chat_id(
        self,
        *,
        category: NotificationRouteCategory,
        server_id: int | None = None,
        session: AsyncSession | None = None,
    ) -> int | None:
        """返回路由当前的首个投递会话；路由已关闭时返回 ``None``。"""
        targets = await self._resolve_route_targets(
            route_cfg=await self._resolve_route_config(
                category=category, server_id=server_id, session=session
            ),
            category=category,
            is_critical=False,
            session=session,
        )
        return int(targets[0].chat_id) if targets else None

    async def send_test_to_route(
        self,
        *,
        category: NotificationRouteCategory | str,
        server_id: int | None = None,
        server_name: str = "系统全局",
        target_type: NotificationTargetType | str | None = None,
        target_chat_id: int | None = None,
        target_topic_id: int | None = None,
        escalate_admin_dm: bool = False,
        admin_ids: Iterable[int] = (),
        operator_name: str = "",
        target_description: str = "",
        message: str = "这是一条系统通知通路测试消息。",
        session: AsyncSession | None = None,
    ) -> bool:
        """同步发送 ``SYSTEM_TEST`` 通路测试消息到持久化路由或指定候选目标配置，并记录投递报告。

        Returns:
            至少送达一个目标时返回 ``True``。
        """
        normalized_cat = NotificationRouteCategory(category)
        if target_type is None:
            route_cfg = await self._resolve_route_config(
                category=normalized_cat,
                server_id=server_id,
                session=session,
            )
        else:
            route_cfg = _ResolvedRouteConfig(
                target_type=NotificationTargetType(target_type),
                target_chat_id=target_chat_id,
                target_topic_id=target_topic_id,
                escalate_admin_dm=bool(escalate_admin_dm),
                enabled_events=frozenset(),
                admin_ids=frozenset(admin_ids),
            )

        effective_desc = target_description or route_cfg.target_type.value
        payload = SystemTestPayload(
            server_name=server_name,
            category=normalized_cat.value,
            target_description=effective_desc,
            operator_name=operator_name,
            triggered_at=utc_now(),
            message=message,
        )
        if route_cfg.target_type == NotificationTargetType.DISABLED:
            self.last_test_report = NotificationTestReport(
                delivered_targets=[],
                errors=["当前路由目标处于禁用状态 (disabled)"],
                disabled=True,
            )
            return False

        targets = await self._resolve_route_targets(
            route_cfg=route_cfg,
            category=normalized_cat,
            is_critical=bool(route_cfg.escalate_admin_dm),
            session=session,
        )
        if not targets:
            self.last_test_report = NotificationTestReport(
                delivered_targets=[],
                errors=[
                    "未解析到可用的 Telegram 投递目标（请检查主群 ID、话题或管理员配置）"
                ],
                disabled=False,
            )
            return False

        rendered = NotificationRenderer.render(payload)
        sent, self.last_test_report = await self._send_targets_sync(
            rendered=rendered, targets=targets
        )
        return bool(sent)

    async def deliver_direct_dm(
        self,
        *,
        user_id: int,
        message: str,
        parse_mode: str | None = "html",
        buttons: Sequence[Any] | None = None,
        file: Any = None,
        client: Any | None = None,
        skip_inbox_fallback: bool = False,
        fallback_payload: NotificationPayload | None = None,
        server_id: int | None = None,
    ) -> tuple[bool, str | None]:
        """同步向指定用户发送私聊消息，统一经由共享节流管线投递并按需执行脱敏站内兜底。

        Args:
            user_id: 目标 Telegram 用户 ID。
            message: 已渲染完成的待发送消息正文。
            parse_mode: Telegram 解析模式（默认 ``"html"``，敏感凭据或旧式交互卡片可传 ``"markdown"`` / ``"md"``）。
            buttons: 可选内联按钮列表。
            file: 可选附件或海报媒体。
            client: 可选显式传入的 Telethon 客户端；为空时回退 ``runtime.get_telethon_client()``。
            skip_inbox_fallback: 为 ``True`` 时私聊失败后禁止写入站内兜底收件箱（如同步弹窗已当场返回凭据）。
            fallback_payload: 允许站内兜底时用于生成脱敏收件箱摘要的强类型载荷。
            server_id: 关联服务器实例 ID。

        Returns:
            ``(delivered, error_message)`` 二元组；投递成功时 ``error_message`` 为 ``None``。
        """
        active_client = client or self.runtime.get_telethon_client()
        if active_client is None:
            error = "Telethon 客户端不可用"
        else:
            try:
                await self.runtime.send_with_chat_pacing(
                    active_client,
                    chat_id=user_id,
                    message=message,
                    file=file,
                    buttons=buttons,
                    parse_mode=parse_mode,
                )
                return True, None
            except (RPCError, ValueError, TypeError, OSError) as exc:
                error = str(exc) or type(exc).__name__

        if not skip_inbox_fallback and fallback_payload is not None:
            await self.runtime.persist_inbox_fallback(
                self._build_dm_job(
                    get_event_spec(fallback_payload.event),
                    NotificationRenderer.render(fallback_payload),
                    user_id=user_id,
                    server_id=server_id,
                ),
                error_message=error,
            )
        return False, error


def attach_external_client_hooks(
    client: BaseClient,
    *,
    app: FastAPI | Any,
    server_id: int,
    server_name: str,
    server_type: str,
) -> None:
    """为外部媒体/Arr/qB 客户端统一挂载异常冷却告警与恢复自愈通知钩子。

    Args:
        client: 继承自 ``BaseClient`` 的外部 HTTP 客户端实例。
        app: FastAPI 应用实例或携带 ``state`` 的替身对象。
        server_id: 数据库服务器实例 ID。
        server_name: 服务器显示名称。
        server_type: 服务器类型字符串（如 ``emby`` / ``qbittorrent``）。
    """
    source_key = f"client:{server_type}:{server_id}"

    async def _on_error(
        operation: str, status_code: int | None, error_message: str, service_down: bool
    ) -> None:
        """外部客户端请求异常时向统一管线发射带同源冷却的告警事件。

        单个接口报错与整个服务不可用分开冷却，否则前者会使随后真正的离线告警被静默。
        """
        await emit_notification_safely(
            app,
            ExternalServerErrorPayload(
                server_name=server_name,
                server_type=server_type,
                operation=operation,
                status_code=status_code,
                error_message=error_message,
            ),
            server_id=server_id,
            source_key=source_key if service_down else f"{source_key}:endpoint",
        )

    async def _on_recovered(operation: str) -> None:
        """外部客户端故障自愈后发射恢复事件并解除同源告警冷却。"""
        await emit_notification_safely(
            app,
            ExternalServerRecoveredPayload(
                server_name=server_name,
                server_type=server_type,
                operation=operation,
                detail="外部服务通信已恢复正常",
            ),
            server_id=server_id,
            source_key=source_key,
        )

    client.set_request_hooks(
        on_request_error=_on_error, on_request_recovered=_on_recovered
    )


async def cleanup_expired_notification_records(
    session: AsyncSession,
    *,
    now: datetime | None = None,
    retention_days: int = 30,
) -> tuple[int, int]:
    """清理超过保留天数（默认 30 天）的站内兜底收件箱记录与运维告警日志。

    Args:
        session: 异步数据库会话。
        now: 可选当前时间基准（用于测试确定性控制）。
        retention_days: 保留天数（默认 30 天）。

    Returns:
        ``(deleted_inbox_count, deleted_ops_count)`` 清理计数元组。
    """
    cutoff = (to_utc(now) if now is not None else utc_now()) - timedelta(
        days=max(1, int(retention_days))
    )
    inbox_deleted = await NotificationInboxRepository(session).delete_expired_records(
        cutoff
    )
    ops_deleted = await OpsAlertRepository(session).delete_expired_records(cutoff)
    return inbox_deleted, ops_deleted
