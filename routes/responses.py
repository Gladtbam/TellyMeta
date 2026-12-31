"""将业务服务的结果转换为接口响应。"""

from typing import Any

from core.errors import ApiError
from services.result import Result


def to_response(
    result: Result, code: str = "BAD_REQUEST", *, status: int = 400, **extra: Any
) -> dict[str, Any]:
    """成功时返回通用响应，``extra`` 为附加字段；失败时以错误响应返回原因。"""
    if not result.success:
        raise ApiError(status, code, result.message)
    return {"success": True, "message": result.message, **extra}
