"""TRaSH Guides 同步：保存选择、展示差异、确认后写入，以及恢复到写入前。"""

import asyncio
import contextlib
from collections.abc import Iterator
from typing import Any, Literal, cast

import httpx2
from fastapi import FastAPI
from loguru import logger
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from clients.arr_client import ArrClient
from core.database import async_session
from core.time_utils import utc_now
from models.orm import ServerInstance, ServerType, TrashSync
from models.trash_guides import (
    TrashChangeDto,
    TrashChangeGroupDto,
    TrashGuideStatusDto,
    TrashPreviewResponse,
    TrashServerStateDto,
    TrashSyncResponse,
    TrashSyncSettings,
)
from repositories.config_repo import ConfigRepository
from repositories.trash_repo import TrashSyncRepository
from services.notification_renderer import (
    TrashGuidesRecoveredPayload,
    TrashGuidesUnsupportedPayload,
    TrashGuidesUpdatePayload,
)
from services.notification_service import emit_notification_safely
from services.trash_guides.customize import normalize_settings
from services.trash_guides.describe import describe_options, describe_server
from services.trash_guides.guide import (
    Guide,
    GuideStore,
    get_guide_store,
)
from services.trash_guides.planner import (
    ManagedState,
    Resource,
    ServerState,
    SyncPlan,
    build_plan,
)

# 旧版服务器没有查询体积上限的接口，上限固定为 400
_LEGACY_SIZE_LIMIT = 400
_UNRECOGNIZED = "服务器返回的内容无法识别，请检查地址是否正确"
# 打开同步页面时，最多等待服务器这么多秒
_DESCRIBE_TIMEOUT = 15


class TrashSyncError(Exception):
    """可直接展示给管理员的同步错误。"""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


class Backup(BaseModel):
    """首次同步前的服务器配置，只包含被本程序修改过的部分。"""

    url: str
    formats: dict[int, Resource] = {}
    profiles: dict[int, Resource] = {}
    definitions: dict[int, Resource] = {}
    naming: Resource | None = None


def describe_http_error(exc: httpx2.HTTPError) -> str:
    """提取 Sonarr / Radarr 返回的校验信息，便于管理员判断原因。"""
    if not isinstance(exc, httpx2.HTTPStatusError):
        return "无法连接服务器"
    status = exc.response.status_code
    if status in (401, 403):
        return "API Key 无效或权限不足"
    with contextlib.suppress(ValueError, TypeError, AttributeError):
        body = exc.response.json()
        errors = body if isinstance(body, list) else [body]
        messages = [
            str(error.get("errorMessage") or error.get("message") or "")
            for error in errors
        ]
        if text := "；".join(filter(None, messages)):
            reason = "服务器拒绝了请求" if status < 500 else "服务器内部出错"
            return f"{reason}：{text[:300]}"
    return f"服务器返回错误 {status}"


