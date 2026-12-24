"""媒体库访问权限与默认权限模板。"""

import contextlib
import json
from collections.abc import Sequence
from typing import Any

from httpx2 import HTTPError, HTTPStatusError
from loguru import logger

from clients.media_service import MediaService
from core.media_utils import get_account_lock
from core.telegram_message import TelegramMessage
from models.orm import MEDIA_SERVER_TYPES, MediaUser, ServerInstance, ServerType
from models.protocols import User
from models.user_policy import (
    build_default_user_policy_patch,
    merge_user_policy,
    parse_server_default_user_policy,
)
from repositories.config_repo import ConfigRepository
from services.accounts.base import ADMIN_BOUND_REJECTION, AccountBase, split_ids
from services.external_accounts import compute_external_disabled_state
from services.notification_renderer import UserPolicySyncSummaryPayload
from services.result import Result


class AccountPermissions(AccountBase):
    """管理账号的 NSFW 媒体库权限与服务器默认权限。"""

    async def _apply_nsfw_policy(
        self,
        client: MediaService,
        media_user_id: str,
        server: ServerInstance,
        enable_nsfw: bool,
        current_policy: Any | None,
        all_libs: Sequence[Any] | None = None,
        account: MediaUser | None = None,
    ) -> None:
        """辅助方法：应用 NSFW 策略到媒体服务器
        Args:
            enable_nsfw: True 表示允许观看 NSFW (解锁)；False 表示禁止观看 (锁定)
            current_policy: 账号当前的策略；策略是整体覆盖写入，基于它修改才能保留其他权限与必填字段。
            all_libs: 可选，预先获取的媒体库列表，避免批量撤权时重复请求。
            account: 可选，账号锁内的最新本地账号；策略是整体覆盖写入，传入后本地封禁/停用的账号
                保持禁用，避免用较早读取的外部策略撤销并发完成的封禁。
        """
        # 1. 准备基础策略字典（支持传入已合并的字典或外部 UserPolicy 模型）
        if isinstance(current_policy, dict):
            policy_dict = dict(current_policy)
        elif current_policy is not None:
            policy_dict = current_policy.model_dump()
        else:
            policy_dict = {}

        if account is not None:
            # 管理员直接在媒体服务器后台停用的账号，不能因为切换权限而恢复
            policy_dict["IsDisabled"] = bool(
                policy_dict.get("IsDisabled")
            ) or compute_external_disabled_state(
                is_banned=bool(account.is_banned),
                is_traffic_suspended=bool(account.is_traffic_suspended),
                is_security_locked=account.is_security_locked,
                is_admin_suspended=bool(account.is_admin_suspended),
            )

        # 2. 修改 NSFW 相关字段
        if enable_nsfw:
            # 允许看 NSFW -> 开启 "EnableAllFolders"，清空排除列表
            policy_dict["EnableAllFolders"] = True
            policy_dict["EnabledFolders"] = []
            if server.server_type == ServerType.EMBY:
                policy_dict["ExcludedSubFolders"] = []

            await client.update_policy(media_user_id, policy_dict, is_none=True)
            return

        # 禁止看 NSFW -> 计算允许的库列表 (白名单模式)
        nsfw_ids = split_ids(server.nsfw_library_ids)

        if all_libs is None:
            all_libs = await client.get_libraries() or []

        safe_lib_ids = []
        if server.server_type == ServerType.JELLYFIN:
            safe_lib_ids = [
                lib.ItemId
                for lib in all_libs
                if lib.ItemId and lib.ItemId not in nsfw_ids
            ]
        else:
            safe_lib_ids = [
                lib.Guid for lib in all_libs if lib.Guid and lib.Guid not in nsfw_ids
            ]

        policy_dict["EnableAllFolders"] = False
        policy_dict["EnabledFolders"] = safe_lib_ids

        if server.server_type == ServerType.EMBY:
            # Emby 还需要处理子文件夹排除
            policy_dict["ExcludedSubFolders"] = split_ids(server.nsfw_sub_library_ids)

        await client.update_policy(media_user_id, policy_dict, is_none=True)

    async def toggle_nsfw_policy(self, user_id: int, server_id: int) -> Result:
        """切换用户的 NSFW 策略
        Args:
            user_id (int): 用户的 Telegram ID
        """
        async with get_account_lock(user_id, server_id):
            await self.media_repo.end_clean_read_tx()
            media_user = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            if media_user is None:
                return Result(False, "您尚未注册，请先注册后再设置。")
            if media_user.is_admin_bound:
                return Result(False, ADMIN_BOUND_REJECTION)

            server = await self.server_repo.get_by_id(server_id, fresh=True)
            if not server or not server.is_enabled:
                return Result(False, "该服务器不存在或已停用。")

            client = self.media_clients.get(server_id)
            if not client:
                return Result(False, "服务器连接失败。")

            media_info, _ = await self._fetch_external_user(client, media_user.media_id)
            if media_info is None:
                return Result(False, "操作失败，无法获取您的账户信息，请联系管理员。")

            policy = media_info.Policy
            nsfw_ids = split_ids(server.nsfw_library_ids)
            is_unlocked = bool(
                policy
                and (
                    policy.EnableAllFolders
                    or any(lid in (policy.EnabledFolders or []) for lid in nsfw_ids)
                )
            )
            target_enable_nsfw = not is_unlocked

            # 管理员关闭服务器 NSFW 开关后，成员自助接口不得再授予 NSFW 权限
            if not server.nsfw_enabled and target_enable_nsfw:
                return Result(False, "该服务器当前未开放 NSFW 权限，无法开启。")

            try:
                await self._apply_nsfw_policy(
                    client=client,
                    media_user_id=media_user.media_id,
                    server=server,
                    enable_nsfw=target_enable_nsfw,
                    current_policy=policy,
                    account=media_user,
                )
            except (HTTPError, ValueError) as e:
                logger.error(
                    "切换 NSFW 策略失败: user_id={}, server_id={}, err={}",
                    user_id,
                    server_id,
                    e,
                )
                return Result(False, "操作失败，无法更新媒体服务器权限，请稍后重试。")

            action_text = "开启" if target_enable_nsfw else "关闭"
            return Result(
                True,
                TelegramMessage.render_markdown(
                    t"已 {action_text} 您的 NSFW 权限 (服务器: {server.name})。"
                ),
            )

    def get_pending_nsfw_revokes(self) -> dict[int, set[str]]:
        """返回待重试的 NSFW 撤权映射 (server_id -> set[media_id])；首次调用时读取上次保存的内容。"""
        pending = getattr(self.app.state, "_pending_nsfw_revokes", None)
        if pending is None:
            saved = ConfigRepository.cache.get(
                ConfigRepository.KEY_PENDING_NSFW_REVOKES, "{}"
            )
            pending = {
                int(server_id): set(media_ids)
                for server_id, media_ids in json.loads(saved).items()
            }
            self.app.state._pending_nsfw_revokes = pending
        return pending

    async def _save_pending_nsfw_revokes(self) -> None:
        """保存待重试的撤权，重启后可以继续。"""
        pending = {
            str(server_id): sorted(media_ids)
            for server_id, media_ids in self.get_pending_nsfw_revokes().items()
            if media_ids
        }
        value = json.dumps(pending)
        key = ConfigRepository.KEY_PENDING_NSFW_REVOKES
        if value != ConfigRepository.cache.get(key, "{}"):
            await self.config_repo.set_settings(key, value)

    async def revoke_server_nsfw(
        self, server_id: int, target_media_ids: Sequence[str] | None = None
    ) -> tuple[int, int]:
        """撤销指定服务器上已有媒体账户的 NSFW 授权，未完成的部分保存下来供定时任务重试。

        Args:
            server_id (int): 服务器 ID
            target_media_ids (Sequence[str] | None): 指定需要重试撤权的 media_id 列表；为 None 时扫描全服账户

        Returns:
            tuple[int, int]: (本次确认已撤权数量, 本次撤权失败/待重试数量)
        """
        try:
            return await self._revoke_server_nsfw(server_id, target_media_ids)
        finally:
            await self._save_pending_nsfw_revokes()

    async def _revoke_server_nsfw(
        self, server_id: int, target_media_ids: Sequence[str] | None = None
    ) -> tuple[int, int]:
        """执行撤权；服务器暂不可用或单账户失败时留在待重试队列，不误报为已撤权。"""
        pending = self.get_pending_nsfw_revokes()
        server = await self.server_repo.get_by_id(server_id)
        if not server or server.nsfw_enabled:
            pending.pop(server_id, None)
            return 0, 0

        media_users = await self.media_repo.get_all_by_server_id(server_id)
        owners = {str(mu.media_id): int(mu.id) for mu in media_users}
        media_ids = list(
            owners if target_media_ids is None else dict.fromkeys(target_media_ids)
        )

        if not media_ids:
            pending.pop(server_id, None)
            return 0, 0

        # 先保存再执行，执行到一半时重启也能继续
        pending.setdefault(server_id, set()).update(media_ids)
        await self._save_pending_nsfw_revokes()

        client = self.media_clients.get(server_id)
        if not client:
            logger.warning(
                "服务器 {} 客户端未连接，{} 个账户的 NSFW 撤权已加入待重试队列",
                server_id,
                len(media_ids),
            )
            return 0, len(media_ids)

        try:
            all_libs = await client.get_libraries() or []
        except (HTTPError, ValueError) as e:
            logger.warning(
                "获取服务器 {} 媒体库失败，{} 个账户的 NSFW 撤权已加入待重试队列: {}",
                server_id,
                len(media_ids),
                e,
            )
            return 0, len(media_ids)

        revoked_count = 0
        failed_count = 0
        server_pending = pending.setdefault(server_id, set())

        for media_id in media_ids:
            if await self._revoke_account_nsfw(
                client, server, media_id, owners.get(media_id), all_libs
            ):
                server_pending.discard(media_id)
                revoked_count += 1
            else:
                server_pending.add(media_id)
                failed_count += 1

        if not server_pending:
            pending.pop(server_id, None)

        return revoked_count, failed_count

    async def _revoke_account_nsfw(
        self,
        client: MediaService,
        server: ServerInstance,
        media_id: str,
        user_id: int | None,
        all_libs: Sequence[Any],
    ) -> bool:
        """在账号锁内撤销单个外部账号的 NSFW 权限；外部账号已不存在视为成功。

        Args:
            client: 媒体服务器客户端。
            server: 所属服务器实例。
            media_id: 外部媒体账号 ID。
            user_id: 本地归属用户 ID；本地记录已不存在时为 ``None``。
            all_libs: 预先获取的媒体库列表。
        """
        lock = (
            get_account_lock(user_id, server.id)
            if user_id is not None
            else contextlib.nullcontext()
        )
        async with lock:
            account: MediaUser | None = None
            if user_id is not None:
                # 用提交而非回滚结束读快照，避免使外层仍在使用的 server 对象过期
                await self.media_repo.session.commit()
                account = await self.media_repo.get_by_id(
                    user_id, server.id, fresh=True
                )
                if account is not None and account.is_admin_bound:
                    return True
            try:
                media_info = await client.get_user_info(media_id)
                if not isinstance(media_info, User):
                    raise ValueError("外部账号信息格式异常")
                await self._apply_nsfw_policy(
                    client=client,
                    media_user_id=media_id,
                    server=server,
                    enable_nsfw=False,
                    current_policy=media_info.Policy,
                    all_libs=all_libs,
                    account=account,
                )
            except (HTTPError, ValueError, KeyError, TypeError) as exc:
                if isinstance(exc, HTTPStatusError) and exc.response.status_code == 404:
                    return True
                logger.error(
                    "撤销账户 NSFW 权限失败: server_id={}, media_id={}, err={}",
                    server.id,
                    media_id,
                    exc,
                )
                return False
        return True

    async def sync_server_default_user_policy(self, server_id: int) -> Result:
        """将指定服务器配置的默认 UserPolicy 同步应用至该服全部存量媒体账号

        逐账号拉取外部当前策略并仅覆盖默认模板声明的允许字段，严格保留每个账号既有的
        ``IsDisabled``（过期封禁/超流停用）、``IsAdministrator``、NSFW 媒体库授权及认证器字段。

        Args:
            server_id: 目标媒体服务器实例 ID。

        Returns:
            包含同步结果、汇总文案与 ``total_count`` / ``synced_count`` / ``skipped_count`` /
            ``failed_count`` 明细字典的 ``Result`` 对象。
        """
        server = await self.server_repo.get_by_id(server_id, fresh=True)
        if not server:
            return Result(False, "服务器不存在。", extra_data={"not_found": True})
        if server.server_type not in MEDIA_SERVER_TYPES:
            return Result(False, "仅 Emby/Jellyfin 媒体服务器支持同步 UserPolicy。")
        if not server.is_enabled:
            return Result(False, "该服务器已停用，请先启用后再同步存量用户。")

        # 提前提取只读标量属性，避免后续 end_clean_read_tx() 回滚过期 ORM 对象引发 MissingGreenlet
        server_name = str(server.name)
        server_type = server.server_type

        policy_spec = parse_server_default_user_policy(server.default_user_policy)
        if not policy_spec.enabled:
            return Result(False, "当前服务器未启用默认 UserPolicy 配置，无需同步。")

        try:
            policy_patch = build_default_user_policy_patch(policy_spec, server_type)
        except ValueError as exc:
            return Result(False, f"默认 UserPolicy 配置无效: {exc}")

        client = self.media_clients.get(server_id)
        if not client:
            return Result(False, f"客户端未运行: {server_name}")

        media_users = await self.media_repo.get_all_by_server_id(server_id)
        targets = [int(mu.id) for mu in media_users if not mu.is_admin_bound]
        await self.media_repo.end_clean_read_tx()

        total_count = len(targets)
        if total_count == 0:
            return Result(
                True,
                f"{server_name} 当前暂无存量媒体账号，无需同步。",
                extra_data={
                    "total_count": 0,
                    "synced_count": 0,
                    "skipped_count": 0,
                    "failed_count": 0,
                },
            )

        synced_count = 0
        skipped_count = 0
        failed_count = 0
        error_items: list[str] = []

        for uid in targets:
            async with get_account_lock(uid, server_id):
                await self.media_repo.end_clean_read_tx()
                fresh_mu = await self.media_repo.get_by_id(uid, server_id, fresh=True)
                if fresh_mu is None:
                    skipped_count += 1
                    continue

                try:
                    media_info = await client.get_user_info(fresh_mu.media_id)
                except HTTPStatusError as exc:
                    if exc.response.status_code == 404:
                        skipped_count += 1
                        logger.info(
                            "同步默认 UserPolicy 时外部账号已不存在(404)，已跳过: server_id={}, user_id={}, media_id={}",
                            server_id,
                            uid,
                            fresh_mu.media_id,
                        )
                    else:
                        failed_count += 1
                        error_items.append(
                            f"{fresh_mu.media_name}: HTTP {exc.response.status_code}"
                        )
                        logger.error(
                            "同步默认 UserPolicy 获取外部账户失败: server_id={}, user_id={}, media_id={}, status={}",
                            server_id,
                            uid,
                            fresh_mu.media_id,
                            exc.response.status_code,
                        )
                    continue
                except (HTTPError, ValueError, TypeError) as exc:
                    failed_count += 1
                    error_items.append(f"{fresh_mu.media_name}: {exc}")
                    logger.error(
                        "同步默认 UserPolicy 获取外部账户异常: server_id={}, user_id={}, media_id={}, err={}",
                        server_id,
                        uid,
                        fresh_mu.media_id,
                        exc,
                    )
                    continue

                if not isinstance(media_info, User) or media_info.Policy is None:
                    failed_count += 1
                    error_items.append(f"{fresh_mu.media_name}: 缺少 Policy")
                    logger.warning(
                        "同步默认 UserPolicy 失败，外部账户缺少 Policy: server_id={}, user_id={}, media_id={}",
                        server_id,
                        uid,
                        fresh_mu.media_id,
                    )
                    continue

                merged_policy = merge_user_policy(media_info.Policy, policy_patch)
                try:
                    await client.update_policy(
                        fresh_mu.media_id, merged_policy, is_none=True
                    )
                    synced_count += 1
                except (HTTPError, ValueError, TypeError) as exc:
                    failed_count += 1
                    error_items.append(f"{fresh_mu.media_name}: {exc}")
                    logger.error(
                        "同步默认 UserPolicy 更新外部策略失败: server_id={}, user_id={}, media_id={}, err={}",
                        server_id,
                        uid,
                        fresh_mu.media_id,
                        exc,
                    )

        parts = [f"成功 {synced_count} 个"]
        if skipped_count > 0:
            parts.append(f"跳过 {skipped_count} 个（外部不存在或已清理）")
        if failed_count > 0:
            parts.append(f"失败 {failed_count} 个")
        summary_msg = f"已同步 {server_name} 的默认 UserPolicy 到存量账号（总计 {total_count} 个：{'，'.join(parts)}）。"
        overall_ok = not (synced_count == 0 and failed_count > 0)

        if synced_count + failed_count > 0:
            # 先释放循环读快照再入队，并在只读查询后及时收口，避免内存 SQLite 连接竞争
            await self.media_repo.end_clean_read_tx()
            await self._emit_notification(
                UserPolicySyncSummaryPayload(
                    server_name=server_name,
                    total_count=total_count,
                    updated_count=synced_count,
                    skipped_count=skipped_count,
                    failed_count=failed_count,
                    error_summary="; ".join(error_items[:5]),
                ),
                server_id=server_id,
                source_key=f"policy_sync:{server_id}",
            )
            await self.media_repo.end_clean_read_tx()

        return Result(
            overall_ok,
            summary_msg,
            extra_data={
                "total_count": total_count,
                "synced_count": synced_count,
                "skipped_count": skipped_count,
                "failed_count": failed_count,
            },
        )
