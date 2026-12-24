"""把 Emby 与 Jellyfin 的播放通知统一为同一种事件。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

from core.media_utils import (
    clean_str as _clean_str,
)
from models.emby_webhook import (
    EmbyPayload,
    PlaybackPauseEvent,
    PlaybackProgressEvent,
    PlaybackStartEvent,
    PlaybackStopEvent,
    PlaybackUnpauseEvent,
)
from models.jellyfin_webhook import JellyfinPayload, NotificationType, PlaybackEvent

if TYPE_CHECKING:
    pass

TICKS_PER_SECOND = 10_000_000
_SESSION_KEY_MAX_LENGTH = 128  # 与 MediaPlaybackSession.session_key 的列宽一致


class PlaybackAction(StrEnum):
    """标准化播放状态变更动作"""

    START = "start"
    PROGRESS = "progress"
    PAUSE = "pause"
    UNPAUSE = "unpause"
    STOP = "stop"


@dataclass(slots=True, frozen=True)
class NormalizedPlaybackEvent:
    """跨媒体服务器平台统一抽象后的播放事件"""

    action: PlaybackAction
    media_user_id: str
    item_id: str
    session_key: str
    play_session_id: str | None = None
    position_ticks: int | None = None
    is_paused: bool = False


def normalize_emby_playback_event(
    payload: EmbyPayload,
) -> NormalizedPlaybackEvent | None:
    """将 Emby Webhook 播放类事件映射为标准播放事件

    Args:
        payload: 已通过 ``EmbyPayload`` 校验的事件模型。

    Returns:
        播放事件对应的 ``NormalizedPlaybackEvent``；非播放事件返回 ``None``。
    """
    if isinstance(payload, PlaybackStartEvent):
        action = PlaybackAction.START
    elif isinstance(payload, PlaybackProgressEvent):
        action = PlaybackAction.PROGRESS
    elif isinstance(payload, PlaybackPauseEvent):
        action = PlaybackAction.PAUSE
    elif isinstance(payload, PlaybackUnpauseEvent):
        action = PlaybackAction.UNPAUSE
    elif isinstance(payload, PlaybackStopEvent):
        action = PlaybackAction.STOP
    else:
        return None

    media_user_id = _clean_str(payload.user.id)
    item_id = _clean_str(payload.item.id)
    if not media_user_id or not item_id:
        return None

    pb_info = payload.playback_info
    play_session_id = _clean_str(pb_info.play_session_id) if pb_info else None
    # Emby 同一次客户端播放中切换转码流会更换 PlaySessionId，优先使用稳定的 Session.Id 作为会话键
    session_key = fit_session_key(
        _clean_str(payload.session.id)
        or play_session_id
        or _clean_str(payload.session.device_id)
        or f"{media_user_id}:{item_id}"
    )

    return NormalizedPlaybackEvent(
        action=action,
        media_user_id=media_user_id,
        item_id=item_id,
        session_key=session_key,
        play_session_id=play_session_id,
        position_ticks=pb_info.position_ticks if pb_info else None,
        is_paused=(action == PlaybackAction.PAUSE),
    )


def fit_session_key(key: str) -> str:
    """将超出数据库列宽的会话键替换为定长摘要。

    Jellyfin 网页端的设备 ID 由 User-Agent 编码而来，常超过列宽；PostgreSQL 会拒绝写入。
    """
    if len(key) <= _SESSION_KEY_MAX_LENGTH:
        return key
    return hashlib.sha256(key.encode()).hexdigest()


def normalize_jellyfin_playback_event(
    payload: JellyfinPayload,
) -> NormalizedPlaybackEvent | None:
    """将 Jellyfin Webhook 播放类事件映射为标准播放事件

    Args:
        payload: 已通过 ``JellyfinPayload`` 校验的事件模型。

    Returns:
        播放事件对应的 ``NormalizedPlaybackEvent``；非播放事件返回 ``None``。
    """
    if not isinstance(payload, PlaybackEvent):
        return None

    if payload.notification_type == NotificationType.PLAYBACK_START:
        action = PlaybackAction.START
    elif payload.notification_type == NotificationType.PLAYBACK_PROGRESS:
        action = PlaybackAction.PROGRESS
    elif payload.notification_type == NotificationType.PLAYBACK_STOP:
        action = PlaybackAction.STOP
    else:
        return None

    media_user_id = _clean_str(payload.user_id)
    item_id = _clean_str(payload.item_id)
    if not media_user_id or not item_id:
        return None

    session_key = fit_session_key(
        _clean_str(payload.session_id)
        or _clean_str(payload.device_id)
        or f"{media_user_id}:{item_id}"
    )

    return NormalizedPlaybackEvent(
        action=action,
        media_user_id=media_user_id,
        item_id=item_id,
        session_key=session_key,
        play_session_id=None,
        position_ticks=payload.playback_position_ticks,
        is_paused=payload.is_paused,
    )
