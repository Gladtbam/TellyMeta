"""当前运行的应用实例，供定时任务等拿不到请求上下文的代码使用。"""

from fastapi import FastAPI

_current_app: FastAPI | None = None


def set_current_app(app: FastAPI | None) -> None:
    """登记当前应用；由启动流程调用。"""
    global _current_app  # noqa: PLW0603
    _current_app = app


def find_current_app() -> FastAPI | None:
    """返回当前应用；尚未启动时返回 ``None``。"""
    return _current_app


def get_current_app() -> FastAPI:
    """返回当前应用。

    Raises:
        RuntimeError: 应用尚未启动。
    """
    if _current_app is None:
        raise RuntimeError("应用尚未启动")
    return _current_app
