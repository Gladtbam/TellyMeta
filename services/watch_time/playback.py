"""处理播放通知。"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from core.media_utils import (
    get_account_lock,
)
from models.orm import (
    MediaPlaybackSession,
    MediaUser,
    ServerInstance,
    ServerType,
)

if TYPE_CHECKING:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from fastapi import FastAPI

from services.watch_time.events import NormalizedPlaybackEvent, PlaybackAction
from services.watch_time.heartbeat import get_server_heartbeat_lock
from services.watch_time.ledger import WatchTimeLedger
from services.watch_time.metering import (
    StepValidity,
    WatchTimePolicy,
    classify_step_validity,
)


class PlaybackEvents(WatchTimeLedger):
    """按播放、暂停、进度与停止事件推进会话。"""

    async def process_playback_event(
        self,
        server: ServerInstance,
        event: NormalizedPlaybackEvent,
        *,
        app: FastAPI | None = None,
        scheduler: AsyncIOScheduler | None = None,
        commit: bool = False,
    ) -> int:
        """处理单个标准化的播放事件并返回本次新增入账秒数

        Args:
            server: 触发 Webhook 的服务器 ORM 实例。
            event: 标准化的播放事件。
            app: 可选 FastAPI 实例，用于按需注册 Emby 心跳。
            scheduler: 可选调度器实例；缺省时尝试从 ``app.state.scheduler`` 获取。
            commit: 是否在账号互斥锁作用域内提交数据库事务（生产路由应设为 ``True`` 以防并发快照滞后）。

        Returns:
            本次事件有效推进并入账的秒数；未采集或被判定无效则返回 ``0``。
        """
        server_id = server.id
        if not server.is_enabled or not server.enable_watch_time:
            return 0
        if not await self.config_repo.is_watch_time_enabled():
            return 0

        media_user = await self.repo.find_media_user(server_id, event.media_user_id)
        if media_user is None:
            return 0
        user_id = media_user.id

        now = self._now()
        policy = await self._load_policy(server.server_type)
        if commit:
            if self.session.in_transaction():
                await self.session.commit()
        else:
            await self.session.flush()

        target_app = app if app is not None else self.app
        if server.server_type == ServerType.JELLYFIN:
            await self._cleanup_stale_jellyfin_sessions(
                server_id,
                event.session_key,
                policy,
                now,
                commit=commit,
                app=target_app,
            )

        pending_milestone: tuple[int, Any] | None = None
        lock = get_account_lock(user_id, server_id)
        async with lock:
            fresh_server = await self.repo.reload_server(server_id)
            if (
                fresh_server is None
                or not fresh_server.is_enabled
                or not fresh_server.enable_watch_time
                or not await self.config_repo.is_watch_time_enabled()
            ):
                if commit and self.session.in_transaction():
                    await self.session.commit()
                return 0

            fresh_mu = await self.repo.reload_media_user(user_id, server_id)
            if fresh_mu is None:
                if commit and self.session.in_transaction():
                    await self.session.commit()
                return 0

            prev_cycle_seconds = int(fresh_mu.cycle_watch_time_seconds or 0)
            sess = await self.repo.find_session(server_id, event.session_key)
            added_seconds = await self._apply_event_to_session(
                server_id=server_id,
                media_user=fresh_mu,
                sess=sess,
                event=event,
                policy=policy,
                now=now,
            )
            if added_seconds > 0 and commit and target_app is not None:
                milestone_payload = self._build_milestone_if_crossed(
                    fresh_server,
                    fresh_mu,
                    prev_cycle_seconds,
                    global_watch_on=True,
                )
                if milestone_payload is not None:
                    pending_milestone = (user_id, milestone_payload)
            await self.session.flush()
            if commit:
                await self.session.commit()

            # Emby 服务器按需启停单例心跳：务必在数据落盘后加心跳锁再检测并同步任务
            if fresh_server.server_type == ServerType.EMBY:
                async with get_server_heartbeat_lock(server_id):
                    await self._sync_emby_heartbeat(
                        server_id,
                        app=target_app,
                        scheduler=scheduler,
                        heartbeat_interval=policy.heartbeat_interval_seconds,
                        allow_add=True,
                    )

        if commit and pending_milestone is not None:
            await self._emit_milestone_notifications(target_app, [pending_milestone])
        return added_seconds

    async def _cleanup_stale_jellyfin_sessions(
        self,
        server_id: int,
        exclude_session_key: str,
        policy: WatchTimePolicy,
        now: datetime,
        *,
        commit: bool = False,
        app: Any | None = None,
    ) -> None:
        """在 Jellyfin Webhook 到来时逐账号加锁清理其他已超时失联的在播会话

        Note:
            必须在未持有任何账号锁时调用；每条候选会话会按自身 ``(user_id, server_id)``
            获取独立账号锁并强制刷新状态后再结算，从而避免跨账号锁冲突或重复入账。

        Args:
            server_id: Jellyfin 服务器实例 ID。
            exclude_session_key: 当前正在处理事件的会话键，排除以免误杀。
            policy: 当前播放时长策略配置。
            now: 归一化后的当前时间。
            commit: 是否在每条陈旧会话清理完毕后立即提交事务以缩小锁边界。
            app: 可选 FastAPI 应用实例，用于发射保活首次达标通知。
        """
        cutoff = now - timedelta(seconds=policy.grace_seconds)
        # 仅清理其他处于播放中却长期失去心跳的会话；排除当前上报会话且不误杀短时暂停会话
        candidates = await self.repo.list_active_session_ids(
            server_id, last_event_before=cutoff, playing_except_key=exclude_session_key
        )
        if commit and self.session.in_transaction():
            await self.session.commit()

        await self._settle_and_close_session_candidates(
            server_id=server_id,
            candidates=candidates,
            cutoff=cutoff,
            policy=policy,
            now=now,
            commit=commit,
            exclude_session_key=exclude_session_key,
            skip_paused=True,
            app=app,
        )

    async def _apply_event_to_session(
        self,
        *,
        server_id: int,
        media_user: MediaUser,
        sess: MediaPlaybackSession | None,
        event: NormalizedPlaybackEvent,
        policy: WatchTimePolicy,
        now: datetime,
    ) -> int:
        """在持锁上下文中按标准动作类型分发并执行会话状态迁移"""
        if event.action == PlaybackAction.START:
            return await self._handle_start_event(
                server_id=server_id,
                media_user=media_user,
                sess=sess,
                event=event,
                policy=policy,
                now=now,
            )
        if event.action == PlaybackAction.PAUSE:
            return await self._handle_pause_event(
                media_user=media_user,
                sess=sess,
                event=event,
                policy=policy,
                now=now,
            )
        if event.action == PlaybackAction.UNPAUSE:
            return await self._handle_unpause_event(
                server_id=server_id,
                media_user=media_user,
                sess=sess,
                event=event,
                policy=policy,
                now=now,
            )
        if event.action == PlaybackAction.PROGRESS:
            return await self._handle_progress_event(
                server_id=server_id,
                media_user=media_user,
                sess=sess,
                event=event,
                policy=policy,
                now=now,
            )
        if event.action == PlaybackAction.STOP:
            return await self._handle_stop_event(
                media_user=media_user,
                sess=sess,
                event=event,
                policy=policy,
                now=now,
            )
        return 0

    async def _handle_start_event(
        self,
        *,
        server_id: int,
        media_user: MediaUser,
        sess: MediaPlaybackSession | None,
        event: NormalizedPlaybackEvent,
        policy: WatchTimePolicy,
        now: datetime,
    ) -> int:
        """处理 ``START`` 事件，同一客户端未发 Stop 直接切集时先按宽限结算旧条目尾段"""
        return await self._rollover_session_item(
            server_id=server_id,
            media_user=media_user,
            sess=sess,
            session_key=event.session_key,
            play_session_id=event.play_session_id,
            item_id=event.item_id,
            is_paused=event.is_paused,
            position_ticks=event.position_ticks,
            grace_seconds=policy.grace_seconds,
            daily_cap_seconds=policy.daily_cap_seconds,
            now=now,
        )

    async def _handle_pause_event(
        self,
        *,
        media_user: MediaUser,
        sess: MediaPlaybackSession | None,
        event: NormalizedPlaybackEvent,
        policy: WatchTimePolicy,
        now: datetime,
    ) -> int:
        """处理 ``PAUSE`` 事件，结算暂停前有效片段并将快照切换为暂停态"""
        if (
            sess is None
            or not sess.is_active
            or sess.user_id != media_user.id
            or sess.item_id != event.item_id
        ):
            return 0
        added = 0
        if not sess.is_paused:
            _, added = await self._advance_and_record_step(
                media_user=media_user,
                sess=sess,
                curr_ticks=event.position_ticks,
                step_cap_seconds=policy.step_cap_seconds,
                daily_cap_seconds=policy.daily_cap_seconds,
                now=now,
                is_stop=False,
            )
        sess.is_paused = True
        sess.play_session_id = event.play_session_id or sess.play_session_id
        if event.position_ticks is not None:
            sess.last_position_ticks = event.position_ticks
        sess.last_event_at = now
        sess.last_effective_at = now
        return added

    async def _handle_unpause_event(
        self,
        *,
        server_id: int,
        media_user: MediaUser,
        sess: MediaPlaybackSession | None,
        event: NormalizedPlaybackEvent,
        policy: WatchTimePolicy,
        now: datetime,
    ) -> int:
        """处理 ``UNPAUSE`` 事件，支持重启/漏收 Start 场景重建、切集结算与抖动过滤"""
        if sess is None or not sess.is_active or sess.user_id != media_user.id:
            # 若服务重启、漏收 Start 或同设备切换账号后首次收到 Unpause，重建当前账号活跃快照避免跨账号串账
            self._init_or_reactivate_session(
                server_id=server_id,
                user_id=media_user.id,
                sess=sess,
                session_key=event.session_key,
                play_session_id=event.play_session_id,
                item_id=event.item_id,
                is_paused=False,
                position_ticks=event.position_ticks,
                now=now,
            )
            return 0
        if sess.item_id != event.item_id:
            return await self._rollover_session_item(
                server_id=server_id,
                media_user=media_user,
                sess=sess,
                session_key=event.session_key,
                play_session_id=event.play_session_id,
                item_id=event.item_id,
                is_paused=False,
                position_ticks=event.position_ticks,
                grace_seconds=policy.grace_seconds,
                daily_cap_seconds=policy.daily_cap_seconds,
                now=now,
            )
        if sess.is_paused:
            # 从暂停恢复播放：暂停区间绝对不计入有效时长
            sess.is_paused = False
            sess.play_session_id = event.play_session_id or sess.play_session_id
            if event.position_ticks is not None:
                sess.last_position_ticks = event.position_ticks
            sess.last_event_at = now
            sess.last_effective_at = now
            return 0

        # 已在播放态时收到冗余 unpause（常见于 Android 客户端拖动进度条 Seek 或事件抖动）
        wall_dt = (now - sess.last_effective_at).total_seconds()
        validity = classify_step_validity(
            sess.last_position_ticks,
            event.position_ticks,
            wall_dt,
            is_stop=False,
        )
        sess.last_event_at = now
        sess.play_session_id = event.play_session_id or sess.play_session_id
        if validity == StepValidity.INVALID:
            # 若属于 Seek 跳变，重置锚点避免后续合并成虚高正常时长
            if event.position_ticks is not None:
                sess.last_position_ticks = event.position_ticks
            sess.last_effective_at = now
        return 0

    async def _handle_progress_event(
        self,
        *,
        server_id: int,
        media_user: MediaUser,
        sess: MediaPlaybackSession | None,
        event: NormalizedPlaybackEvent,
        policy: WatchTimePolicy,
        now: datetime,
    ) -> int:
        """处理 ``PROGRESS`` 事件，兼顾漏 Start 重建、同会话切集结算与卡顿等待"""
        if sess is None or not sess.is_active or sess.user_id != media_user.id:
            # 若共享设备切换为其他账号直接上报 Progress，必须重新绑定为新账号起点，禁止继承旧账号锚点
            self._init_or_reactivate_session(
                server_id=server_id,
                user_id=media_user.id,
                sess=sess,
                session_key=event.session_key,
                play_session_id=event.play_session_id,
                item_id=event.item_id,
                is_paused=event.is_paused,
                position_ticks=event.position_ticks,
                now=now,
            )
            return 0
        if sess.item_id != event.item_id:
            return await self._rollover_session_item(
                server_id=server_id,
                media_user=media_user,
                sess=sess,
                session_key=event.session_key,
                play_session_id=event.play_session_id,
                item_id=event.item_id,
                is_paused=event.is_paused,
                position_ticks=event.position_ticks,
                grace_seconds=policy.grace_seconds,
                daily_cap_seconds=policy.daily_cap_seconds,
                now=now,
            )
        if sess.is_paused:
            if not event.is_paused:
                sess.is_paused = False
                sess.last_effective_at = now
            if event.position_ticks is not None:
                sess.last_position_ticks = event.position_ticks
            sess.play_session_id = event.play_session_id or sess.play_session_id
            sess.last_event_at = now
            return 0

        _, added = await self._advance_and_record_step(
            media_user=media_user,
            sess=sess,
            curr_ticks=event.position_ticks,
            step_cap_seconds=policy.step_cap_seconds,
            daily_cap_seconds=policy.daily_cap_seconds,
            now=now,
            is_stop=False,
        )
        sess.last_event_at = now
        sess.play_session_id = event.play_session_id or sess.play_session_id
        if event.is_paused:
            sess.is_paused = True
        return added

    async def _handle_stop_event(
        self,
        *,
        media_user: MediaUser,
        sess: MediaPlaybackSession | None,
        event: NormalizedPlaybackEvent,
        policy: WatchTimePolicy,
        now: datetime,
    ) -> int:
        """处理 ``STOP`` 事件，结算最终有效步长并幂等关闭当前匹配条目会话"""
        if (
            sess is None
            or not sess.is_active
            or sess.user_id != media_user.id
            or sess.item_id != event.item_id
        ):
            return 0
        added = 0
        if not sess.is_paused:
            _, added = await self._advance_and_record_step(
                media_user=media_user,
                sess=sess,
                curr_ticks=event.position_ticks,
                step_cap_seconds=policy.step_cap_seconds,
                daily_cap_seconds=policy.daily_cap_seconds,
                now=now,
                is_stop=True,
            )
        sess.is_active = False
        sess.is_paused = False
        sess.ended_at = now
        sess.last_event_at = now
        sess.last_effective_at = now
        if event.position_ticks is not None:
            sess.last_position_ticks = event.position_ticks
        return added
