import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple, NoReturn

from loguru import logger

from repositories.config_repo import ConfigRepository
from repositories.server_repo import is_server_feature_enabled
from services.notification_renderer import MkvProcessFailedPayload
from services.notification_service import NotificationService
from workers.mkv_utils import mkv_merge


class MkvTask(NamedTuple):
    """MKV 清理队列任务：本地文件路径与来源 Arr 服务器。"""

    file_path: Path
    server_id: int
    server_name: str


async def _notify_admin_mkv_failure(
    app_state: Any,
    episode_path: Path,
    error_message: str,
    *,
    server_id: int | None = None,
    server_name: str = "",
) -> None:
    """通过统一通知管线向运维告警通道发射 MKV 处理失败事件。

    Args:
        app_state: FastAPI 应用 ``state`` 对象或包装应用实例。
        episode_path: 触发失败的本地 MKV 文件路径。
        error_message: 失败诊断详情。
        server_id: 可选来源 Arr 服务器 ID（用于匹配单服覆写路由）。
        server_name: 可选来源服务器名称。
    """
    if app_state is None:
        return
    app_wrapper = (
        app_state if hasattr(app_state, "state") else SimpleNamespace(state=app_state)
    )
    try:
        # 绑定 server_id 确保遵循该服务器的 ops_alert 覆盖路由，并以服务器前缀隔离冷却键
        source_scope = str(server_id) if server_id is not None else "global"
        await NotificationService(app_wrapper).emit(
            MkvProcessFailedPayload(
                file_path=str(episode_path),
                error_message=error_message,
                server_name=server_name,
            ),
            server_id=server_id,
            source_key=f"mkv:{source_scope}:{episode_path}",
        )
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning("发射 MKV 失败告警通知时出错: {}", exc)


async def _process_mkv_task(task: MkvTask, app_state: Any) -> None:
    """校验全局与单服开关后执行单个 MKV 清理任务，失败时发射运维告警。"""
    path = task.file_path
    if (
        ConfigRepository.cache.get(ConfigRepository.KEY_ENABLE_MKV_PROCESS, "true")
        != "true"
    ):
        logger.info("全局 MKV 清理开关已关闭，跳过队列任务: {}", path)
        return
    if not await is_server_feature_enabled(
        app_state, task.server_id, "enable_mkv_process"
    ):
        logger.info(
            "服务器 [{}] 未启用或已关闭 MKV 清理子开关，跳过队列任务: {}",
            task.server_id,
            path,
        )
        return

    logger.info("正在处理 {} 以进行 MKV 合并", path)
    ok, err_msg = await mkv_merge(path)
    if ok:
        logger.info("{} 的 MKV 合并任务已完成", path)
    else:
        raise RuntimeError(err_msg or "MKV 合并失败")


async def mkv_merge_task(
    task_queue: asyncio.Queue[MkvTask], app_state: Any = None
) -> NoReturn:
    """异步处理 MKV 合并任务队列，单个任务失败不影响后续任务。"""
    while True:
        task = await task_queue.get()
        try:
            await _process_mkv_task(task, app_state)
        except Exception as e:  # pylint: disable=broad-exception-caught
            logger.error("处理 MKV 合并任务时出错：{}", e)
            await _notify_admin_mkv_failure(
                app_state,
                task.file_path,
                str(e),
                server_id=task.server_id,
                server_name=task.server_name,
            )
        finally:
            task_queue.task_done()
