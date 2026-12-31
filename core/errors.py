"""统一 HTTP 错误定义与异常处理器"""

import httpx2
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from loguru import logger

_STATUS_CODE_MAP: dict[int, str] = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    409: "CONFLICT",
    422: "VALIDATION_ERROR",
    500: "INTERNAL_ERROR",
    503: "SERVICE_UNAVAILABLE",
}


class ApiError(HTTPException):
    """带有机器可识别错误码与面向用户说明的统一 HTTP 业务/授权异常。"""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        """初始化统一 API 异常。

        Args:
            status_code: 非 2xx HTTP 状态码。
            code: 稳定的机器可识别错误码（如 ``SERVER_NOT_FOUND``）。
            message: 面向前端用户的可读错误说明。
        """
        self.code = code
        self.message = message
        super().__init__(
            status_code=status_code,
            detail={"code": code, "message": message},
        )


def build_error_payload(code: str, message: str) -> dict[str, object]:
    """构造统一的错误响应体。

    Args:
        code: 机器可识别错误码。
        message: 面向用户的错误说明。

    Returns:
        包含 ``success``、``code``、``message`` 与兼容字段 ``detail`` 的字典。
    """
    return {
        "success": False,
        "code": code,
        "message": message,
        "detail": message,
    }


def http_error_response(exc: HTTPException) -> JSONResponse:
    """将 HTTPException 转换为统一格式的错误响应。"""
    # 兼容直接使用 HTTPException(detail="...") 或 dict detail 的路由与鉴权依赖
    default_code = _STATUS_CODE_MAP.get(exc.status_code, f"HTTP_{exc.status_code}")
    if isinstance(exc.detail, dict):
        code = str(exc.detail.get("code") or default_code)
        message = str(
            exc.detail.get("message") or exc.detail.get("detail") or "请求失败"
        )
    else:
        code = default_code
        message = str(exc.detail) if exc.detail else "请求失败"
    return JSONResponse(
        status_code=exc.status_code,
        content=build_error_payload(code, message),
        headers=exc.headers,
    )


def register_exception_handlers(app: FastAPI) -> None:
    """为 FastAPI 应用注册统一的 HTTPException 与参数校验异常处理器。

    Args:
        app: FastAPI 应用实例。
    """

    @app.exception_handler(ApiError)
    async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=build_error_payload(exc.code, exc.message),
        )

    @app.exception_handler(HTTPException)
    async def http_exception_handler(
        request: Request, exc: HTTPException
    ) -> JSONResponse:
        return http_error_response(exc)

    @app.exception_handler(httpx2.HTTPError)
    async def external_error_handler(
        request: Request, exc: httpx2.HTTPError
    ) -> JSONResponse:
        """Emby、Sonarr 等外部服务器没有正常响应。"""
        logger.warning(
            "外部服务器请求失败: {} {}: {}", request.method, request.url.path, exc
        )
        return JSONResponse(
            status_code=502,
            content=build_error_payload(
                "SERVER_UNREACHABLE", "连接服务器失败，请确认它在线后重试"
            ),
        )

    @app.exception_handler(Exception)
    async def unexpected_error_handler(
        request: Request, exc: Exception
    ) -> JSONResponse:
        """程序出错时只告诉用户稍后重试；详细原因由 Uvicorn 写入日志。"""
        logger.error("处理请求时出错: {} {}", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content=build_error_payload("INTERNAL_ERROR", "操作失败，请稍后重试"),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        # 查询串与请求体可能含激活码、密码或 API Key，日志仅保留路径与出错字段
        errors = [(error["loc"], error["type"], error["msg"]) for error in exc.errors()]
        logger.error(
            "请求参数校验失败: {} {}: {}", request.method, request.url.path, errors
        )
        # 请求模型中自定义的校验规则已写明原因，其余是格式错误，正常使用不会遇到
        reasons = [
            str(error["ctx"]["error"])
            for error in exc.errors()
            if error["type"] == "value_error" and "error" in error.get("ctx", {})
        ]
        return JSONResponse(
            status_code=422,
            content=build_error_payload(
                "VALIDATION_ERROR", "；".join(reasons) or "请求参数校验失败"
            ),
        )
