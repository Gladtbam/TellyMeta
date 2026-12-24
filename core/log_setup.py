"""日志输出配置。"""

import logging
import sys

from loguru import logger

from core.config import get_logs_dir, get_settings
from core.time_utils import apply_process_timezone


def setup_logging():
    apply_process_timezone()
    settings = get_settings()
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
        level=settings.log_level.upper(),
        filter=console_filter,
        format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> | "
        "<level>{level: <8}</level> | "
        "<cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - <level>{message}</level>",
        colorize=True,
        diagnose=False,
    )

    logger.add(
        logs_dir / "tellymeta.log",
        level=settings.log_level.upper(),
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

    class InterceptHandler(logging.Handler):
        def emit(self, record):
            # Loguru 不认识第三方库自定义的级别（如 Telethon 的跟踪日志），此时改用数值
            try:
                level: str | int = logger.level(record.levelname).name
            except ValueError:
                level = record.levelno
            # 找到调用日志的堆栈深度
            frame, depth = logging.currentframe(), 2
            while frame and frame.f_code.co_filename == logging.__file__:
                frame = frame.f_back
                depth += 1
            logger.opt(depth=depth, exception=record.exc_info).log(
                level, record.getMessage()
            )

    logging.getLogger("httpx2").setLevel(logging.WARNING)
    logging.getLogger("httpcore2").setLevel(logging.WARNING)

    logging.basicConfig(handlers=[InterceptHandler()], level=0, force=True)
    loggers_to_silence = [
        "uvicorn",
        "uvicorn.access",
        "uvicorn.error",
        "fastapi",
        "httpx2",
    ]
    for log_name in loggers_to_silence:
        _logger = logging.getLogger(log_name)
        _logger.handlers = [InterceptHandler()]
        _logger.propagate = False
