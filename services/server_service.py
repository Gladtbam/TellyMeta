"""媒体、Arr 与下载器服务器实例的新增、更新、启停与删除。"""

import json
from typing import Any

import httpx2
from fastapi import FastAPI
from loguru import logger
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from core.telegram_message import TelegramMessage
from core.url_utils import is_http_url, is_same_host
from models.blind_boxes import BLANKS, DEFAULT_BLIND_BOX_CONFIG
from models.events import (
    NotificationRouteCategory,
    NotificationRouteScope,
    NotificationTargetType,
)
from models.orm import MEDIA_SERVER_TYPES, RegistrationMode, ServerInstance, ServerType
from models.schemas import (
    DefaultUserPolicyDto,
    PathMapping,
    ServerCreate,
    ServerUpdate,
)
from models.user_policy import serialize_server_default_user_policy
from repositories.config_repo import ConfigRepository
from repositories.notification_repo import NotificationRouteRepository
from repositories.server_repo import ServerRepository
from repositories.settings_schema import GAMES
from services.account_service import AccountService
from services.accounts.traffic import format_traffic_release_summary
from services.job_schedule import (
    remove_server_lifecycle_jobs,
    remove_server_translate_jobs,
)
from services.registration_announcement_service import (
    CloseReason,
    close_pinned_announcement_before_delete,
    sync_registration_announcement,
)
from services.request_service import RequestService
from services.result import Result
from services.server_clients import register_server_client, release_server_client
from services.traffic_service import invalidate_traffic_server_cache
from services.trash_guides import relocate_backup
from services.watch_time.heartbeat import remove_emby_heartbeat_job
from services.watch_time_service import stop_watch_time_tracking

_MASKED_API_KEY = "******"
_CONNECT_ERRORS = (httpx2.HTTPError, httpx2.InvalidURL, ValueError, OSError)

# 变更后需要重建运行期客户端的字段
_CLIENT_FIELDS = frozenset({"name", "url", "api_key", "path_mappings", "qb_username"})
# 需要专门转换、校验或触发副作用，不能直接按列写入的字段
_SPECIAL_UPDATE_FIELDS = {
    "api_key",
    "is_enabled",
    "nsfw_enabled",
    "path_mappings",
    "default_user_policy",
    "qb_username",
    "qb_server_id",
    "public_url",
}


def _serialize_path_mappings(mappings: list[PathMapping]) -> str:
    """序列化路径映射，忽略任一侧为空的未填写行。"""
    return json.dumps({m.remote: m.local for m in mappings if m.remote and m.local})


def _normalize_public_url(raw: str | None) -> str | None:
    """整理对外地址；未填写时返回 ``None``。

    Raises:
        ValueError: 不是完整的 http(s) 地址时抛出。
    """
    url = (raw or "").strip().rstrip("/")
    if not url:
        return None
    if not is_http_url(url):
        raise ValueError("对外地址需以 http:// 或 https:// 开头")
    return url


