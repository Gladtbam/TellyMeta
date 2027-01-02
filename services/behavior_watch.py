"""发现疑似脚本的操作并提醒管理员；只提醒，不做任何处理。

真人账号运行的脚本在 Telegram 里与真人没有区别，只能从操作的时间看出来：总是在红包刚发出时
就抢到，或每天都在同一秒签到。
"""

import json
import time
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from telethon import Button

from core.database import async_session
from core.task_utils import create_background_task
from core.time_utils import to_local, utc_now
from repositories.behavior_repo import BehaviorRepository
from services.app_links import user_card_url
from services.group_members import display_name_or_id
from services.notification_renderer import SuspiciousBehaviorPayload
from services.notification_service import emit_notification_safely

_DAY_SECONDS = 86400

# 卡片发出后多久之内点击算作过快（秒），以及多少天内累计几次才提醒
_FAST_SECONDS = 1.0
_FAST_TIMES = 3
_FAST_MEMORY = timedelta(days=30)
_FAST_REMIND_AFTER = timedelta(days=7)

# 连续几次签到的时刻相差不到多少秒才提醒
_CHECKIN_TIMES = 5
_CHECKIN_SPREAD_SECONDS = 2.0
_CHECKIN_MEMORY = timedelta(days=10)
_CHECKIN_REMIND_AFTER = timedelta(days=30)


def _seconds_of_day(moment: datetime) -> float:
    local = to_local(moment)
    return (
        local.hour * 3600 + local.minute * 60 + local.second + local.microsecond / 1e6
    )


def measure_spread(moments: list[datetime]) -> float:
    """返回各次时刻（不计日期）最多相差多少秒；零点前后视为相邻。"""
    base = _seconds_of_day(moments[-1])
    half = _DAY_SECONDS / 2
    offsets = [
        (_seconds_of_day(moment) - base + half) % _DAY_SECONDS - half
        for moment in moments
    ]
    return max(offsets) - min(offsets)


class BehaviorWatch:
    """记录操作的快慢与规律，达到条件时提醒管理员。"""

    def __init__(self, app: Any) -> None:
        self._app = app
        self._shown_at: dict[str, float] = {}

    def mark_shown(self, card: str) -> None:
        """记下卡片刚刚发到群里。"""
        now = time.monotonic()
        for known, shown_at in list(self._shown_at.items()):
            if now - shown_at > 60:
                del self._shown_at[known]
        self._shown_at[card] = now

    def note_claim(self, card: str, user_id: int, *, clicked_at: float) -> None:
        """记下一次成功的领取。

        Args:
            card: 与 ``mark_shown`` 相同的卡片标识。
            user_id: 领取的人。
            clicked_at: 收到点击时的 ``time.monotonic()``，不含程序处理所用的时间。
        """
        shown_at = self._shown_at.get(card)
        if shown_at is None or user_id in self._app.state.admin_ids:
            return
        # 点击可能在发送消息的请求返回之前就到达
        elapsed = max(0.0, clicked_at - shown_at)
        if elapsed < _FAST_SECONDS:
            create_background_task(self._record_fast_claim(user_id, elapsed))

    def note_checkin(self, user_id: int) -> None:
        """记下一次签到的时刻。"""
        if user_id not in self._app.state.admin_ids:
            create_background_task(self._record_checkin(user_id, utc_now()))

    async def _record_fast_claim(self, user_id: int, elapsed: float) -> None:
        kind, now = "fast_claim", utc_now()
        async with async_session() as session:
            repo = BehaviorRepository(session)
            sign = await repo.get(user_id, kind)
            samples: list[tuple[str, float]] = [
                (at, seconds)
                for at, seconds in (json.loads(sign.samples_json) if sign else [])
                if now - datetime.fromisoformat(at) <= _FAST_MEMORY
            ]
            samples.append((now.isoformat(), round(elapsed, 1)))
            alerted_at = sign.alerted_at if sign else None
            is_due = alerted_at is None or now - alerted_at >= _FAST_REMIND_AFTER
            if len(samples) < _FAST_TIMES or not is_due:
                recent = samples[-_FAST_TIMES:]
                await repo.save(user_id, kind, json.dumps(recent), alerted_at)
                return
            times = "、".join(f"{seconds} 秒" for _, seconds in samples)
            await repo.save(user_id, kind, "[]", now)
            await self._alert(
                user_id,
                f"最近 {len(samples)} 次抢到红包或宝箱，都在发出后 1 秒以内（{times}）。",
                session,
            )

    async def _record_checkin(self, user_id: int, now: datetime) -> None:
        kind = "checkin_time"
        async with async_session() as session:
            repo = BehaviorRepository(session)
            sign = await repo.get(user_id, kind)
            moments = [
                moment
                for raw in (json.loads(sign.samples_json) if sign else [])
                if now - (moment := datetime.fromisoformat(raw)) <= _CHECKIN_MEMORY
            ]
            moments = [*moments, now][-_CHECKIN_TIMES:]
            alerted_at = sign.alerted_at if sign else None
            is_due = alerted_at is None or now - alerted_at >= _CHECKIN_REMIND_AFTER
            is_regular = (
                len(moments) == _CHECKIN_TIMES
                and measure_spread(moments) < _CHECKIN_SPREAD_SECONDS
            )
            should_alert = is_regular and is_due
            await repo.save(
                user_id,
                kind,
                json.dumps([moment.isoformat() for moment in moments]),
                now if should_alert else alerted_at,
            )
            if should_alert:
                await self._alert(
                    user_id,
                    f"最近 {_CHECKIN_TIMES} 次签到都在 {to_local(now):%H:%M:%S} 前后，"
                    f"相差不到 {_CHECKIN_SPREAD_SECONDS:.0f} 秒。",
                    session,
                )

    async def _alert(self, user_id: int, detail: str, session: AsyncSession) -> None:
        buttons = [[Button.inline("🔇 禁言", f"sus_mute_{user_id}".encode())]]
        if url := user_card_url(user_id):
            buttons.append([Button.url("👤 查看用户卡片", url)])
        await emit_notification_safely(
            self._app,
            SuspiciousBehaviorPayload(
                user_id=user_id,
                user_name=await display_name_or_id(
                    self._app.state.telethon_client, user_id
                ),
                detail=detail,
                buttons=buttons,
            ),
            source_key=f"suspicious:{user_id}",
            session=session,
        )


def get_behavior_watch(app: Any) -> BehaviorWatch:
    """获取应用共用的 ``BehaviorWatch``。"""
    watch = getattr(app.state, "behavior_watch", None)
    if watch is None:
        watch = app.state.behavior_watch = BehaviorWatch(app)
    return watch
