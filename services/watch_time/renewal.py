"""播放时长续期的资格与进度。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import TYPE_CHECKING

from core.economy_policy import is_watch_time_renewal_open
from models.orm import (
    MediaUser,
    ServerInstance,
)
from repositories.config_repo import ConfigRepository

if TYPE_CHECKING:
    pass


@dataclass(slots=True, frozen=True)
class WatchTimeRenewalStatus:
    """媒体账号当前周期时长保活续期资格评估快照"""

    is_open: bool
    is_eligible: bool
    threshold_seconds: int
    current_seconds: int
    status_text: str
    progress_percent: float | None = None


def calculate_watch_progress_percent(
    current_seconds: int, threshold_seconds: int
) -> float:
    """按保活门槛计算当前周期观看度百分比（范围 ``0.0``–``100.0``，未达标时封顶 ``99.9``）。

    Args:
        current_seconds: 当前周期累计有效观看秒数。
        threshold_seconds: 服务器设定的保活门槛秒数（须大于 0）。

    Returns:
        保留一位小数的向下取整百分比数值，仅当真正达到门槛时返回 ``100.0``。
    """
    if threshold_seconds <= 0 or current_seconds <= 0:
        return 0.0
    if current_seconds >= threshold_seconds:
        return 100.0
    return min(99.9, math.floor(current_seconds * 1000 / threshold_seconds) / 10)


def _format_watch_progress_percent(progress_percent: float) -> str:
    """将观看度百分比数值格式化为紧凑百分比字符串（如 ``50%`` 或 ``99.9%``）。

    Args:
        progress_percent: ``0.0`` 至 ``100.0`` 的观看度数值。

    Returns:
        无多余末尾零的百分比字符串。
    """
    if progress_percent == int(progress_percent):
        return f"{int(progress_percent)}%"
    return f"{progress_percent:.1f}%"


def evaluate_watch_time_renewal(
    server: ServerInstance | None,
    media_user: MediaUser,
    *,
    global_watch_time_enabled: bool | None = None,
) -> WatchTimeRenewalStatus:
    """统一评估指定媒体账号当前周期的时长保活续期开放状态与达标资格

    依次检验全局 ``watch_time:enable``、服务器实例及其单服时长采集 ``enable_watch_time``
    与保活开关 ``enable_watch_time_renewal``（及门槛 > 0），任一上级关闭均否决保活资格。

    Args:
        server: 所属服务器实例（不存在时按未开放保活处理）。
        media_user: 目标媒体账号实例。
        global_watch_time_enabled: 全局播放时长开关状态；缺省时读取 ``ConfigRepository`` 缓存。

    Returns:
        包含开放状态、达标标志、门槛/当前秒数及展示文案的 ``WatchTimeRenewalStatus``。
    """
    global_on = (
        ConfigRepository.is_watch_time_enabled_from_cache()
        if global_watch_time_enabled is None
        else global_watch_time_enabled
    )
    threshold_seconds = (
        max(0, int(server.watch_time_renewal_threshold_seconds or 0))
        if server is not None
        else 0
    )
    current_seconds = max(0, int(media_user.cycle_watch_time_seconds or 0))
    is_open = not media_user.is_admin_bound and is_watch_time_renewal_open(
        global_on, server
    )
    if not is_open:
        return WatchTimeRenewalStatus(
            is_open=False,
            is_eligible=False,
            threshold_seconds=threshold_seconds,
            current_seconds=current_seconds,
            status_text=(
                "长期有效，无需保活续期"
                if media_user.is_admin_bound
                else "当前服务器未开放保活续期"
            ),
            progress_percent=None,
        )

    is_eligible = current_seconds >= threshold_seconds
    progress_percent = calculate_watch_progress_percent(
        current_seconds, threshold_seconds
    )
    pct_label = _format_watch_progress_percent(progress_percent)
    if is_eligible:
        status_text = f"观看度 {pct_label}（已达标，可免费保活续期）"
    else:
        status_text = f"观看度 {pct_label}（未达标）"

    return WatchTimeRenewalStatus(
        is_open=True,
        is_eligible=is_eligible,
        threshold_seconds=threshold_seconds,
        current_seconds=current_seconds,
        status_text=status_text,
        progress_percent=progress_percent,
    )
