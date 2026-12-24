"""把有效播放时段记入账号，并结算会话。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from sqlalchemy.ext.asyncio import AsyncSession

from core.economy_policy import is_watch_time_renewal_open
from core.media_utils import (
    clean_str as _clean_str,
)
from core.media_utils import (
    get_account_lock,
    media_ids_match,
)
from core.time_utils import utc_now
from models.orm import (
    MediaPlaybackSession,
    MediaUser,
    MediaWatchDaily,
    MediaWatchInterval,
    ServerInstance,
    ServerType,
)
from repositories.config_repo import ConfigRepository
from services.notification_renderer import (
    EffectiveEconomyContext,
    WatchTimeRenewalEligiblePayload,
)
from services.notification_service import emit_notification_safely

if TYPE_CHECKING:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from fastapi import FastAPI

    from clients.media_service import ActiveSession
from repositories.watch_time_repo import WatchTimeRepository
from services.watch_time.events import (
    fit_session_key,
)
from services.watch_time.heartbeat import (
    ensure_emby_heartbeat_job,
    remove_emby_heartbeat_job,
)
from services.watch_time.metering import (
    StepValidity,
    WatchTimePolicy,
    classify_step_validity,
    normalize_dt,
    split_by_calendar_day,
    subtract_intervals,
)

_INTERVAL_RETENTION_DAYS = 2


class WatchTimeLedger:
    """事件处理与会话核对共用的入账与结算；调用方须持有账号锁。"""

    def __init__(
        self,
        session: AsyncSession,
        *,
        clock: Callable[[], datetime] | None = None,
        app: Any | None = None,
    ) -> None:
        """初始化服务实例

        Args:
            session: 异步 SQLAlchemy 会话。
            clock: 可选时间注入函数，供单元测试控制确定性时间流逝。
            app: 可选 FastAPI 应用实例，用于在突破保活门槛时发射统一通知。
        """
        self.session = session
        self._clock_fn = clock or utc_now
        self.app = app
        self.config_repo = ConfigRepository(session)
        self.repo = WatchTimeRepository(session)

    def _now(self) -> datetime:
        """读取归一化后的当前配置时区时间"""
        return normalize_dt(self._clock_fn())

    async def _load_policy(self, server_type: str | None = None) -> WatchTimePolicy:
        """加载并封装当前播放时长采集与 Emby 心跳策略配置

        Emby 依赖主动心跳推进，两次推进可能相隔一整个心跳周期，因此单步上限取宽限窗口与
        「心跳周期 + 15 秒」的较大值；其余服务器由客户端持续上报进度，单步上限即宽限窗口。

        Args:
            server_type: 目标媒体服务器类型。
        """
        wt_cfg = await self.config_repo.get_watch_time_config()
        grace = wt_cfg["watch_time_disconnect_grace_seconds"]
        interval = wt_cfg["watch_time_heartbeat_interval_seconds"]
        return WatchTimePolicy(
            daily_cap_seconds=wt_cfg["watch_time_daily_cap_seconds"],
            grace_seconds=grace,
            heartbeat_interval_seconds=interval,
            step_cap_seconds=(
                max(grace, interval + 15) if server_type == ServerType.EMBY else grace
            ),
        )

    def _build_milestone_if_crossed(
        self,
        server: ServerInstance | None,
        media_user: MediaUser | None,
        prev_cycle_seconds: int,
        *,
        global_watch_on: bool,
    ) -> Any | None:
        """在持锁事务提交前检测是否同周期首次突破保活门槛并置位幂等标记。

        Args:
            server: 所属服务器 ORM 实例。
            media_user: 更新后的媒体账号 ORM 实例。
            prev_cycle_seconds: 本次结算前账号当期累计播放秒数。
            global_watch_on: 全局播放时长开关状态。

        Returns:
            首次突破门槛时置位 ``watch_time_milestone_notified=True`` 并返回
            ``WatchTimeRenewalEligiblePayload``；否则返回 ``None``。
        """
        if (
            server is None
            or media_user is None
            or media_user.is_banned
            or media_user.watch_time_milestone_notified
            or not is_watch_time_renewal_open(global_watch_on, server)
        ):
            return None

        threshold = max(0, int(server.watch_time_renewal_threshold_seconds or 0))
        curr = max(0, int(media_user.cycle_watch_time_seconds or 0))
        if threshold <= 0 or not (prev_cycle_seconds < threshold <= curr):
            return None

        media_user.watch_time_milestone_notified = True
        return WatchTimeRenewalEligiblePayload(
            server_name=server.name,
            media_name=media_user.media_name,
            watched_seconds=curr,
            threshold_seconds=threshold,
            expires_at=media_user.expires_at,
            auto_renew_enabled=bool(media_user.auto_renew),
            economy=EffectiveEconomyContext.from_cache(server),
        )

    async def _emit_milestone_notifications(
        self,
        app: Any | None,
        pending: Sequence[tuple[int, Any]],
    ) -> None:
        """在事务提交并离开账号锁后发射时长保活首次达标祝贺通知。"""
        if app is None or not pending:
            return

        for user_id, payload in pending:
            await emit_notification_safely(
                app, payload, user_id=user_id, session=self.session
            )

    async def _merge_and_prune_intervals(
        self,
        user_id: int,
        server_id: int,
        existing_rows: list[MediaWatchInterval],
        new_span: tuple[datetime, datetime],
        now: datetime,
    ) -> None:
        """合并新增有效时间段至既有区间集合，并清理保留天数之前的历史记录

        Args:
            user_id: Telegram 用户 ID。
            server_id: 媒体服务器 ID。
            existing_rows: 当前数据库中的区间记录列表。
            new_span: 新产生待合并的时间段 ``(start, end)``。
            now: 归一化后的当前时间。
        """
        new_start, new_end = new_span
        cutoff = now - timedelta(days=_INTERVAL_RETENTION_DAYS)

        overlapping: list[MediaWatchInterval] = []
        merged_start, merged_end = new_start, new_end
        for row in existing_rows:
            if row.end_at < cutoff and row.end_at < new_start:
                await self.session.delete(row)
                continue
            if row.start_at <= merged_end and row.end_at >= merged_start:
                overlapping.append(row)
                merged_start = min(merged_start, row.start_at)
                merged_end = max(merged_end, row.end_at)

        if overlapping:
            keeper = overlapping[0]
            keeper.start_at = merged_start
            keeper.end_at = merged_end
            for duplicate in overlapping[1:]:
                await self.session.delete(duplicate)
        else:
            self.session.add(
                MediaWatchInterval(
                    user_id=user_id,
                    server_id=server_id,
                    start_at=merged_start,
                    end_at=merged_end,
                )
            )

    async def _record_effective_interval(
        self,
        media_user: MediaUser,
        raw_start: datetime,
        raw_end: datetime,
        daily_cap_seconds: int,
        now: datetime,
    ) -> int:
        """将有效播放时段按时间轴并集去重、跨零点拆日、受日上限封顶并持久化入账

        副作用：更新 ``media_user`` 周期/总播放秒数与亚秒余数，写入 ``MediaWatchInterval``
        与 ``MediaWatchDaily``；严格遵守 ADR-0001，绝不改动用户积分。

        Args:
            media_user: 目标媒体账号 ORM 实例（调用方需已持有账号互斥锁）。
            raw_start: 原始播放步长起点。
            raw_end: 原始播放步长终点。
            daily_cap_seconds: 每日允许计入的最高秒数（0 表示不设上限）。
            now: 归一化后的当前时间。

        Returns:
            本次成功新增并计入账号的整数秒数。
        """
        if raw_start >= raw_end:
            return 0

        existing_rows = await self.repo.list_intervals(
            media_user.id, media_user.server_id
        )
        uncovered = subtract_intervals(
            (raw_start, raw_end),
            [(r.start_at, r.end_at) for r in existing_rows],
        )
        if not uncovered:
            return 0

        await self._merge_and_prune_intervals(
            media_user.id,
            media_user.server_id,
            existing_rows,
            (raw_start, raw_end),
            now,
        )

        # 逐日加载/更新日统计缓存，避免同一事务内重复查询同一日期行
        daily_cache: dict[date, MediaWatchDaily] = {}
        added_seconds = 0

        for piece_start, piece_end in uncovered:
            for watch_day, seg_start, seg_end in split_by_calendar_day(
                piece_start, piece_end
            ):
                seg_ms = max(0, round((seg_end - seg_start).total_seconds() * 1000))
                if seg_ms <= 0:
                    continue

                daily_row = daily_cache.get(watch_day)
                if daily_row is None:
                    daily_row = await self.repo.get_daily(
                        media_user.id, media_user.server_id, watch_day
                    )
                    if daily_row is None:
                        daily_row = MediaWatchDaily(
                            user_id=media_user.id,
                            server_id=media_user.server_id,
                            watch_date=watch_day,
                            watch_seconds=0,
                            updated_at=now,
                        )
                        self.session.add(daily_row)
                    daily_cache[watch_day] = daily_row

                total_ms = media_user.watch_time_remainder_ms + seg_ms
                whole_secs = total_ms // 1000
                rem_ms = total_ms % 1000

                if daily_cap_seconds > 0:
                    remaining_cap = max(0, daily_cap_seconds - daily_row.watch_seconds)
                    if whole_secs >= remaining_cap:
                        grant_secs = remaining_cap
                        # 当日配额耗尽后丢弃超出部分亚秒余数，杜绝跨天溢出绕过上限
                        rem_ms = 0
                    else:
                        grant_secs = whole_secs
                else:
                    grant_secs = whole_secs

                media_user.watch_time_remainder_ms = rem_ms
                if grant_secs > 0:
                    daily_row.watch_seconds += grant_secs
                    daily_row.updated_at = now
                    media_user.cycle_watch_time_seconds += grant_secs
                    media_user.total_watch_time_seconds += grant_secs
                    added_seconds += grant_secs

        return added_seconds

    def _init_or_reactivate_session(
        self,
        *,
        server_id: int,
        user_id: int,
        sess: MediaPlaybackSession | None,
        session_key: str,
        play_session_id: str | None,
        item_id: str,
        is_paused: bool,
        position_ticks: int | None,
        now: datetime,
    ) -> MediaPlaybackSession:
        """新建或重新激活播放会话快照并重置有效时长锚点

        Args:
            server_id: 媒体服务器 ID。
            user_id: Telegram 用户 ID。
            sess: 已有历史会话行（可能已停用或为 ``None``）。
            session_key: 客户端稳定会话键。
            play_session_id: 本次关联的单次流 ID。
            item_id: 当前播放媒体条目 ID。
            is_paused: 初始是否处于暂停态。
            position_ticks: 当前播放进度（100ns tick）。
            now: 归一化后的当前时间。

        Returns:
            已加入会话追踪或就地更新后的 ``MediaPlaybackSession`` 实例。
        """
        if sess is None:
            sess = MediaPlaybackSession(
                user_id=user_id,
                server_id=server_id,
                session_key=session_key,
                play_session_id=play_session_id,
                item_id=item_id,
                is_active=True,
                is_paused=is_paused,
                last_position_ticks=position_ticks,
                last_event_at=now,
                last_effective_at=now,
                ended_at=None,
            )
            self.session.add(sess)
            return sess

        sess.user_id = user_id
        sess.play_session_id = play_session_id or sess.play_session_id
        sess.item_id = item_id
        sess.is_active = True
        sess.is_paused = is_paused
        sess.last_position_ticks = position_ticks
        sess.last_event_at = now
        sess.last_effective_at = now
        sess.ended_at = None
        return sess

    async def _rollover_session_item(
        self,
        *,
        server_id: int,
        media_user: MediaUser,
        sess: MediaPlaybackSession | None,
        session_key: str,
        play_session_id: str | None,
        item_id: str,
        is_paused: bool,
        position_ticks: int | None,
        grace_seconds: int,
        daily_cap_seconds: int,
        now: datetime,
    ) -> int:
        """同一会话切换媒体条目时按宽限结算旧条目尾段并重建新条目锚点

        Args:
            server_id: 媒体服务器 ID。
            media_user: 当前会话所属媒体账号实例。
            sess: 原活跃或待新建会话快照。
            session_key: 客户端稳定会话键。
            play_session_id: 新条目关联流 ID。
            item_id: 新播放媒体条目 ID。
            is_paused: 新条目初始暂停状态。
            position_ticks: 新条目当前位置（100ns tick）。
            grace_seconds: 未发 Stop 直接切集时的尾段封顶宽限秒数。
            daily_cap_seconds: 单日有效播放时长上限秒数。
            now: 归一化后的当前时间。

        Returns:
            旧条目尾段按宽限封顶实际补记的秒数。
        """
        added = 0
        if (
            sess is not None
            and sess.is_active
            and sess.item_id != item_id
            and not sess.is_paused
            and sess.user_id == media_user.id
        ):
            capped_end = min(
                now, sess.last_effective_at + timedelta(seconds=grace_seconds)
            )
            added = await self._record_effective_interval(
                media_user,
                sess.last_effective_at,
                capped_end,
                daily_cap_seconds,
                now,
            )

        self._init_or_reactivate_session(
            server_id=server_id,
            user_id=media_user.id,
            sess=sess,
            session_key=session_key,
            play_session_id=play_session_id,
            item_id=item_id,
            is_paused=is_paused,
            position_ticks=position_ticks,
            now=now,
        )
        return added

    async def _advance_and_record_step(
        self,
        *,
        media_user: MediaUser,
        sess: MediaPlaybackSession,
        curr_ticks: int | None,
        step_cap_seconds: int,
        daily_cap_seconds: int,
        now: datetime,
        is_stop: bool = False,
    ) -> tuple[StepValidity, int]:
        """校验单步播放推进合法性，并在有效时入账、异常时重置锚点

        Note:
            当判定为 ``StepValidity.WAIT_BUFFER`` 时，有意保留 ``sess.last_effective_at``
            与 ``sess.last_position_ticks`` 不变，使后续正常恢复或持续卡顿能够依据原始锚点累计判断。

        Args:
            media_user: 当前会话所属媒体账号实例。
            sess: 待推进的活跃会话快照。
            curr_ticks: 本次观测到的播放位置（100ns tick）。
            step_cap_seconds: 单步推进最大封顶秒数。
            daily_cap_seconds: 每日播放上限秒数。
            now: 归一化后的当前时间。
            is_stop: 是否为停播动作触发的最终步长校验。

        Returns:
            二元组 ``(步长判定枚举, 新增有效入账秒数)``。
        """
        wall_dt = (now - sess.last_effective_at).total_seconds()
        validity = classify_step_validity(
            sess.last_position_ticks,
            curr_ticks,
            wall_dt,
            is_stop=is_stop,
        )
        added = 0
        if validity == StepValidity.VALID:
            step_end = min(
                now, sess.last_effective_at + timedelta(seconds=step_cap_seconds)
            )
            added = await self._record_effective_interval(
                media_user,
                sess.last_effective_at,
                step_end,
                daily_cap_seconds,
                now,
            )
            sess.last_effective_at = now
            if curr_ticks is not None:
                sess.last_position_ticks = curr_ticks
        elif validity == StepValidity.INVALID:
            sess.last_effective_at = now
            if curr_ticks is not None:
                sess.last_position_ticks = curr_ticks
        return validity, added

    async def _close_and_settle_grace_capped(
        self,
        *,
        media_user: MediaUser | None,
        sess: MediaPlaybackSession,
        grace_seconds: int,
        daily_cap_seconds: int,
        now: datetime,
    ) -> int:
        """按断线宽限上限结算异常失联或超时的活跃会话并关闭快照

        Args:
            media_user: 对应的媒体账号实例；若为空则仅关闭快照不入账。
            sess: 待清理关闭的播放会话快照。
            grace_seconds: 允许从最后有效锚点往后补记的最大宽限秒数。
            daily_cap_seconds: 单日有效时长上限秒数。
            now: 归一化后的当前时间。

        Returns:
            本次按宽限封顶实际补记入账的秒数。
        """
        added = 0
        if media_user is not None and sess.is_active and not sess.is_paused:
            capped_end = min(
                now, sess.last_effective_at + timedelta(seconds=grace_seconds)
            )
            added = await self._record_effective_interval(
                media_user,
                sess.last_effective_at,
                capped_end,
                daily_cap_seconds,
                now,
            )
        sess.is_active = False
        sess.is_paused = False
        sess.ended_at = now
        sess.last_event_at = now
        sess.last_effective_at = now
        return added

    @staticmethod
    def _index_live_sessions(
        sessions: list[ActiveSession],
    ) -> dict[str, ActiveSession]:
        """构建按 ``session_id``、``play_session_id`` 与 ``device_id`` 索引的映射"""
        indexed: dict[str, ActiveSession] = {}
        for item in sessions:
            for key in (item.session_id, item.play_session_id, item.device_id):
                cleaned = _clean_str(key)
                if cleaned:
                    indexed.setdefault(fit_session_key(cleaned), item)
        return indexed

    @staticmethod
    def _match_live_session(
        db_sess: MediaPlaybackSession,
        live_by_key: dict[str, ActiveSession],
    ) -> ActiveSession | None:
        """匹配数据库快照对应的远端活跃会话对象"""
        for key in (db_sess.session_key, db_sess.play_session_id):
            if key and key in live_by_key:
                return live_by_key[key]
        return None

    async def _settle_and_close_session_candidates(
        self,
        *,
        server_id: int,
        candidates: Sequence[tuple[int, int]],
        cutoff: datetime,
        policy: WatchTimePolicy,
        now: datetime,
        commit: bool,
        exclude_session_key: str | None = None,
        skip_paused: bool = False,
        live_by_key: dict[str, ActiveSession] | None = None,
        app: Any | None = None,
    ) -> int:
        """逐账号加锁刷新候选活跃会话，跳过未超时或同账号在线会话并按宽限封顶结算关闭

        Args:
            server_id: 媒体服务器实例 ID。
            candidates: 预查询的 ``(session_row_id, user_id)`` 候选列表。
            cutoff: 陈旧会话判定截止时间戳。
            policy: 当前播放时长策略配置。
            now: 归一化后的当前时间。
            commit: 是否按账号提交数据库事务。
            exclude_session_key: 可选排除的当前会话键，防止误杀正在处理事件的会话。
            skip_paused: 为 ``True`` 时跳过暂停态会话。
            live_by_key: 可选远端 ``/Sessions`` 活跃会话索引；命中同账号仍在播会话时保留活跃。
            app: 可选 FastAPI 应用实例，用于在提交后发射保活首次达标通知。

        Returns:
            本次实际截断并关闭的会话快照数量。
        """
        closed_count = 0
        pending_emits: list[tuple[int, Any]] = []
        target_app = app if app is not None else self.app
        for sess_id, user_id in candidates:
            lock = get_account_lock(user_id, server_id)
            async with lock:
                db_sess = await self.repo.get_session(sess_id)
                if (
                    db_sess is None
                    or not db_sess.is_active
                    or db_sess.last_event_at >= cutoff
                    or (skip_paused and db_sess.is_paused)
                    or (
                        exclude_session_key is not None
                        and db_sess.session_key == exclude_session_key
                    )
                ):
                    if commit and self.session.in_transaction():
                        await self.session.commit()
                    continue

                mu = await self.repo.reload_media_user(db_sess.user_id, server_id)
                if live_by_key is not None:
                    live = self._match_live_session(db_sess, live_by_key)
                    if (
                        live is not None
                        and mu is not None
                        and (
                            not live.user_id
                            or media_ids_match(mu.media_id, live.user_id)
                        )
                    ):
                        if commit and self.session.in_transaction():
                            await self.session.commit()
                        continue

                prev_cycle_seconds = (
                    int(mu.cycle_watch_time_seconds or 0) if mu is not None else 0
                )
                added = await self._close_and_settle_grace_capped(
                    media_user=mu,
                    sess=db_sess,
                    grace_seconds=policy.grace_seconds,
                    daily_cap_seconds=policy.daily_cap_seconds,
                    now=now,
                )
                if added > 0 and mu is not None and commit and target_app is not None:
                    srv = await self.repo.reload_server(server_id)
                    global_on = await self.config_repo.is_watch_time_enabled()
                    milestone_payload = self._build_milestone_if_crossed(
                        srv,
                        mu,
                        prev_cycle_seconds,
                        global_watch_on=global_on,
                    )
                    if milestone_payload is not None:
                        pending_emits.append((mu.id, milestone_payload))
                closed_count += 1
                await self.session.flush()
                if commit:
                    await self.session.commit()

        if commit and pending_emits:
            await self._emit_milestone_notifications(target_app, pending_emits)
        return closed_count

    async def _sync_emby_heartbeat(
        self,
        server_id: int,
        *,
        app: FastAPI | None,
        scheduler: AsyncIOScheduler | None,
        heartbeat_interval: int,
        allow_add: bool,
    ) -> None:
        """在服务器心跳锁内依据当前活跃会话数按需挂载或移除 Emby 单例心跳任务

        Args:
            server_id: Emby 服务器实例 ID。
            app: FastAPI 应用实例，新增心跳时用于回调访问状态。
            scheduler: 可选显式传入的调度器，缺省时从 ``app.state.scheduler`` 获取。
            heartbeat_interval: 当前生效的 Emby 心跳轮询周期秒数。
            allow_add: 是否允许在仍有活跃会话时挂载新任务（对账结束仅作摘除判断时传 ``False``）。
        """
        target_scheduler = scheduler or (
            getattr(app.state, "scheduler", None) if app is not None else None
        )
        if target_scheduler is None:
            return
        has_active = await self.repo.has_active_sessions(server_id)
        if has_active and allow_add and app is not None:
            ensure_emby_heartbeat_job(
                target_scheduler, app, server_id, heartbeat_interval
            )
        elif not has_active:
            remove_emby_heartbeat_job(target_scheduler, server_id)

    async def deactivate_server_sessions(
        self, server_id: int | None = None, *, commit: bool = False
    ) -> int:
        """停用指定服务器或全平台的活跃会话快照（绝不修改历史累计与日统计）

        Args:
            server_id: 目标服务器 ID；传入 ``None`` 表示停用全部服务器的遗留活跃会话。
            commit: 是否按账号提交事务。

        Returns:
            本次成功关闭的活跃会话快照条数。
        """
        now = self._now()
        policy = await self._load_policy()
        account_pairs = await self.repo.list_active_accounts(server_id)
        if commit and self.session.in_transaction():
            await self.session.commit()

        closed_count = 0
        for uid, sid in account_pairs:
            lock = get_account_lock(uid, sid)
            async with lock:
                fresh_mu = await self.repo.reload_media_user(uid, sid)
                rows = await self.repo.list_active_sessions_of(uid, sid)
                for row in rows:
                    await self._close_and_settle_grace_capped(
                        media_user=fresh_mu,
                        sess=row,
                        grace_seconds=policy.grace_seconds,
                        daily_cap_seconds=policy.daily_cap_seconds,
                        now=now,
                    )
                    closed_count += 1
                    # 多端并发会话逐条刷新已合并区间，保证下一条通过 subtract_intervals 去重时不重复叠加
                    await self.session.flush()
                if commit:
                    await self.session.commit()
        return closed_count