class TrashGuidesService:
    """一台 Sonarr / Radarr 的同步操作。"""

    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
        self.session = session
        self.repo = TrashSyncRepository(session)
        self.store: GuideStore = get_guide_store(app)

    # --- 选择 ---

    async def describe(self, server_id: int) -> TrashSyncResponse:
        """返回同步页面需要的全部数据；服务器离线时仍可查看已保存的选择。"""
        server = await self._get_server(server_id)
        guide = await self.store.load()
        sync = await self.repo.get(server_id)
        state = TrashServerStateDto()
        server_error = ""
        try:
            async with asyncio.timeout(_DESCRIBE_TIMEOUT):
                overview = await _load_overview(self._client(server))
            state = describe_server(
                server.server_type, guide, _load_managed(sync), overview
            )
        except httpx2.HTTPError as exc:
            server_error = describe_http_error(exc)
        except TimeoutError:
            server_error = "服务器没有响应"
        except TrashSyncError as exc:
            server_error = str(exc)
        backup = _load_backup(sync)
        return TrashSyncResponse(
            server_name=server.name,
            server_type=cast(Literal["sonarr", "radarr"], str(server.server_type)),
            guide=self.status(),
            options=describe_options(server.server_type, guide) if guide else None,
            server=state,
            server_error=server_error,
            settings=_load_settings(sync),
            applied_at=sync.applied_at if sync else None,
            can_restore=backup is not None and backup.url == server.url,
        )

    def status(self) -> TrashGuideStatusDto:
        """返回本地指南的版本与下载状态。"""
        guide = self.store.guide
        return TrashGuideStatusDto(
            revision=guide.revision if guide else None,
            published_at=guide.published_at if guide else None,
            refreshing=self.store.refreshing,
            error=self.store.error,
        )

    async def save(self, server_id: int, settings: TrashSyncSettings) -> None:
        """校验并保存选择；不会修改 Sonarr / Radarr。"""
        server = await self._get_server(server_id)
        guide = (await self._require_guide()).for_type(server.server_type)
        try:
            normalize_settings(server.server_type, guide, settings)
        except ValueError as exc:
            raise TrashSyncError(str(exc)) from exc
        sync = await self._get_sync(server_id)
        sync.settings_json = settings.model_dump_json()
        await self.session.commit()

    # --- 差异与写入 ---

    async def preview(self, server_id: int) -> TrashPreviewResponse:
        """计算将要写入的改动，不做任何修改。"""
        server = await self._get_server(server_id)
        sync = await self._get_sync(server_id)
        plan, _state = await self._plan(server, sync)
        return TrashPreviewResponse(
            fingerprint=plan.fingerprint,
            groups=[
                TrashChangeGroupDto(
                    section=group.section,
                    profile_id=group.profile_id,
                    title=group.title,
                    changes=[
                        TrashChangeDto(
                            name=change.name,
                            action=change.action,
                            before=change.before,
                            after=change.after,
                            custom=change.custom,
                        )
                        for change in group.changes
                    ],
                )
                for group in plan.groups
            ],
            issues=plan.issues,
            notes=plan.notes,
            may_redownload=any(write.changed for write in plan.profiles),
        )

    async def apply(self, server_id: int, fingerprint: str) -> str:
        """写入管理员看过的改动，返回结果说明。

        Raises:
            TrashSyncError: 改动与看到的不一致，或写入没有全部完成。
        """
        with self._exclusive(server_id):
            server = await self._get_server(server_id)
            sync = await self._get_sync(server_id)
            guide = await self._require_guide()
            plan, state = await self._plan(server, sync)
            if plan.fingerprint != fingerprint:
                raise TrashSyncError("配置刚刚有变化，请重新查看改动后再确认", 409)
            if plan.change_count == 0:
                return "没有需要写入的改动"

            backup = _merge_backup(_load_backup(sync), server.url, plan, state)
            sync.backup_json = backup.model_dump_json()
            await self.session.commit()

            client = self._client(server)
            managed = _load_managed(sync)
            try:
                await _write_plan(client, plan, managed)
            except httpx2.HTTPError as exc:
                raise TrashSyncError(
                    f"没有全部写入：{describe_http_error(exc)}。"
                    "已写入的部分会保留，可以重新查看改动后继续，或恢复到同步前。",
                    502,
                ) from exc
            finally:
                sync.managed_json = managed.model_dump_json()
                await self.session.commit()

            sync.managed_json = plan.managed.model_dump_json()
            sync.revision = sync.notified_revision = guide.revision
            sync.applied_at = utc_now()
            await self.session.commit()
            logger.info(
                "已向 {} 写入 TRaSH Guides 的 {} 项改动", server.name, plan.change_count
            )

            message = f"已写入 {plan.change_count} 项改动"
            with contextlib.suppress(httpx2.HTTPError, TrashSyncError):
                remaining, _state = await self._plan(server, sync)
                if remaining.change_count:
                    message += (
                        f"，但有 {remaining.change_count} 项没有生效，请重新查看改动"
                    )
            return message

    async def restore(self, server_id: int) -> str:
        """将修改过的内容恢复到首次同步之前；新增的格式保留，但不再计分。"""
        with self._exclusive(server_id):
            server = await self._get_server(server_id)
            sync = await self._get_sync(server_id)
            backup = _load_backup(sync)
            if backup is None:
                raise TrashSyncError("没有可以恢复的内容")
            if backup.url != server.url:
                raise TrashSyncError("服务器地址已更换，之前的备份不适用于现在的服务器")
            try:
                await _restore_backup(self._client(server), backup)
            except httpx2.HTTPError as exc:
                raise TrashSyncError(
                    f"没有全部恢复：{describe_http_error(exc)}。请稍后重试。", 502
                ) from exc
            sync.managed_json = "{}"
            sync.backup_json = None
            sync.applied_at = None
            sync.revision = None
            if self.store.guide:
                sync.notified_revision = self.store.guide.revision
            await self.session.commit()
            logger.info("已将 {} 恢复到同步 TRaSH Guides 之前", server.name)
            return "已恢复到同步前的配置"

    async def summarize_pending(self, sync: TrashSync, guide: Guide) -> str | None:
        """概括一台服务器待确认的内容；没有改动时返回 ``None``。"""
        server = await self._get_server(sync.server_id)
        plan, _state = await self._plan(server, sync)
        parts = [f"{plan.change_count} 项改动"] if plan.change_count else []
        parts += plan.issues
        if not parts:
            sync.revision = guide.revision
            return None
        return f"{server.name}：{'；'.join(parts)}"

    # --- 内部方法 ---

    async def _plan(
        self, server: ServerInstance, sync: TrashSync
    ) -> tuple[SyncPlan, ServerState]:
        guide = (await self._require_guide()).for_type(server.server_type)
        settings = _load_settings(sync)
        try:
            state = await _load_state(
                self._client(server), server.server_type, settings
            )
        except httpx2.HTTPError as exc:
            raise TrashSyncError(
                f"无法读取 {server.name} 的配置：{describe_http_error(exc)}", 502
            ) from exc
        managed = _load_managed(sync)
        plan = build_plan(server.server_type, guide, settings, managed, state)
        return plan, state

    async def _require_guide(self) -> Guide:
        guide = await self.store.load()
        if guide is None:
            raise TrashSyncError("还没有下载指南，请先点「检查更新」")
        return guide

    async def _get_server(self, server_id: int) -> ServerInstance:
        server = await self.session.get(ServerInstance, server_id)
        if server is None or server.server_type not in (
            ServerType.SONARR,
            ServerType.RADARR,
        ):
            raise TrashSyncError("未找到对应的 Sonarr 或 Radarr", 404)
        return server

    async def _get_sync(self, server_id: int) -> TrashSync:
        sync = await self.repo.get(server_id)
        if sync is None:
            sync = TrashSync(server_id=server_id, settings_json="{}", managed_json="{}")
            self.session.add(sync)
        return sync

    def _client(self, server: ServerInstance) -> ArrClient[Any, Any]:
        state = self.app.state
        client = state.sonarr_clients.get(server.id) or state.radarr_clients.get(
            server.id
        )
        if client is None:
            raise TrashSyncError(f"{server.name} 已停用，请先启用")
        return client

    @contextlib.contextmanager
    def _exclusive(self, server_id: int) -> Iterator[None]:
        """同一台服务器同时只进行一次写入或恢复。"""
        if server_id in self.store.applying:
            raise TrashSyncError("正在写入这台服务器，请稍候", 409)
        self.store.applying.add(server_id)
        try:
            yield
        finally:
            self.store.applying.discard(server_id)


