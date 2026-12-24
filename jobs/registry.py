"""周期任务登记表，由 ``bootstrap.lifespan`` 在启动时交给调度器。"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass
class JobConfig:
    func: Callable
    trigger: str
    kwargs: dict[str, Any]


SCHEDULER_JOBS_REGISTRY: list[JobConfig] = []


def scheduled_job(trigger: str, **kwargs):
    """
    定时任务注册装饰器
    用法: @scheduled_job('cron', hour=0, minute=15, id='xxx')
    """

    def decorator(func: Callable):
        SCHEDULER_JOBS_REGISTRY.append(
            JobConfig(func=func, trigger=trigger, kwargs=kwargs)
        )
        return func

    return decorator
