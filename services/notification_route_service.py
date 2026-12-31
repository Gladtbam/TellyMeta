"""通知路由的展示、修改、实测，以及运维告警记录。

实际投递由 ``services.notification_service`` 完成，本模块只负责管理员看到和修改的部分。
"""

import json
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from core.config import get_settings
from core.errors import ApiError
from core.time_utils import utc_now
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
from models.orm import NotificationRoute, OpsAlertLog, ServerInstance
from models.schemas import (
    NotificationRouteDeleteResponse,
    NotificationRouteDto,
    NotificationRoutesResponse,
    NotificationRouteTestRequest,
    NotificationRouteTestResponse,
    NotificationRouteUpsertDto,
    OpsAlertLogDto,
    OpsAlertLogsPageResponse,
    OptionalEventOptionDto,
    RouteAdminDto,
    RouteCategoryLabelOverrideDto,
    RouteCategoryMetaDto,
    ServerCategoryRouteStateDto,
    ServerRouteOverviewDto,
)
from repositories.notification_repo import (
    NotificationRouteRepository,
    OpsAlertRepository,
)
from repositories.server_repo import ServerRepository
from services.group_members import resolve_tg_display_names
from services.notification_service import (
    NotificationService,
    resolve_server_route_precedence,
)
from services.user_service import UserService

OPS_LOG_DAYS = 30

type OptionalEvents = dict[str, list[OptionalEventOptionDto]]

# 早期版本把话题保存在服务器上，尚未改用通知路由时仍以这些字段为准
_LEGACY_TOPIC_FIELDS = {
    NotificationRouteCategory.MEDIA_LIBRARY: "notify_topic_id",
    NotificationRouteCategory.MEDIA_REQUEST: "request_notify_topic_id",
}