async def check_for_updates(app: FastAPI) -> None:
    """检查指南更新；有新版本且影响已选内容时，合并为一条通知发给管理员。"""
    async with async_session() as session:
        syncs = [
            sync
            for sync in await TrashSyncRepository(session).list_all()
            if _load_settings(sync) != TrashSyncSettings()
        ]
        if not syncs:
            return
        service = TrashGuidesService(app, session)
        await service.store.refresh()
        await _report_support(app, service.store)
        guide = await service.store.load()
        if guide is None:
            return
        pending: list[str] = []
        for sync in syncs:
            if guide.revision in (sync.revision, sync.notified_revision):
                continue
            try:
                summary = await service.summarize_pending(sync, guide)
            except TrashSyncError as exc:
                # 停用或离线的服务器留到下次检查
                logger.info("暂未检查 TRaSH Guides 差异: {}", exc)
                continue
            except Exception:
                # 一台服务器的意外错误不能让其他服务器也收不到更新通知
                logger.exception("检查 TRaSH Guides 差异失败: {}", sync.server_id)
                continue
            if summary:
                pending.append(summary)
            sync.notified_revision = guide.revision
        await session.commit()
    if pending:
        await emit_notification_safely(
            app,
            TrashGuidesUpdatePayload(servers=pending, published_at=guide.published_at),
            source_key=f"trash_guides:{guide.revision}",
        )


