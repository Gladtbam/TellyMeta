"""旧版本登记的定时任务入口，新代码请使用 ``jobs`` 与 ``services.job_schedule``。

调度器把任务函数以 ``模块:函数`` 的形式存入数据库，升级后仍会按这里的名称查找；
找不到时会直接删除任务，因此不能移除或改名。
"""

from jobs.account_lifecycle import (
    run_account_expiry_ban,
    run_account_grace_delete,
    run_account_grace_delete_reminder,
    run_account_pre_expiry_check,
    run_account_traffic_reset,
    run_account_traffic_unsuspend,
)
from jobs.announcements import (
    run_points_discount_end,
    run_points_discount_start,
    run_registration_close,
)

__all__ = [
    "run_account_expiry_ban",
    "run_account_grace_delete",
    "run_account_grace_delete_reminder",
    "run_account_pre_expiry_check",
    "run_account_traffic_reset",
    "run_account_traffic_unsuspend",
    "run_points_discount_end",
    "run_points_discount_start",
    "run_registration_close",
]
