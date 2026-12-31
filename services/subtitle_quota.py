"""每人每天上传字幕的次数与总大小限制。"""

from dataclasses import dataclass
from datetime import date
from typing import Any

from core.time_utils import local_today
from repositories.config_repo import ConfigRepository

_MB = 1024 * 1024


@dataclass
class _Usage:
    uploads: int = 0
    written_bytes: int = 0


class SubtitleQuota:
    """各用户当天的上传量；只保存在内存中，程序重启后重新计算。"""

    def __init__(self) -> None:
        self._day: date | None = None
        self._usage: dict[int, _Usage] = {}

    def usage(self, user_id: int) -> _Usage:
        """返回用户当天的上传量，跨天后从零开始。"""
        today = local_today()
        if today != self._day:
            self._day = today
            self._usage.clear()
        return self._usage.setdefault(user_id, _Usage())


def get_subtitle_quota(app: Any) -> SubtitleQuota:
    """获取应用共用的上传量记录。"""
    quota = getattr(app.state, "subtitle_quota", None)
    if quota is None:
        quota = app.state.subtitle_quota = SubtitleQuota()
    return quota


@dataclass(frozen=True)
class UploadAllowance:
    """一名用户的上传额度；上限为 0 表示不限。"""

    quota: SubtitleQuota
    user_id: int
    max_uploads: int
    max_bytes: int
    is_admin: bool = False

    @classmethod
    def for_user(cls, app: Any, user_id: int) -> UploadAllowance:
        """按当前设置获取额度，Bot 管理员不受限制。"""
        limits = ConfigRepository.get_subtitle_limits()
        is_admin = user_id in (getattr(app.state, "admin_ids", None) or ())
        if is_admin:
            limits = dict.fromkeys(limits, 0)
        return cls(
            get_subtitle_quota(app),
            user_id,
            max_uploads=limits["subtitle_daily_uploads"],
            max_bytes=limits["subtitle_daily_mb"] * _MB,
            is_admin=is_admin,
        )

    def refusal(self) -> str | None:
        """当天额度已用完时返回原因。"""
        usage = self.quota.usage(self.user_id)
        if self.max_uploads and usage.uploads >= self.max_uploads:
            return f"今天已上传 {usage.uploads} 次字幕，达到每日上限，请明天再来。"
        if self.max_bytes and usage.written_bytes >= self.max_bytes:
            return (
                f"今天上传的字幕已达到 {self.max_bytes // _MB} MB 的每日上限，"
                "请明天再来。"
            )
        return None

    def begin(self) -> str | None:
        """开始处理一个压缩包并计入次数；额度已用完时返回原因。"""
        reason = self.refusal()
        if reason is None:
            self.quota.usage(self.user_id).uploads += 1
        return reason

    def size_refusal(self, size: int) -> str | None:
        """解压后的大小超出当天剩余额度时返回原因。"""
        if not self.max_bytes:
            return None
        left = self.max_bytes - self.quota.usage(self.user_id).written_bytes
        if size <= left:
            return None
        return (
            f"压缩包解压后共 {size / _MB:.1f} MB，超过今天剩余的 {left / _MB:.1f} MB，"
            "请减少文件或明天再来。"
        )

    def add_written(self, size: int) -> None:
        """记录实际写入媒体库的大小。"""
        self.quota.usage(self.user_id).written_bytes += size