class ServerService:
    """服务器实例管理，负责保持数据库配置、运行期客户端与调度任务一致。"""

    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
        self.session = session
        self.server_repo = ServerRepository(session)

    @property
    def _scheduler(self) -> Any:
        return getattr(self.app.state, "scheduler", None)

    async def _connect(self, server: ServerInstance) -> None:
        """登记服务器客户端并立即校验登录；失败时释放客户端并抛出原始异常。"""
        client = await register_server_client(self.app, server)
        try:
            await client.check_connection()
        except Exception:
            await release_server_client(self.app, server.id)
            raise

    async def reload_client(self, server: ServerInstance) -> str | None:
        """按最新配置重建服务器客户端并校验登录。

        登录失败时仍保留新客户端（后续请求会自动重试登录），仅返回供界面展示的原因。

        Returns:
            连接正常时返回 ``None``，否则返回失败原因文本。
        """
        try:
            client = await register_server_client(self.app, server)
            await client.check_connection()
        except _CONNECT_ERRORS as exc:
            logger.warning("服务器 {} 配置已更新但连接失败: {}", server.name, exc)
            return str(exc) or type(exc).__name__
        return None

    async def _check_qb_binding(self, qb_server_id: int | None) -> None:
        if qb_server_id is None:
            return
        target = await self.server_repo.get_by_id(qb_server_id)
        if target is None or target.server_type != ServerType.QBITTORRENT:
            raise ValueError("绑定的 qBittorrent 服务器不存在或类型不匹配")

    @staticmethod
    def _serialize_default_policy(
        policy: DefaultUserPolicyDto | None, server_type: str
    ) -> str | None:
        """序列化默认 UserPolicy 模板；非媒体服务器仅允许传入空模板。"""
        if policy is None:
            return None
        if server_type not in MEDIA_SERVER_TYPES:
            if policy.enabled or policy.extra_json:
                raise ValueError("仅 Emby/Jellyfin 媒体服务器支持配置默认 UserPolicy")
            return None
        return serialize_server_default_user_policy(policy, server_type)

    async def add_server(self, data: ServerCreate) -> Result:
        """添加新服务器并初始化运行期客户端连接，连接失败时回滚删除已创建的记录。

        Args:
            data: 已通过字段校验的创建请求。

        Returns:
            包含添加结果状态与提示文案的 ``Result`` 对象。
        """
        try:
            await self._check_qb_binding(data.qb_server_id)
            public_url = _normalize_public_url(data.public_url)
            default_policy = self._serialize_default_policy(
                data.default_user_policy, data.server_type
            )
        except ValueError as exc:
            return Result(False, str(exc))

        try:
            server = await self.server_repo.add(
                **data.model_dump(
                    exclude={"default_user_policy", "path_mappings", "public_url"}
                ),
                public_url=public_url,
                default_user_policy=default_policy,
                path_mappings=_serialize_path_mappings(data.path_mappings),
            )
        except IntegrityError:
            await self.session.rollback()
            return Result(False, "服务器名称已存在，请勿重复添加。")
        except SQLAlchemyError as exc:
            await self.session.rollback()
            logger.error("添加服务器时数据库错误: {}", exc)
            return Result(False, "系统数据库错误，请联系管理员")

        if not server.is_enabled:
            return Result(
                True,
                TelegramMessage.render_markdown(
                    t"✅ 服务器 **{data.name}** 添加成功，当前为停用状态。"
                ),
            )

        try:
            await self._connect(server)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            await self.server_repo.delete(server.id)
            return Result(
                False,
                TelegramMessage.render_markdown(t"❌ 连接服务器失败 (已回滚): {exc!s}"),
            )

        invalidate_traffic_server_cache(self.app)
        notes = ""
        if warning := await sync_registration_announcement(
            self.app, self.session, server.id
        ):
            notes = f"（{warning}）"
        return Result(
            True,
            TelegramMessage.render_markdown(
                t"✅ 服务器 **{data.name}** 添加成功并已上线！{notes}"
            ),
        )

    async def _collect_changes(
        self, server: ServerInstance, data: ServerUpdate
    ) -> dict[str, Any]:
        """将更新请求转换为待写入的列值。

        Raises:
            ValueError: 地址、qBittorrent 绑定或默认策略不合法时抛出。
        """
        changes = data.model_dump(exclude_none=True, exclude=_SPECIAL_UPDATE_FIELDS)
        # 空字符串表示表单未填写，不覆盖既有值
        for field in ("name", "url", "registration_mode"):
            if not changes.get(field):
                changes.pop(field, None)

        if data.api_key and data.api_key != _MASKED_API_KEY:
            changes["api_key"] = data.api_key
        elif server.api_key and not is_same_host(
            server.url, changes.get("url", server.url)
        ):
            # 否则任何管理员都能把地址改成自己的服务器来取得已隐藏的密钥
            raise ValueError("更换了服务器地址，请重新填写 API Key 或密码")
        if data.public_url is not None:
            changes["public_url"] = _normalize_public_url(data.public_url)
        if data.qb_username is not None:
            changes["qb_username"] = data.qb_username.strip() or None
        if "qb_server_id" in data.model_fields_set:
            await self._check_qb_binding(data.qb_server_id)
            changes["qb_server_id"] = data.qb_server_id
        # 仅当请求显式传入 path_mappings 时覆盖，避免局部 PATCH 误清空既有映射
        if "path_mappings" in data.model_fields_set:
            changes["path_mappings"] = _serialize_path_mappings(data.path_mappings)
        if data.default_user_policy is not None:
            if server.server_type not in MEDIA_SERVER_TYPES:
                raise ValueError("仅 Emby/Jellyfin 媒体服务器支持配置默认 UserPolicy")
            changes["default_user_policy"] = self._serialize_default_policy(
                data.default_user_policy, server.server_type
            )
        return changes

    async def update_server(self, server: ServerInstance, data: ServerUpdate) -> Result:
        """更新服务器配置，并按实际变更同步客户端、流量停用态、公告与 NSFW 权限。

        先完成全部校验再落库，随后才执行启停与外部副作用；外部失败不会撤销已保存的配置，
        而是附加在返回文案中。

        Args:
            server: 目标服务器实例，须归属当前会话。
            data: 部分更新请求，未传字段保持不变。
        """
        try:
            changes = await self._collect_changes(server, data)
        except ValueError as exc:
            return Result(False, str(exc))

        server_id = server.id
        previous_url = server.url
        same_server = data.api_key in (None, _MASKED_API_KEY, server.api_key)
        was_enabled = server.is_enabled
        previous_topics = (server.notify_topic_id, server.request_notify_topic_id)
        quota_changed = data.traffic_quota_bytes is not None and (
            data.traffic_quota_bytes != (server.traffic_quota_bytes or 0)
        )
        nsfw_changed = data.nsfw_enabled is not None and (
            data.nsfw_enabled != bool(server.nsfw_enabled)
        )

        reopens_registration = changes.get(
            "registration_mode", server.registration_mode
        ) == RegistrationMode.COUNT and (
            server.registration_mode != RegistrationMode.COUNT
            or changes.get("registration_count_limit", 0)
            > (server.registration_count_limit or 0)
        )

        if data.enable_traffic is False or quota_changed:
            # 必须在关闭单服流量或变更配额之前把在途字节刷盘，保证后续余量重算与解封准确
            await AccountService(self.app, self.session).flush_pending_traffic()
        if changes:
            try:
                await self.server_repo.update(server_id, **changes)
            except IntegrityError:
                await self.session.rollback()
                return Result(False, "服务器名称已存在，请更换名称。")
            invalidate_traffic_server_cache(self.app)
        if same_server and server.url != previous_url:
            await relocate_backup(self.session, server_id, previous_url, server.url)
        if reopens_registration:
            await self.server_repo.forget_registration_slots(server_id)
        await self._sync_changed_topic_routes(server_id, data, previous_topics)

        notes = ""
        if data.enable_watch_time is False:
            await stop_watch_time_tracking(self.app, self.session, server_id)
        if data.enable_llm_translate is False:
            remove_server_translate_jobs(self._scheduler, server_id)
        if (
            data.enable_traffic is False
            or data.enable_traffic_auto_suspend is False
            or quota_changed
        ):
            released, failed = await AccountService(
                self.app, self.session
            ).release_traffic_suspensions(server_id)
            notes += format_traffic_release_summary(released, failed, as_suffix=True)

        if data.is_enabled is not None and data.is_enabled != was_enabled:
            toggled = await self.toggle_server_status(server_id)
            if not toggled.success:
                notes += f"（{toggled.message}）"
        elif (
            was_enabled
            and not _CLIENT_FIELDS.isdisjoint(changes)
            and (error := await self.reload_client(server))
        ):
            notes += f"（⚠️ 但连接服务器失败：{error}）"

        if server.server_type in MEDIA_SERVER_TYPES:
            close_reason: CloseReason = (
                "server_disabled" if data.is_enabled is False else "manual"
            )
            if warning := await sync_registration_announcement(
                self.app, self.session, server_id, close_reason=close_reason
            ):
                notes += f"（{warning}）"

        if nsfw_changed:
            return await self._apply_nsfw_switch(
                server_id, enabled=bool(data.nsfw_enabled), notes=notes
            )
        return Result(True, f"配置已保存{notes}")

    async def _apply_nsfw_switch(
        self, server_id: int, *, enabled: bool, notes: str
    ) -> Result:
        """写入 NSFW 开关；关闭时撤销存量账户权限，开启时取消待重试的撤权。"""
        await self.server_repo.update(server_id, nsfw_enabled=enabled)
        if enabled:
            self._discard_pending_nsfw_revokes(server_id)
            return Result(True, f"配置已保存{notes}")

        revoked, failed = await AccountService(
            self.app, self.session
        ).revoke_server_nsfw(server_id)
        if failed > 0:
            return Result(
                True,
                f"NSFW 开关已关闭（已禁止成员新开启），但有 {failed} 个现有账户撤权失败，"
                f"已加入待重试队列，请检查媒体服务器状态{notes}。",
            )
        return Result(
            True,
            f"配置已保存，NSFW 开关已关闭，已撤销 {revoked} 个现有账户的 NSFW 权限{notes}。",
        )

    def _discard_pending_nsfw_revokes(self, server_id: int) -> None:
        pending = getattr(self.app.state, "_pending_nsfw_revokes", None)
        if isinstance(pending, dict):
            pending.pop(server_id, None)

    async def _sync_changed_topic_routes(
        self,
        server_id: int,
        data: ServerUpdate,
        previous_topics: tuple[int | None, int | None],
    ) -> None:
        """仅在遗留话题字段实际改变时同步单服通知路由，避免常规保存覆盖高级路由规则。"""
        for category, topic, previous in (
            (
                NotificationRouteCategory.MEDIA_LIBRARY,
                data.notify_topic_id,
                previous_topics[0],
            ),
            (
                NotificationRouteCategory.MEDIA_REQUEST,
                data.request_notify_topic_id,
                previous_topics[1],
            ),
        ):
            if topic is not None and topic != previous:
                await self._apply_topic_route(server_id, category, topic)

    async def _apply_topic_route(
        self, server_id: int, category: NotificationRouteCategory, topic: int
    ) -> None:
        """将话题 ID（正数为话题，负数为群组/频道，0 为清除）写入单服覆盖路由。"""
        repo = NotificationRouteRepository(self.session)
        existing = await repo.get_route(
            scope_type=NotificationRouteScope.SERVER,
            server_id=server_id,
            category=category,
        )
        if topic == 0:
            if existing is not None:
                await repo.delete_server_route(server_id=server_id, category=category)
            return

        is_topic = topic > 0
        await repo.upsert_route(
            scope_type=NotificationRouteScope.SERVER,
            server_id=server_id,
            category=category,
            target_type=(
                NotificationTargetType.FORUM_TOPIC
                if is_topic
                else NotificationTargetType.CHAT_OR_CHANNEL
            ),
            target_chat_id=(
                topic
                if not is_topic
                else (existing.target_chat_id if existing is not None else None)
            ),
            target_topic_id=topic if is_topic else None,
            escalate_admin_dm=bool(existing is not None and existing.escalate_admin_dm),
            enabled_events=(
                sorted(repo.parse_enabled_events(existing.enabled_events_json))
                if existing is not None
                else []
            ),
            admin_ids=(
                repo.parse_admin_ids(existing.admin_ids_json)
                if existing is not None
                else ()
            ),
        )

    async def toggle_server_status(self, server_id: int) -> Result:
        """切换服务器启用状态并同步外部客户端连接与生命周期调度。

        启用时连接外部服务器并校准该服存量账号；连接失败则恢复为停用。
        停用时断开客户端，清理活跃播放会话、心跳与账号生命周期任务，历史数据保留。

        Args:
            server_id: 目标服务器实例 ID。

        Returns:
            包含操作成功状态与 Markdown 提示文本的 ``Result`` 对象。
        """
        server = await self.server_repo.toggle_enabled(server_id)
        if not server:
            return Result(False, "服务器不存在")

        if server.is_enabled:
            try:
                await self._connect(server)
            except _CONNECT_ERRORS as exc:
                await self.server_repo.toggle_enabled(server_id)
                return Result(
                    False,
                    TelegramMessage.render_markdown(
                        t"❌ 启用失败，无法连接到服务器: {exc!s}"
                    ),
                )
            invalidate_traffic_server_cache(self.app)
            await AccountService(self.app, self.session).calibrate_account_lifecycles(
                server_id=server_id
            )
            await sync_registration_announcement(self.app, self.session, server_id)
            return Result(
                True,
                TelegramMessage.render_markdown(
                    t"✅ 服务器 **{server.name}** 已启用并连接。"
                ),
            )

        await release_server_client(self.app, server_id)
        await stop_watch_time_tracking(self.app, self.session, server_id)
        remove_server_lifecycle_jobs(self._scheduler, server_id)
        await sync_registration_announcement(
            self.app, self.session, server_id, close_reason="server_disabled"
        )
        invalidate_traffic_server_cache(self.app)
        return Result(
            True,
            TelegramMessage.render_markdown(
                t"🔴 服务器 **{server.name}** 已停用并断开连接。"
            ),
        )

    async def delete_server(self, server_id: int) -> Result:
        """删除服务器，并清理其客户端连接、心跳、翻译与账号生命周期任务。

        Args:
            server_id: 待删除的服务器实例 ID。
        """
        remove_emby_heartbeat_job(self._scheduler, server_id)
        remove_server_lifecycle_jobs(self._scheduler, server_id)
        remove_server_translate_jobs(self._scheduler, server_id)
        # 删除服务器记录前先取消其主群开放注册置顶公告并标记已关闭
        await close_pinned_announcement_before_delete(self.app, self.session, server_id)
        await RequestService(self.app, self.session).close_for_server(server_id)
        await release_server_client(self.app, server_id)
        self._discard_pending_nsfw_revokes(server_id)
        await self.server_repo.delete(server_id)
        await self._forget_in_settings(server_id)
        invalidate_traffic_server_cache(self.app)
        return Result(True, "服务器已删除")

    async def _forget_in_settings(self, server_id: int) -> None:
        """从设置中移除已删除的服务器；SQLite 会重用编号，留着会指向之后添加的服务器。"""
        config = ConfigRepository(self.session)
        box = config.get_blind_box_config()
        prizes = [prize for prize in box.prizes if prize.server_id != server_id]
        if len(prizes) < len(box.prizes):
            changes: dict[str, Any] = {"prizes": prizes}
            if all(prize.kind in BLANKS for prize in prizes):
                # 没有奖品了：先关闭，等管理员重新设置。默认奖品要和计价方式、价格配套
                default = DEFAULT_BLIND_BOX_CONFIG
                changes = {
                    "enabled": False,
                    "points_mode": default.points_mode,
                    "price": default.price,
                    "prizes": default.prizes,
                }
            await config.set_settings(
                config.KEY_BLIND_BOX, box.model_copy(update=changes).model_dump_json()
            )
        quiz_ids = config.read_group(GAMES)["quiz_server_ids"]
        remaining = [quiz_id for quiz_id in quiz_ids if quiz_id != server_id]
        # 清空表示使用全部服务器，因此只剩它一个时保留
        if remaining and len(remaining) < len(quiz_ids):
            await config.save_group(GAMES, {"quiz_server_ids": remaining})
