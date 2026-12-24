"""定时任务的内容；导入本包即登记全部周期任务。"""

from . import (
    account_lifecycle,
    account_patrol,
    announcements,
    community,
    games,
    maintenance,
    watch_time,
)

__all__ = [
    "account_lifecycle",
    "account_patrol",
    "announcements",
    "community",
    "games",
    "maintenance",
    "watch_time",
]
