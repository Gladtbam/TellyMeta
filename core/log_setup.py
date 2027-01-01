"""日志输出配置。"""

import logging
import sys

from loguru import logger

from core.config import get_logs_dir, get_settings
from core.time_utils import apply_process_timezone


class InterceptHandler(logging.Handler):
    """把标准库 ``logging`` 的日志转交给 Loguru，来源写明是哪个库。"""

    def emit(self, record: logging.LogRecord) -> None:
        # Loguru 不认识第三方库自定义的级别（如 Telethon 的跟踪日志），此时改用数值
        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno
        source = {
            "name": record.name,
            "function": record.funcName,
            "line": record.lineno,
        }
        logger.patch(lambda target: target.update(source)).opt(  # type: ignore[arg-type]
            exception=record.exc_info
        ).log(level, "{}", record.getMessage())


def _is_notable_access(record: logging.LogRecord) -> bool:
    """访问记录只保留服务器出错的请求；正常访问与扫描器的 404 等都不写。"""
    status = record.args[-1] if isinstance(record.args, tuple) and record.args else None
    return record.levelno > logging.INFO or (isinstance(status, int) and status >= 500)


def _redirect_library_logs(*, is_debug: bool) -> None:
    """接管第三方库的日志。

    调度器会为每个账号的每个定时任务、每次执行各写几条，网页的每个文件也各有一条访问记录，
    平时只会淹没真正有用的内容，因此只在 ``log_level`` 为 ``DEBUG`` 时才写。
    """
    logging.basicConfig(
        handlers=[InterceptHandler()],
        level=logging.INFO if is_debug else logging.WARNING,
        force=True,
    )
    # 请求地址中可能带有 API Key，任何级别都不记录
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("httpcore2").setLevel(logging.WARNING)
    # 被 Telegram 限流时会暂停发送，留下记录才能解释 Bot 为什么变慢
    logging.getLogger("telethon.client.users").setLevel(logging.INFO)

    # Uvicorn 会自行设置以下日志的级别与输出位置，需要改为转交给 Loguru
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        handler = InterceptHandler()
        if name == "uvicorn.access" and not is_debug:
            handler.addFilter(_is_notable_access)
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.setLevel(logging.INFO)
        uvicorn_logger.handlers = [handler]
        uvicorn_logger.propagate = False


def setup_logging():
    apply_process_timezone()
    settings = get_settings()
    level = settings.log_level.upper()
    logs_dir = get_logs_dir()
    logs_dir.mkdir(parents=True, exist_ok=True)

    logger.remove()

    def console_filter(record):
        message = record["message"]
        # Webhook 地址中可能带有 Token，任何请求方法的访问日志都不能记录
        is_webhook = "/webhook/" in message and " HTTP/" in message
        return not is_webhook and "GET /healthz " not in message

    logger.add(
        sys.stderr,
        level=level,
        filter=console_filter,
        format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
        "<level>{level: <8}</level> | "
        "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - <level>{message}</level>",
        colorize=True,
        diagnose=False,
    )

    logger.add(
        logs_dir / "tellymeta.log",
        level=level,
        filter=console_filter,
        format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{function}:{line} - {message}",
        rotation="00:00",  # 每天生成一个新的日志文件
        retention="7 days",  # 保留最近7天的日志文件
        # compression="gz",  # 压缩旧的日志文件
        encoding="utf-8",
        enqueue=True,  # 异步写日志，防止阻塞主线程
        backtrace=True,  # 启用堆栈追踪，方便调试
        diagnose=False,  # 诊断模式会把堆栈中的变量值（密码、API Key 等）写入日志
    )

    _redirect_library_logs(is_debug=logger.level(level).no <= logger.level("DEBUG").no)
