"""等待后台任务结束：任务恰好刚结束时不能空转，否则事件循环会被永久占住。"""

import asyncio

from core import task_utils
from services.notification_runtime import NotificationRuntime
from tests.support import AppEnv


async def test_settle_after_a_task_just_finished(live_env: AppEnv):
    task = task_utils.create_background_task(asyncio.sleep(0))
    while not task.done():  # noqa: ASYNC110 - 要停在任务结束、回调尚未运行的那一刻
        await asyncio.sleep(0)
    assert task in task_utils._background_tasks
    await live_env.settle()
    assert not task_utils._background_tasks


async def test_drain_after_a_task_just_finished(live_env: AppEnv):
    runtime = NotificationRuntime(live_env.app)
    runtime._spawn(asyncio.sleep(0))
    [task] = runtime._tasks
    while not task.done():  # noqa: ASYNC110
        await asyncio.sleep(0)
    assert runtime._tasks
    assert await runtime.drain()
    assert not runtime._tasks