async def _report_support(app: FastAPI, store: GuideStore) -> None:
    """新版指南无法识别时通知管理员，能够读取后再通知一次；其间不重复提醒。"""
    key = ConfigRepository.KEY_TRASH_GUIDES_UNSUPPORTED
    reported = ConfigRepository.get_state(key)
    version = store.unsupported
    guide = store.guide
    if version is not None and not reported:
        payload = TrashGuidesUnsupportedPayload(
            reason=version.reason,
            published_at=version.published_at,
            current_published_at=guide.published_at if guide else None,
        )
    elif reported and guide is not None and not store.error:
        payload = TrashGuidesRecoveredPayload(published_at=guide.published_at)
    else:
        return
    # 没有可用的接收位置时不记录，下次检查再试
    if await emit_notification_safely(app, payload, source_key="trash_guides:support"):
        async with async_session() as session:
            await ConfigRepository(session).set_settings(
                key, version.revision if version else ""
            )


def _load_settings(sync: TrashSync | None) -> TrashSyncSettings:
    return TrashSyncSettings.model_validate_json(sync.settings_json if sync else "{}")


def _load_managed(sync: TrashSync | None) -> ManagedState:
    return ManagedState.model_validate_json(sync.managed_json if sync else "{}")


def _load_backup(sync: TrashSync | None) -> Backup | None:
    if sync is None or not sync.backup_json:
        return None
    return Backup.model_validate_json(sync.backup_json)


async def relocate_backup(
    session: AsyncSession, server_id: int, old_url: str, new_url: str
) -> None:
    """同一台服务器更换地址后，让首次同步前的备份继续有效。"""
    sync = await TrashSyncRepository(session).get(server_id)
    backup = _load_backup(sync)
    if sync is not None and backup is not None and backup.url == old_url:
        backup.url = new_url
        sync.backup_json = backup.model_dump_json()
        await session.commit()


# --- 与 Sonarr / Radarr 交互 ---


async def _read[T: (list[Any], dict[str, Any])](
    client: ArrClient[Any, Any], path: str, kind: type[T]
) -> T:
    """读取资源；反向代理的登录页等无法识别的内容转换为可展示的错误。"""
    try:
        data = await client.get_resource(path)
    except ValueError as exc:
        raise TrashSyncError(_UNRECOGNIZED, 502) from exc
    if not isinstance(data, kind):
        raise TrashSyncError(_UNRECOGNIZED, 502)
    return data


async def _load_overview(client: ArrClient[Any, Any]) -> ServerState:
    """读取同步页面用于对照的当前配置。"""
    return ServerState(
        profiles=await _read(client, "qualityprofile", list),
        definitions=await _read(client, "qualitydefinition", list),
        naming=await _read(client, "config/naming", dict),
    )


async def _load_state(
    client: ArrClient[Any, Any], server_type: str, settings: TrashSyncSettings
) -> ServerState:
    """读取已启用同步部分的当前配置。"""
    state = ServerState()
    if settings.profiles:
        state.formats = await _read(client, "customformat", list)
        state.profiles = await _read(client, "qualityprofile", list)
        if server_type == ServerType.RADARR:
            state.languages = await _read(client, "language", list)
    if settings.quality_size:
        state.definitions = await _read(client, "qualitydefinition", list)
        state.size_limit = await _load_size_limit(client)
    if settings.naming:
        state.naming = await _read(client, "config/naming", dict)
    return state


