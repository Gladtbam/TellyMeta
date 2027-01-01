"""与媒体服务器核对正在播放的会话。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx2
from loguru import logger

from core.media_utils import (
    get_account_lock,
    media_ids_match,
)
from models.orm import (
    MediaPlaybackSession,
    ServerType,
)

if TYPE_CHECKING:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    from clients.media_service import ActiveSession, MediaService
from services.watch_time.heartbeat import (
    clear_all_emby_heartbeat_jobs,
    get_server_heartbeat_lock,
    remove_emby_heartbeat_job,
)
from services.watch_time.ledger import WatchTimeLedger
from services.watch_time.metering import WatchTimePolicy


class SessionReconciler(WatchTimeLedger):
    """Emby 心跳对账与孤立会话清理。"""

    async def reconcile_emby_server_heartbeat(
        self,
        server_id: int,
        *,
        media_client: MediaService | None,
        scheduler: AsyncIOScheduler | None = None,
        app: Any | None = None,
        commit: bool = False,
    ) -> int:
        """执行一次 Emby 服务器主动会话心跳对账

        规则：
        1. 若全局或服务器播放时长采集已关闭、服务器被禁用或客户端缺失：清理活跃会话状态并移除定时任务（绝不清空历史累计）。
        2. 调用 ``MediaService.get_active_sessions()`` 逐账号加锁并强制刷新快照对账：
           - 仍在线且未暂停：校验合法性后推进 ``[last_effective_at, min(now, last_effective_at + step_cap)]``；
           - 仍在线但已暂停：结算暂停前有效片段后切入暂停态；
           - 会话已从 ``/Sessions`` 消失：若此前非暂停则按 ``min(now, last_effective_at + grace)`` 封顶截断并关闭会话。
        3. 对账结束后在服务器心跳锁内检查是否已无活跃会话，若归零则自动移除心跳任务。

        Args:
            server_id: 目标 Emby 服务器 ID。
            media_client: 对应的 ``MediaService`` 客户端；为 ``None`` 时视为停用。
            scheduler: 可选调度器，用于在无活跃会话或禁用时摘除心跳任务。
            app: 可选 FastAPI 应用实例，用于在提交后发射保活首次达标通知。
            commit: 是否按账号提交数据库事务以配合长耗时网络拉取后的一致性。

        Returns:
            本次心跳对账总共新增入账的秒数。
        """
        target_app = app if app is not None else self.app
        server = await self.repo.reload_server(server_id)
        if (
            server is None
            or not server.is_enabled
            or not server.enable_watch_time
            or server.server_type != ServerType.EMBY
            or not self.config_repo.is_watch_time_enabled()
            or media_client is None
        ):
            await self.deactivate_server_sessions(server_id, commit=commit)
            async with get_server_heartbeat_lock(server_id):
                remove_emby_heartbeat_job(scheduler, server_id)
            return 0

        # 快照请求发出后（含同一时刻）更新过的会话不可用本次快照判定，否则刚开播的会话会被误判为掉线
        snapshot_at = self._now()
        try:
            live_sessions = await media_client.get_active_sessions()
        except httpx2.HTTPError:
            # 客户端已记录原因；心跳很频繁，不再重复写一条
            return 0
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning("Emby 服务器 {} 心跳拉取活跃会话失败: {}", server_id, exc)
            return 0

        now = self._now()
        policy = await self._load_policy(ServerType.EMBY)
        live_by_key = self._index_live_sessions(live_sessions)

        candidates = await self.repo.list_active_session_ids(server_id)
        if commit and self.session.in_transaction():
            await self.session.commit()

        total_added = 0
        pending_emits: list[tuple[int, Any]] = []
        for sess_id, user_id in candidates:
            lock = get_account_lock(user_id, server_id)
            async with lock:
                fresh_server = await self.repo.reload_server(server_id)
                if (
                    fresh_server is None
                    or not fresh_server.is_enabled
                    or not fresh_server.enable_watch_time
                    or not self.config_repo.is_watch_time_enabled()
                ):
                    if commit and self.session.in_transaction():
                        await self.session.commit()
                    break

                db_sess = await self.repo.get_session(sess_id)
                if (
                    db_sess is None
                    or not db_sess.is_active
                    or db_sess.last_event_at >= snapshot_at
                ):
                    if commit and self.session.in_transaction():
                        await self.session.commit()
                    continue

                pre_mu = await self.repo.reload_media_user(db_sess.user_id, server_id)
                prev_cycle_seconds = (
                    int(pre_mu.cycle_watch_time_seconds or 0)
                    if pre_mu is not None
                    else 0
                )
                added = await self._reconcile_single_emby_session(
                    server_id=server_id,
                    db_sess=db_sess,
                    live_by_key=live_by_key,
                    policy=policy,
                    now=now,
                )
                total_added += added
                if (
                    added > 0
                    and pre_mu is not None
                    and commit
                    and target_app is not None
                ):
                    milestone_payload = self._build_milestone_if_crossed(
                        fresh_server,
                        pre_mu,
                        prev_cycle_seconds,
                        global_watch_on=True,
                    )
                    if milestone_payload is not None:
                        pending_emits.append((pre_mu.id, milestone_payload))
                await self.session.flush()
                if commit:
                    await self.session.commit()

        if commit and pending_emits:
            await self._emit_milestone_notifications(target_app, pending_emits)

        # 若服务器此时仍存在关闭前的残余（例如对账途中全局开关被关闭），确保停用
        post_server = await self.repo.reload_server(server_id)
        if (
            post_server is None
            or not post_server.is_enabled
            or not post_server.enable_watch_time
            or not self.config_repo.is_watch_time_enabled()
        ):
            await self.deactivate_server_sessions(server_id, commit=commit)
            async with get_server_heartbeat_lock(server_id):
                remove_emby_heartbeat_job(scheduler, server_id)
            return total_added

        async with get_server_heartbeat_lock(server_id):
            await self._sync_emby_heartbeat(
                server_id,
                app=None,
                scheduler=scheduler,
                heartbeat_interval=policy.heartbeat_interval_seconds,
                allow_add=False,
            )

        return total_added

    async def _reconcile_single_emby_session(
        self,
        *,
        server_id: int,
        db_sess: MediaPlaybackSession,
        live_by_key: dict[str, ActiveSession],
        policy: WatchTimePolicy,
        now: datetime,
    ) -> int:
        """在账号锁内完成单条 Emby 数据库会话与 ``/Sessions`` 快照的对账结算

        Args:
            server_id: Emby 服务器实例 ID。
            db_sess: 加锁后强制刷新的活跃数据库会话快照。
            live_by_key: 远端 ``get_active_sessions()`` 建立的查找索引。
            policy: 当前播放时长策略配置。
            now: 归一化后的当前时间。

        Returns:
            本条会话在本次对账中新增入账的秒数。
        """
        mu = await self.repo.reload_media_user(db_sess.user_id, server_id)
        if mu is None:
            return await self._close_and_settle_grace_capped(
                media_user=None,
                sess=db_sess,
                grace_seconds=policy.grace_seconds,
                daily_cap_seconds=policy.daily_cap_seconds,
                now=now,
            )

        live = self._match_live_session(db_sess, live_by_key)
        if (
            live is not None
            and live.user_id
            and not media_ids_match(mu.media_id, live.user_id)
        ):
            # 共享设备切换为其他账号登录时，不得用新用户的远端会话继续推进或续命旧账号快照
            live = None
        if live is None:
            # 未发 Stop 异常掉线：若先前处于播放中，按 last_effective_at + grace 封顶截断
            return await self._close_and_settle_grace_capped(
                media_user=mu,
                sess=db_sess,
                grace_seconds=policy.grace_seconds,
                daily_cap_seconds=policy.daily_cap_seconds,
                now=now,
            )

        # 若同一客户端会话在心跳间隙切换了条目且未发 Stop，按旧条目结算并重建锚点
        if live.item_id and live.item_id != db_sess.item_id:
            return await self._rollover_session_item(
                server_id=server_id,
                media_user=mu,
                sess=db_sess,
                session_key=db_sess.session_key,
                play_session_id=live.play_session_id or db_sess.play_session_id,
                item_id=live.item_id,
                is_paused=live.is_paused,
                position_ticks=live.position_ticks,
                grace_seconds=policy.grace_seconds,
                daily_cap_seconds=policy.daily_cap_seconds,
                now=now,
            )

        if live.is_paused:
            added = 0
            if not db_sess.is_paused:
                _, added = await self._advance_and_record_step(
                    media_user=mu,
                    sess=db_sess,
                    curr_ticks=live.position_ticks,
                    step_cap_seconds=policy.step_cap_seconds,
                    daily_cap_seconds=policy.daily_cap_seconds,
                    now=now,
                    is_stop=False,
                )
                db_sess.is_paused = True
            if live.position_ticks is not None:
                db_sess.last_position_ticks = live.position_ticks
            db_sess.last_event_at = now
            db_sess.last_effective_at = now
            return added

        # live 处于在播未暂停态
        if db_sess.is_paused:
            # 漏收 unpause 事件时由心跳自动恢复，暂停期不累计
            db_sess.is_paused = False
            db_sess.last_effective_at = now
            db_sess.last_event_at = now
            if live.position_ticks is not None:
                db_sess.last_position_ticks = live.position_ticks
            return 0

        _, added = await self._advance_and_record_step(
            media_user=mu,
            sess=db_sess,
            curr_ticks=live.position_ticks,
            step_cap_seconds=policy.step_cap_seconds,
            daily_cap_seconds=policy.daily_cap_seconds,
            now=now,
            is_stop=False,
        )
        db_sess.last_event_at = now
        if live.play_session_id:
            db_sess.play_session_id = live.play_session_id
        return added

    async def cleanup_orphan_active_sessions(
        self,
        *,
        media_clients: dict[int, MediaService],
        scheduler: AsyncIOScheduler | None = None,
        commit: bool = False,
    ) -> int:
        """兜底巡检并截断异常长期挂起且 ``/Sessions`` 已消失的孤立活跃播放状态

        针对 Jellyfin 末尾观众掉线或 Emby 心跳意外缺失导致的长期挂起会话，
        基于策略自动计算安全陈旧阈值 ``max(grace*2, heartbeat*2, 300)``，
        向媒体服务器核对 ``/Sessions`` 后确认已不存在时按断线宽限封顶结算并关闭快照。

        Args:
            media_clients: 运行期媒体客户端映射。
            scheduler: 可选 APScheduler 实例，用于清理空转的 Emby 心跳任务。
            commit: 是否按账号提交数据库事务。

        Returns:
            本次巡检截断关闭的孤立活跃会话数量。
        """
        if not self.config_repo.is_watch_time_enabled():
            closed = await self.deactivate_server_sessions(None, commit=commit)
            clear_all_emby_heartbeat_jobs(scheduler)
            return closed

        now = self._now()
        policy = await self._load_policy()
        effective_stale = max(
            policy.grace_seconds * 2, policy.heartbeat_interval_seconds * 2, 300
        )
        cutoff = now - timedelta(seconds=effective_stale)

        server_ids = await self.repo.list_active_server_ids()
        if commit and self.session.in_transaction():
            await self.session.commit()

        total_closed = 0
        for sid in server_ids:
            total_closed += await self._cleanup_server_orphan_sessions(
                server_id=int(sid),
                media_clients=media_clients,
                scheduler=scheduler,
                policy=policy,
                cutoff=cutoff,
                now=now,
                commit=commit,
            )
        return total_closed

    async def _cleanup_server_orphan_sessions(
        self,
        *,
        server_id: int,
        media_clients: dict[int, MediaService],
        scheduler: AsyncIOScheduler | None,
        policy: WatchTimePolicy,
        cutoff: datetime,
        now: datetime,
        commit: bool,
    ) -> int:
        """巡检单台服务器的陈旧活跃会话，确认 ``/Sessions`` 已消失后按宽限截断关闭。

        副作用：若服务器已停用或关闭时长统计，则关闭其所有遗留活跃会话并摘除 Emby 心跳任务；
        否则向媒体服务器拉取活跃会话，在单账号锁内封顶结算并关闭已失联会话，再按需回收空闲心跳任务。

        Args:
            server_id: 目标媒体服务器实例 ID。
            media_clients: 运行期 ``MediaService`` 客户端映射。
            scheduler: 可选 APScheduler 实例，用于在无活跃会话时移除 Emby 心跳任务。
            policy: 当前生效的观看时长采集策略配置。
            cutoff: 陈旧会话判定截止时间戳（早于此时间无事件的活跃会话触发查核）。
            now: 当前统一基准时间。
            commit: 是否按账号/阶段提交数据库事务。

        Returns:
            本台服务器本次巡检截断关闭的活跃会话数量。
        """
        server = await self.repo.reload_server(server_id)
        if server is None or not server.is_enabled or not server.enable_watch_time:
            closed = await self.deactivate_server_sessions(server_id, commit=commit)
            async with get_server_heartbeat_lock(server_id):
                remove_emby_heartbeat_job(scheduler, server_id)
            return closed

        candidates = await self.repo.list_active_session_ids(
            server_id, last_event_before=cutoff
        )
        if not candidates:
            return 0

        media_client = media_clients.get(server_id)
        if media_client is None:
            logger.warning("孤立播放会话巡检跳过，服务器 {} 客户端未连接", server_id)
            return 0

        try:
            live_sessions = await media_client.get_active_sessions()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning(
                "孤立播放会话巡检拉取服务器 {} /Sessions 失败: {}", server_id, exc
            )
            return 0

        live_by_key = self._index_live_sessions(live_sessions)
        if commit and self.session.in_transaction():
            await self.session.commit()

        closed_count = await self._settle_and_close_session_candidates(
            server_id=server_id,
            candidates=candidates,
            cutoff=cutoff,
            policy=policy,
            now=now,
            commit=commit,
            live_by_key=live_by_key,
        )

        if server.server_type == ServerType.EMBY:
            async with get_server_heartbeat_lock(server_id):
                await self._sync_emby_heartbeat(
                    server_id,
                    app=None,
                    scheduler=scheduler,
                    heartbeat_interval=policy.heartbeat_interval_seconds,
                    allow_add=False,
                )
        return closed_count