def _to_dto(route: NotificationRoute) -> NotificationRouteDto:
    is_server = route.scope_type == NotificationRouteScope.SERVER
    return NotificationRouteDto(
        id=route.id,
        scope_type="server" if is_server else "global",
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


def _default_global_route(category: NotificationRouteCategory) -> NotificationRouteDto:
    """尚未保存过的全局类别所采用的内置路由。"""
    target = DEFAULT_GLOBAL_ROUTE_TARGETS.get(category, NotificationTargetType.DISABLED)
    return NotificationRouteDto(
        scope_type="global", category=category.value, target_type=target.value
    )


def _legacy_topic(
    server: ServerInstance, category: NotificationRouteCategory
) -> int | None:
    field = _LEGACY_TOPIC_FIELDS.get(category)
    return (getattr(server, field) or None) if field else None


def _legacy_route(
    server_id: int, category: NotificationRouteCategory, topic_id: int
) -> NotificationRouteDto:
    """按投递时的规则解释服务器上的旧话题字段：正数为话题，负数为群组或频道。"""
    is_topic = topic_id > 0
    target = (
        NotificationTargetType.FORUM_TOPIC
        if is_topic
        else NotificationTargetType.CHAT_OR_CHANNEL
    )
    return NotificationRouteDto(
        scope_type="server",
        server_id=server_id,
        category=category.value,
        target_type=target.value,
        target_chat_id=None if is_topic else topic_id,
        target_topic_id=topic_id if is_topic else None,
    )


def _resolve_state(
    server: ServerInstance,
    category: NotificationRouteCategory,
    override: NotificationRouteDto | None,
    global_route: NotificationRouteDto | None,
) -> ServerCategoryRouteStateDto:
    """服务器在某一类别下实际生效的路由，以及它来自哪里。"""
    legacy_topic = _legacy_topic(server, category)
    source, chosen = resolve_server_route_precedence(
        server_override=override,
        global_route=global_route,
        legacy_topic_id=legacy_topic,
        category=category,
    )
    if source == "legacy_topic" and legacy_topic:
        chosen = _legacy_route(server.id, category, legacy_topic)
    elif source == "default_disabled":
        chosen = NotificationRouteDto(
            scope_type="server",
            server_id=server.id,
            category=category.value,
            target_type=NotificationTargetType.DISABLED.value,
        )
    is_override = source == "server_override"
    return ServerCategoryRouteStateDto(
        category=category.value,
        source=source,
        is_override=is_override,
        effective=chosen or _default_global_route(category),
        override=chosen if is_override else None,
        legacy_topic_id=legacy_topic,
    )


def _describe_optional_events() -> OptionalEvents:
    """各类别中默认关闭、可由管理员开启的事件。"""
    categories = dict.fromkeys((*GLOBAL_ROUTE_CATEGORIES, *SERVER_ROUTE_CATEGORIES))
    return {
        category.value: [
            OptionalEventOptionDto(
                event=event.value,
                label=OPTIONAL_EVENT_LABELS.get(event, event.value),
                severity=get_event_spec(event).severity.value,
                server_types=list(OPTIONAL_EVENT_SERVER_TYPES.get(event, ())),
            )
            for event in get_optional_events_for_category(category)
        ]
        for category in categories
    }


def _describe_category(
    category: NotificationRouteCategory,
    optional_events: OptionalEvents,
    *,
    is_server: bool,
) -> RouteCategoryMetaDto:
    """设置页中一个类别的标题、说明与可选目标。"""
    label, description = ROUTE_CATEGORY_LABELS[category]
    type_labels: dict[str, RouteCategoryLabelOverrideDto] = {}
    if is_server:
        label, description = SERVER_ROUTE_CATEGORY_LABELS.get(
            category, (label, description)
        )
        type_labels = {
            server_type: RouteCategoryLabelOverrideDto(
                label=labels[category][0], description=labels[category][1]
            )
            for server_type, labels in SERVER_TYPE_ROUTE_CATEGORY_LABELS.items()
            if category in labels
        }
    targets = [
        NotificationTargetType.DISABLED,
        NotificationTargetType.MAIN_CHAT,
        NotificationTargetType.FORUM_TOPIC,
        NotificationTargetType.CHAT_OR_CHANNEL,
    ]
    if category in ADMIN_DM_ALLOWED_CATEGORIES:
        targets.append(NotificationTargetType.ADMIN_DM_GROUP)
    return RouteCategoryMetaDto(
        category=category.value,
        label=label,
        description=description,
        allowed_target_types=[target.value for target in targets],
        supports_escalate_admin_dm=category == NotificationRouteCategory.OPS_ALERT,
        inherits_global=is_server and category in SERVER_INHERITABLE_ROUTE_CATEGORIES,
        optional_events=optional_events[category.value],
        server_type_labels=type_labels,
    )


def _parse_targets(raw: str | None) -> list[str]:
    try:
        targets = json.loads(raw or "[]")
    except ValueError:
        return []
    return [str(target) for target in targets] if isinstance(targets, list) else []


def _to_log_dto(entry: OpsAlertLog, server_names: dict[int, str]) -> OpsAlertLogDto:
    return OpsAlertLogDto(
        id=entry.id,
        source_key=entry.source_key,
        server_id=entry.server_id,
        server_name=server_names.get(entry.server_id) if entry.server_id else None,
        event_type=str(entry.event_type),
        severity=str(entry.severity),
        title=entry.title,
        body_text=entry.body_text,
        delivered_targets=_parse_targets(entry.delivered_targets_json),
        delivery_status=entry.delivery_status,
        error_message=entry.error_message,
        created_at=entry.created_at,
    )


class NotificationRouteService:
    """管理员对通知路由的查看、修改与实测。"""

    def __init__(self, session: AsyncSession, notifications: NotificationService):
        self.session = session
        self.notifications = notifications
        self.route_repo = NotificationRouteRepository(session)
        self.server_repo = ServerRepository(session)

    async def describe(self) -> NotificationRoutesResponse:
        """全局路由、各服务器的独立路由，以及每台服务器实际生效的结果。"""
        saved_global: dict[str, NotificationRouteDto] = {}
        overrides: dict[tuple[int, str], NotificationRouteDto] = {}
        for route in await self.route_repo.get_all_routes():
            dto = _to_dto(route)
            if dto.scope_type == "global":
                saved_global[dto.category] = dto
            elif dto.server_id:
                overrides[dto.server_id, dto.category] = dto
        global_routes = {
            category.value: saved_global.get(category.value)
            or _default_global_route(category)
            for category in GLOBAL_ROUTE_CATEGORIES
        }
        servers = [
            ServerRouteOverviewDto(
                server_id=server.id,
                server_name=server.name,
                server_type=str(server.server_type),
                notify_topic_id=server.notify_topic_id,
                request_notify_topic_id=server.request_notify_topic_id,
                categories={
                    category.value: _resolve_state(
                        server,
                        category,
                        overrides.get((server.id, category.value)),
                        global_routes.get(category.value),
                    )
                    for category in SERVER_TYPE_ROUTE_CATEGORIES.get(
                        str(server.server_type), SERVER_ROUTE_CATEGORIES
                    )
                },
            )
            for server in await self.server_repo.get_all()
        ]
        optional_events = _describe_optional_events()
        chat_id = int(get_settings().telegram_chat_id or 0) or None
        return NotificationRoutesResponse(
            global_routes=list(global_routes.values()),
            server_routes=list(overrides.values()),
            servers=servers,
            categories=[
                _describe_category(category, optional_events, is_server=False)
                for category in GLOBAL_ROUTE_CATEGORIES
            ],
            server_categories=[
                _describe_category(category, optional_events, is_server=True)
                for category in SERVER_ROUTE_CATEGORIES
            ],
            optional_events=optional_events,
            admins=await self._list_admins(),
            telegram_chat_id_configured=chat_id is not None,
            telegram_chat_id=chat_id,
        )

    async def save(self, data: NotificationRouteUpsertDto) -> NotificationRouteDto:
        """新增或更新一条全局或单台服务器的路由。"""
        if data.server_id is not None:
            await self._get_server(data.server_id)
        await self._ensure_admins(data.admin_ids)
        route = await self.route_repo.upsert_route(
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
        return _to_dto(route)

    async def reset_server_route(
        self, server_id: int, category: NotificationRouteCategory
    ) -> NotificationRouteDeleteResponse:
        """删除服务器的独立路由，恢复为全局设置或关闭。"""
        server = await self._get_server(server_id)
        is_deleted = await self.route_repo.delete_server_route(server_id, category)
        # 旧话题字段在没有独立路由时会重新生效，需要一并清除
        has_legacy_topic = _legacy_topic(server, category) is not None
        if has_legacy_topic:
            await self.server_repo.update(
                server_id, **{_LEGACY_TOPIC_FIELDS[category]: None}
            )
        if not is_deleted and not has_legacy_topic:
            message = "该服务器没有单独设置这类通知"
        elif category in SERVER_OWNED_ROUTE_CATEGORIES:
            message = "已清除本服通知配置，恢复默认关闭状态"
        else:
            message = "已清除单服覆盖，恢复继承全局默认路由"
        return NotificationRouteDeleteResponse(
            success=True, deleted=is_deleted, message=message
        )

    async def send_test(
        self, data: NotificationRouteTestRequest, operator_id: int
    ) -> NotificationRouteTestResponse:
        """向已保存的路由或正在填写的目标发送测试消息。"""
        server_name = "系统全局"
        if data.server_id is not None:
            server_name = (await self._get_server(data.server_id)).name
        await self._ensure_admins(data.admin_ids)
        users = UserService(self.notifications.app, self.session)
        report = await self.notifications.send_test_to_route(
            category=data.category,
            server_id=data.server_id,
            server_name=server_name,
            target_type=data.target_type,
            target_chat_id=data.target_chat_id,
            target_topic_id=data.target_topic_id,
            escalate_admin_dm=data.escalate_admin_dm,
            admin_ids=data.admin_ids,
            operator_name=await users.resolve_user_display_name(
                operator_id, fallback="管理员"
            ),
            target_description=(
                data.target_type.value if data.target_type else "当前生效路由"
            ),
            message=data.message or "这是一条系统通知通路测试消息。",
            session=self.session,
        )
        delivered = list(report.delivered_targets)
        error = "; ".join(report.errors) or None
        if not delivered:
            message = error = error or "测试消息未送达任何目标"
        elif error:
            message = f"测试消息已部分送达（{len(delivered)} 个目标成功），部分失败"
        else:
            message = f"测试消息已成功发送至 {len(delivered)} 个目标"
        return NotificationRouteTestResponse(
            success=bool(delivered),
            message=message,
            delivered_targets=delivered,
            error=error,
        )

    async def list_ops_logs(
        self,
        *,
        limit: int,
        offset: int,
        event_type: str | None = None,
        severity: str | None = None,
        server_id: int | None = None,
    ) -> OpsAlertLogsPageResponse:
        """分页查询近 30 天的运维告警记录。"""
        repo = OpsAlertRepository(self.session)
        since = utc_now() - timedelta(days=OPS_LOG_DAYS)
        entries = await repo.list_logs(
            limit=limit,
            offset=offset,
            event_type=event_type,
            severity=severity,
            server_id=server_id,
            since=since,
        )
        total = await repo.count_logs(
            event_type=event_type, severity=severity, server_id=server_id, since=since
        )
        names = {server.id: server.name for server in await self.server_repo.get_all()}
        return OpsAlertLogsPageResponse(
            items=[_to_log_dto(entry, names) for entry in entries],
            total=total,
            limit=limit,
            offset=offset,
        )

    async def _get_server(self, server_id: int) -> ServerInstance:
        server = await self.server_repo.get_by_id(server_id)
        if server is None:
            raise ApiError(404, "SERVER_NOT_FOUND", "目标服务器不存在")
        return server

    async def _list_admins(self) -> list[RouteAdminDto]:
        """可以指定为接收人的管理员。"""
        admin_ids = sorted(await self.notifications.get_admin_ids(self.session))
        names = await resolve_tg_display_names(self.notifications.app, admin_ids)
        return [
            RouteAdminDto(id=uid, name=name)
            for uid, name in zip(admin_ids, names, strict=True)
        ]

    async def _ensure_admins(self, admin_ids: list[int]) -> None:
        """拒绝把非管理员设为管理员私聊的接收人。"""
        if not admin_ids:
            return
        current = await self.notifications.get_admin_ids(self.session)
        if unknown := set(admin_ids) - current:
            ids = "、".join(map(str, sorted(unknown)))
            raise ApiError(
                400,
                "ROUTE_ADMIN_INVALID",
                f"所选接收人已不是管理员：{ids}，请重新选择",
            )
