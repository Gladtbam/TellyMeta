"""登记与移除定时任务，以及按运维设置调整周期任务的时间。

任务内容在 ``jobs`` 包中，这里只用文本引用指向它们：调度器本就以文本形式保存任务，
业务服务因此可以登记任务而不必导入任务内容。
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from apscheduler.jobstores.base import JobLookupError
from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger
from loguru import logger

from core.crontab import build_crontab_trigger
from core.time_utils import (
    ensure_utc,
    get_configured_timezone,
    local_now,
    to_utc,
    utc_now,
)
from repositories.config_repo import ConfigRepository

if TYPE_CHECKING:
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    from models.orm import MediaUser


PRE_EXPIRY_WINDOW = timedelta(hours=24)
GRACE_DELETE_REMINDER_WINDOW = timedelta(hours=24)
TRAFFIC_RESET_JOB_PREFIX = "traffic_reset_"
TRAFFIC_UNSUSPEND_JOB_PREFIX = "traffic_unsuspend_"
PRE_EXPIRY_CHECK_JOB_PREFIX = "pre_expiry_check_"
EXPIRY_BAN_JOB_PREFIX = "expiry_ban_"
GRACE_DELETE_REMINDER_JOB_PREFIX = "grace_delete_reminder_"
GRACE_DELETE_JOB_PREFIX = "grace_delete_"
REGISTRATION_CLOSE_JOB_PREFIX = "registration_close_"
POINTS_DISCOUNT_START_JOB_ID = "points_discount_start"
POINTS_DISCOUNT_END_JOB_ID = "points_discount_end"
TRANSLATE_JOB_PREFIX = "translate_media_item_"


def remove_points_discount_jobs(
    scheduler: AsyncIOScheduler | Any | None,
) -> None:
    """清理积分限时折扣的定时开始与定时结束单次任务。"""
    _remove_job_if_exists(scheduler, POINTS_DISCOUNT_START_JOB_ID)
    _remove_job_if_exists(scheduler, POINTS_DISCOUNT_END_JOB_ID)


def schedule_points_discount_start_job(
    scheduler: AsyncIOScheduler | Any | None,
    *,
    run_date: datetime,
) -> None:
    """调度积分限时折扣到点自动生效并同步主群置顶公告的单次任务。"""
    add_or_replace_date_job(
        scheduler,
        "jobs.announcements:run_points_discount_start",
        run_date=run_date,
        args=[],
        job_id=POINTS_DISCOUNT_START_JOB_ID,
    )


def schedule_points_discount_end_job(
    scheduler: AsyncIOScheduler | Any | None,
    *,
    run_date: datetime,
) -> None:
    """调度积分限时折扣到期自动关闭并取消主群置顶公告的单次任务。"""
    add_or_replace_date_job(
        scheduler,
        "jobs.announcements:run_points_discount_end",
        run_date=run_date,
        args=[],
        job_id=POINTS_DISCOUNT_END_JOB_ID,
    )


def registration_close_job_id(server_id: int) -> str:
    """生成服务器限时开放注册自动关闭单次任务 ID。"""
    return f"{REGISTRATION_CLOSE_JOB_PREFIX}{int(server_id)}"


def remove_registration_close_job(
    scheduler: AsyncIOScheduler | Any | None,
    server_id: int,
) -> None:
    """清理指定服务器的限时开放注册自动关闭任务。"""
    _remove_job_if_exists(scheduler, registration_close_job_id(server_id))


def schedule_registration_close_job(
    scheduler: AsyncIOScheduler | Any | None,
    server_id: int,
    *,
    run_date: datetime,
) -> None:
    """为处于限时开放注册状态的服务器注册或覆盖自动关闭单次定时任务。

    Args:
        scheduler: APScheduler 调度器实例；为 ``None`` 时跳过。
        server_id: 目标媒体服务器 ID。
        run_date: 截止时间（将统一规范为 UTC）。
    """
    add_or_replace_date_job(
        scheduler,
        "jobs.announcements:run_registration_close",
        run_date=run_date,
        args=[int(server_id)],
        job_id=registration_close_job_id(server_id),
    )


def traffic_reset_job_id(user_id: int, server_id: int) -> str:
    """生成媒体账号账期重置单次任务 ID。"""
    return f"{TRAFFIC_RESET_JOB_PREFIX}{user_id}_{server_id}"


def traffic_unsuspend_job_id(user_id: int, server_id: int) -> str:
    """生成账期重置后超流停用延迟解封重试单次任务 ID。"""
    return f"{TRAFFIC_UNSUSPEND_JOB_PREFIX}{user_id}_{server_id}"


def pre_expiry_check_job_id(user_id: int, server_id: int) -> str:
    """生成媒体账号临近到期检查/提醒单次任务 ID。"""
    return f"{PRE_EXPIRY_CHECK_JOB_PREFIX}{user_id}_{server_id}"


def expiry_ban_job_id(user_id: int, server_id: int) -> str:
    """生成媒体账号到期封禁单次任务 ID。"""
    return f"{EXPIRY_BAN_JOB_PREFIX}{user_id}_{server_id}"


def grace_delete_job_id(user_id: int, server_id: int) -> str:
    """生成媒体账号宽限期满删号单次任务 ID。"""
    return f"{GRACE_DELETE_JOB_PREFIX}{user_id}_{server_id}"


def grace_delete_reminder_job_id(user_id: int, server_id: int) -> str:
    """生成媒体账号宽限期删号前 24 小时预警单次任务 ID。"""
    return f"{GRACE_DELETE_REMINDER_JOB_PREFIX}{user_id}_{server_id}"


def parse_lifecycle_job_account(job_id: str) -> tuple[int, int] | None:
    """从生命周期单次任务 ID 解析 ``(user_id, server_id)``；非生命周期任务返回 ``None``。"""
    # 最长前缀优先匹配，防止 grace_delete_ 抢先截断 grace_delete_reminder_
    for prefix in (
        TRAFFIC_RESET_JOB_PREFIX,
        TRAFFIC_UNSUSPEND_JOB_PREFIX,
        PRE_EXPIRY_CHECK_JOB_PREFIX,
        EXPIRY_BAN_JOB_PREFIX,
        GRACE_DELETE_REMINDER_JOB_PREFIX,
        GRACE_DELETE_JOB_PREFIX,
    ):
        if job_id.startswith(prefix):
            rest = job_id[len(prefix) :]
            uid_str, sep, sid_str = rest.partition("_")
            if not sep:
                return None
            try:
                return int(uid_str), int(sid_str)
            except ValueError:
                return None
    return None


def _remove_job_if_exists(
    scheduler: AsyncIOScheduler | Any | None, job_id: str
) -> None:
    """安全移除调度器中的指定任务；任务不存在时忽略，JobStore 异常仅记录日志。"""
    if scheduler is None:
        return
    try:
        scheduler.remove_job(job_id)
    except JobLookupError:
        pass
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning("移除定时任务 {} 失败: {}", job_id, exc)


def clear_traffic_unsuspend_job(
    scheduler: AsyncIOScheduler | Any | None,
    user_id: int,
    server_id: int,
) -> None:
    """清理指定媒体账号待执行的超流停用延迟解封重试任务。"""
    _remove_job_if_exists(scheduler, traffic_unsuspend_job_id(user_id, server_id))


def schedule_traffic_unsuspend_retry(
    scheduler: AsyncIOScheduler | Any | None,
    user_id: int,
    server_id: int,
    *,
    run_date: datetime,
) -> None:
    """在指定时间节点调度一次超流停用延迟解封重试任务。"""
    add_or_replace_date_job(
        scheduler,
        "jobs.account_lifecycle:run_account_traffic_unsuspend",
        run_date=run_date,
        args=[user_id, server_id],
        job_id=traffic_unsuspend_job_id(user_id, server_id),
    )


def remove_account_lifecycle_jobs(
    scheduler: AsyncIOScheduler | Any | None,
    user_id: int,
    server_id: int,
) -> None:
    """移除指定媒体账号关联的全部生命周期单次调度任务。

    Args:
        scheduler: APScheduler 调度器实例；为 ``None`` 时安全跳过。
        user_id: Telegram 用户 ID。
        server_id: 媒体服务器 ID。
    """
    if scheduler is None:
        return
    for job_id in (
        traffic_reset_job_id(user_id, server_id),
        traffic_unsuspend_job_id(user_id, server_id),
        pre_expiry_check_job_id(user_id, server_id),
        expiry_ban_job_id(user_id, server_id),
        grace_delete_reminder_job_id(user_id, server_id),
        grace_delete_job_id(user_id, server_id),
    ):
        _remove_job_if_exists(scheduler, job_id)


def remove_server_lifecycle_jobs(
    scheduler: AsyncIOScheduler | Any | None,
    server_id: int,
) -> None:
    """清理指定服务器上所有媒体账号的生命周期单次调度任务。

    Args:
        scheduler: APScheduler 调度器实例；为 ``None`` 时安全跳过。
        server_id: 目标服务器 ID。
    """
    if scheduler is None:
        return
    for job in list(scheduler.get_jobs()):
        job_id = getattr(job, "id", "")
        if not isinstance(job_id, str):
            continue
        parsed = parse_lifecycle_job_account(job_id)
        if parsed is not None and parsed[1] == server_id:
            _remove_job_if_exists(scheduler, job_id)


def add_or_replace_date_job(
    scheduler: AsyncIOScheduler | Any | None,
    func: Callable[..., Any] | str,
    *,
    run_date: datetime,
    args: list[int],
    job_id: str,
) -> None:
    """注册或覆盖持久化单次定时任务，仅传递可序列化顶层函数与纯标量参数。

    调用时业务数据均已提交，写入 JobStore 失败只记录日志：抛出会让上层把已生效的注册或续期
    误判为失败而退款；遗漏的账号任务由每日巡检与启动校准补登。
    """
    if scheduler is None:
        return
    # 确保 DateTrigger 在模块加载阶段常驻 sys.modules，避免测试局部 mock sys.modules 后类对象漂移导致 Pickle 失败
    _ = DateTrigger
    try:
        scheduler.add_job(
            func,
            "date",
            run_date=to_utc(run_date),
            args=args,
            id=job_id,
            replace_existing=True,
            misfire_grace_time=None,
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.exception("登记定时任务 {} 失败: {}", job_id, exc)


def schedule_account_lifecycle_jobs(
    scheduler: AsyncIOScheduler | Any | None,
    media_user: MediaUser,
    *,
    now: datetime | None = None,
    pre_expiry_window: timedelta = PRE_EXPIRY_WINDOW,
) -> None:
    """按媒体账号最新状态注册或更新生命周期精准调度单次节点任务。

    任务函数均为顶层可序列化函数且仅传递纯标量 ``(user_id, server_id)`` 参数，
    以兼容 ``SQLAlchemyJobStore`` 跨进程重启持久化。

    Args:
        scheduler: APScheduler 调度器实例；为 ``None`` 时直接跳过。
        media_user: 最新的媒体账号 ORM 对象。
        now: 可选当前时间（用于确定性测试及临近窗口判断）。
        pre_expiry_window: 临近到期提前窗口（默认 24 小时）。
    """
    if scheduler is None:
        return

    current_now = to_utc(now) if now is not None else utc_now()
    expires_utc = to_utc(media_user.expires_at)
    next_reset_utc = ensure_utc(media_user.next_reset_at)
    delete_utc = ensure_utc(media_user.delete_at)
    uid = int(media_user.id)
    sid = int(media_user.server_id)

    if next_reset_utc is not None:
        add_or_replace_date_job(
            scheduler,
            "jobs.account_lifecycle:run_account_traffic_reset",
            run_date=next_reset_utc,
            args=[uid, sid],
            job_id=traffic_reset_job_id(uid, sid),
        )

    if media_user.is_admin_bound:
        return

    if media_user.is_banned:
        _remove_job_if_exists(scheduler, pre_expiry_check_job_id(uid, sid))
        _remove_job_if_exists(scheduler, expiry_ban_job_id(uid, sid))
        reminder_id = grace_delete_reminder_job_id(uid, sid)
        if delete_utc is not None:
            add_or_replace_date_job(
                scheduler,
                "jobs.account_lifecycle:run_account_grace_delete",
                run_date=delete_utc,
                args=[uid, sid],
                job_id=grace_delete_job_id(uid, sid),
            )
            reminder_at = delete_utc - GRACE_DELETE_REMINDER_WINDOW
            reminder_sent = bool(
                getattr(media_user, "grace_delete_reminder_sent", False)
            )
            if not reminder_sent and reminder_at > current_now:
                add_or_replace_date_job(
                    scheduler,
                    "jobs.account_lifecycle:run_account_grace_delete_reminder",
                    run_date=reminder_at,
                    args=[uid, sid],
                    job_id=reminder_id,
                )
            elif reminder_sent or delete_utc <= current_now:
                _remove_job_if_exists(scheduler, reminder_id)
        else:
            _remove_job_if_exists(scheduler, grace_delete_job_id(uid, sid))
            _remove_job_if_exists(scheduler, reminder_id)
        return

    _remove_job_if_exists(scheduler, grace_delete_job_id(uid, sid))
    _remove_job_if_exists(scheduler, grace_delete_reminder_job_id(uid, sid))
    add_or_replace_date_job(
        scheduler,
        "jobs.account_lifecycle:run_account_expiry_ban",
        run_date=expires_utc,
        args=[uid, sid],
        job_id=expiry_ban_job_id(uid, sid),
    )

    pre_expiry_at = expires_utc - pre_expiry_window
    pre_id = pre_expiry_check_job_id(uid, sid)
    if pre_expiry_at > current_now:
        add_or_replace_date_job(
            scheduler,
            "jobs.account_lifecycle:run_account_pre_expiry_check",
            run_date=pre_expiry_at,
            args=[uid, sid],
            job_id=pre_id,
        )
    elif expires_utc <= current_now:
        _remove_job_if_exists(scheduler, pre_id)
    # 若已处于 [expires_at - pre_expiry_window, expires_at) 临近窗口内，重启或常规重调度不再补发
    # 新的 pre_expiry_check，避免重复发送临近到期私聊轰炸；到期保活抢救仍由 expiry_ban 兜底。


def _split_hhmm(hhmm: str) -> tuple[int, int]:
    """将 ``HH:MM`` 字符串拆分为 ``(hour, minute)`` 整数元组。"""
    hour_str, minute_str = hhmm.split(":")
    return int(hour_str), int(minute_str)


# 可以自行设置执行时间的任务：设置项 -> 任务 ID
CRONTAB_JOBS = {
    "schedule_ban_expired": "ban_expired_users",
    "schedule_delete_banned": "delete_expired_banned_users",
    "schedule_cleanup_inactive": "cleanup_inactive_users",
    "schedule_settle_scores": "settle_scores",
    "schedule_cleanup_cache": "cleanup_api_cache",
    "schedule_backup_db": "auto_backup_db",
}


def get_ops_triggers(ops_cfg: dict[str, Any] | None = None) -> dict[str, BaseTrigger]:
    """根据运维配置生成各定时任务的触发器。"""
    cfg = ops_cfg or ConfigRepository.get_ops_config_from_cache()
    timezone = get_configured_timezone()
    hour, minute = _split_hhmm(cfg["schedule_watch_time_leaderboard_time"])
    return {
        **{
            job_id: build_crontab_trigger(cfg[name], timezone)
            for name, job_id in CRONTAB_JOBS.items()
        },
        "post_watch_time_leaderboard": CronTrigger(
            day_of_week=cfg["schedule_watch_time_leaderboard_weekday"],
            hour=hour,
            minute=minute,
            timezone=timezone,
        ),
        "expire_pending_media_requests": IntervalTrigger(
            hours=cfg["schedule_request_expire_hours"], timezone=timezone
        ),
        "retry_pending_nsfw_revokes": IntervalTrigger(
            minutes=cfg["schedule_nsfw_retry_minutes"], timezone=timezone
        ),
    }


def apply_ops_schedules(scheduler, ops_cfg: dict[str, Any] | None = None) -> None:
    """将当前运维定时配置热应用到 APScheduler 调度器实例。"""
    if scheduler is None:
        return
    for job_id, trigger in get_ops_triggers(ops_cfg).items():
        if scheduler.get_job(job_id) is not None:
            scheduler.reschedule_job(job_id, trigger=trigger)


def preview_crontab(expression: str, count: int = 5) -> list[datetime]:
    """返回表达式接下来的执行时间。

    Raises:
        CrontabError: 表达式无效，或指定的日期不存在。
    """
    trigger = build_crontab_trigger(expression, get_configured_timezone())
    runs: list[datetime] = []
    previous, now = None, local_now()
    while len(runs) < count:
        previous = trigger.get_next_fire_time(previous, now)
        if previous is None:
            break
        runs.append(previous)
        now = previous
    return runs


def remove_server_translate_jobs(
    scheduler: AsyncIOScheduler | Any | None,
    server_id: int,
) -> None:
    """移除指定媒体服务器尚未执行的全部定时 LLM 翻译及重试任务。

    Args:
        scheduler: APScheduler 调度器实例；为 ``None`` 时安全跳过。
        server_id: 目标媒体服务器 ID。
    """
    if scheduler is None:
        return
    prefix = f"{TRANSLATE_JOB_PREFIX}{server_id}_"
    for job in list(scheduler.get_jobs()):
        job_id = getattr(job, "id", "")
        if isinstance(job_id, str) and job_id.startswith(prefix):
            _remove_job_if_exists(scheduler, job_id)
