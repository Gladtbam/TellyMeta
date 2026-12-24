"""计时规则：区间去重、跨日拆分与异常进度判断，不访问数据库。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from enum import StrEnum
from typing import TYPE_CHECKING

from core.time_utils import to_local, to_utc, utc_now

if TYPE_CHECKING:
    pass
from services.watch_time.events import TICKS_PER_SECOND

# 位置校验与异常防刷阈值（秒）
_SEEK_BACKWARD_TOLERANCE_SECONDS = -3.0
_SEEK_FORWARD_SPEED_MULTIPLIER = 2.5
_SEEK_FORWARD_SLACK_SECONDS = 5.0
_STALLED_ZERO_PROGRESS_SECONDS = 3.0
_STALLED_SAME_POS_SECONDS = 15.0


class StepValidity(StrEnum):
    """单步播放推进合法性判定结果"""

    VALID = "valid"
    WAIT_BUFFER = "wait_buffer"
    INVALID = "invalid"


@dataclass(slots=True, frozen=True)
class WatchTimePolicy:
    """播放时长统计与 Emby 主动心跳运行时策略快照"""

    daily_cap_seconds: int
    grace_seconds: int
    heartbeat_interval_seconds: int
    # 会话确认在线时单步最多入账的秒数；断线截断始终使用 grace_seconds
    step_cap_seconds: int


def normalize_dt(dt: datetime | None) -> datetime:
    """将时间统一转换为与数据库一致的 UTC aware 时间。

    Args:
        dt: 原始 ``datetime``；若为 ``None`` 则取当前 UTC 时刻。

    Returns:
        带 ``UTC`` 时区信息的 ``datetime``，避免朴素与带时区时间相减异常。
    """
    if dt is None:
        return utc_now()
    return to_utc(dt)


def subtract_intervals(
    candidate: tuple[datetime, datetime],
    existing: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    """计算候选时间段减去既有已计入区间后的未重复子区间列表

    Args:
        candidate: 本次拟新增的闭开/闭时间范围 ``(start, end)``。
        existing: 账号已持久化过的有效时间段列表。

    Returns:
        尚未计入过的新增时间片段列表，保证严格满足 ``start < end`` 且互不重叠。
    """
    cand_start, cand_end = candidate
    if cand_start >= cand_end:
        return []

    uncovered: list[tuple[datetime, datetime]] = []
    cursor = cand_start
    for exist_start, exist_end in sorted(existing, key=lambda pair: pair[0]):
        if exist_end <= cursor:
            continue
        if exist_start >= cand_end:
            break
        if exist_start > cursor:
            uncovered.append((cursor, min(exist_start, cand_end)))
        cursor = max(cursor, exist_end)
        if cursor >= cand_end:
            break

    if cursor < cand_end:
        uncovered.append((cursor, cand_end))
    return uncovered


def split_by_calendar_day(
    start_at: datetime,
    end_at: datetime,
) -> list[tuple[date, datetime, datetime]]:
    """按配置业务时区的自然日 00:00:00 边界切分时间段，返回本地自然日与 UTC 边界。

    Args:
        start_at: 待切分时间段起点。
        end_at: 待切分时间段终点。

    Returns:
        按业务时区自然日拆解后的 ``(本地日期, 当天 UTC 起点, 当天 UTC 终点)`` 元组列表。
    """
    start_local = to_local(start_at)
    end_local = to_local(end_at)
    if start_local >= end_local:
        return []

    segments: list[tuple[date, datetime, datetime]] = []
    cursor = start_local
    while cursor < end_local:
        next_midnight = datetime.combine(
            cursor.date() + timedelta(days=1), time.min, tzinfo=cursor.tzinfo
        )
        seg_end = min(end_local, next_midnight)
        segments.append(
            (cursor.date(), cursor.astimezone(UTC), seg_end.astimezone(UTC))
        )
        cursor = seg_end
    return segments


def classify_step_validity(
    last_ticks: int | None,
    curr_ticks: int | None,
    wall_dt: float,
    *,
    is_stop: bool,
) -> StepValidity:
    """校验单步推进的真实播放合法性

    Args:
        last_ticks: 上一有效锚点处的媒体播放进度（100ns tick）。
        curr_ticks: 当前观测到的媒体播放进度（100ns tick）。
        wall_dt: 距上一有效锚点的墙钟流逝秒数。
        is_stop: 当前动作是否为停播结算。

    Returns:
        ``StepValidity`` 判定枚举：
        - ``VALID``：位置与墙钟推进匹配，允许计入时长；
        - ``WAIT_BUFFER``：短暂缓冲或进度暂未推进但未超阈值，保留锚点等待下一帧；
        - ``INVALID``：Seek 跳变、零位置停播或长期卡顿，不得产出时长且应重置锚点。
    """
    if wall_dt <= 0:
        return StepValidity.INVALID
    if is_stop and curr_ticks == 0:
        return StepValidity.INVALID
    if last_ticks is None or curr_ticks is None:
        return StepValidity.VALID

    pos_dt = (curr_ticks - last_ticks) / TICKS_PER_SECOND
    if pos_dt < _SEEK_BACKWARD_TOLERANCE_SECONDS:
        return StepValidity.INVALID
    max_allowed = wall_dt * _SEEK_FORWARD_SPEED_MULTIPLIER + _SEEK_FORWARD_SLACK_SECONDS
    if pos_dt > max_allowed:
        return StepValidity.INVALID
    if curr_ticks == 0 and last_ticks == 0:
        if not is_stop and wall_dt <= _STALLED_ZERO_PROGRESS_SECONDS:
            return StepValidity.WAIT_BUFFER
        return StepValidity.INVALID
    if pos_dt <= 0:
        # 无论是否小于 15s，只要播放刻度未实质前进就不立刻记账，交由原锚点累积 wall_dt 等待后续确认或判定卡顿
        if not is_stop and wall_dt < _STALLED_SAME_POS_SECONDS:
            return StepValidity.WAIT_BUFFER
        return StepValidity.INVALID
    return StepValidity.VALID