async def _load_size_limit(client: ArrClient[Any, Any]) -> float:
    try:
        limits = await _read(client, "qualitydefinition/limits", dict)
    except httpx2.HTTPStatusError as exc:
        if exc.response.status_code != 404:
            raise
        return _LEGACY_SIZE_LIMIT
    return limits["max"]


def _merge_backup(
    previous: Backup | None, url: str, plan: SyncPlan, state: ServerState
) -> Backup:
    """补充备份即将被修改的内容；已有备份的部分不再覆盖，始终保留首次同步前的状态。"""
    backup = previous if previous and previous.url == url else Backup(url=url)
    for write in plan.formats:
        if write.existing is not None:
            backup.formats.setdefault(write.existing["id"], write.existing)
    changed = {write.profile_id for write in plan.profiles if write.changed}
    for profile in state.profiles:
        if profile["id"] in changed:
            backup.profiles.setdefault(profile["id"], profile)
    updated = {item["id"] for item in plan.definitions}
    for definition in state.definitions:
        if definition["id"] in updated:
            backup.definitions.setdefault(definition["id"], definition)
    if plan.naming is not None and backup.naming is None:
        backup.naming = state.naming
    return backup


async def _write_plan(
    client: ArrClient[Any, Any], plan: SyncPlan, managed: ManagedState
) -> None:
    """依次写入格式、体积限制、命名和质量配置；``managed`` 随写入进度更新。"""
    for write in plan.formats:
        if write.existing is None:
            await client.create_resource("customformat", write.body)
        else:
            await client.update_resource(
                f"customformat/{write.existing['id']}", write.body
            )
            # 之后的步骤失败时，评分记录也要认得改名后的格式
            old_name, new_name = write.existing["name"], write.body["name"]
            for profile_id, names in managed.scored.items():
                managed.scored[profile_id] = [
                    new_name if name == old_name else name for name in names
                ]
        managed.formats[write.trash_id] = write.body["name"]
    if plan.definitions:
        await client.update_resource("qualitydefinition/update", plan.definitions)
    if plan.naming is not None:
        await client.update_resource(f"config/naming/{plan.naming['id']}", plan.naming)

    writes = {write.profile_id: write for write in plan.profiles if write.changed}
    if not writes:
        return
    # 新建格式后服务器会把它们加入每个质量配置，提交时必须全部包含，因此重新读取
    for profile in await _read(client, "qualityprofile", list):
        if write := writes.get(profile["id"]):
            body = {
                **profile,
                **write.fields,
                "formatItems": [
                    {**item, "score": write.scores.get(item["name"], item["score"])}
                    for item in profile["formatItems"]
                ],
            }
            await client.update_resource(f"qualityprofile/{profile['id']}", body)
            managed.scored[write.profile_id] = plan.managed.scored[write.profile_id]


async def _restore_backup(client: ArrClient[Any, Any], backup: Backup) -> None:
    current_ids = {item["id"] for item in await _read(client, "customformat", list)}
    for format_id, body in backup.formats.items():
        if format_id in current_ids:
            await client.update_resource(f"customformat/{format_id}", body)
    if backup.definitions:
        await client.update_resource(
            "qualitydefinition/update", list(backup.definitions.values())
        )
    if backup.naming is not None:
        await client.update_resource(
            f"config/naming/{backup.naming['id']}", backup.naming
        )
    for profile in await _read(client, "qualityprofile", list):
        saved = backup.profiles.get(profile["id"])
        if saved is None:
            continue
        # 备份之后新增的格式也必须包含在内，分数为 0
        scores = {item["format"]: item["score"] for item in saved["formatItems"]}
        body = {
            **saved,
            "formatItems": [
                {**item, "score": scores.get(item["format"], 0)}
                for item in profile["formatItems"]
            ],
        }
        await client.update_resource(f"qualityprofile/{profile['id']}", body)
