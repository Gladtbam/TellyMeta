import asyncio
from abc import abstractmethod
from collections.abc import Awaitable, Callable
from time import monotonic
from typing import Any, Literal, TypeVar, overload

import httpx2
from loguru import logger
from pydantic import BaseModel, TypeAdapter, ValidationError

T = TypeVar("T", bound=BaseModel)
T_parser = TypeVar("T_parser")

USER_AGENT = "TellyMeta/1.0"

# (操作, 状态码, 错误信息, 是否整个服务不可用)
RequestErrorHook = Callable[[str, int | None, str, bool], Awaitable[None]]
RequestRecoveredHook = Callable[[str], Awaitable[None]]


_IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


def list_parser[ItemT](item_type: type[ItemT]) -> Callable[[Any], list[ItemT]]:
    """构造将 JSON 数组响应校验为 ``list[item_type]`` 的解析回调。"""
    return TypeAdapter(list[item_type]).validate_python  # type: ignore


def is_cloudflare_block(response: httpx2.Response) -> bool:
    """判断 403 响应是否来自 Cloudflare 拦截页（此时重新登录或重试均无意义）。"""
    if response.status_code != 403:
        return False
    body = response.text.lower()
    return "cloudflare" in body or "just a moment" in body


class RateLimiter:
    """速率限制器"""

    def __init__(self, rate: int, per: float = 1.0):
        self.rate = rate
        self.per = per
        self.allowance = rate
        self.last_check = monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self, amount: float = 1.0):
        async with self._lock:
            current = monotonic()
            time_passed = current - self.last_check
            self.last_check = current
            self.allowance += time_passed * (self.rate / self.per)

            if self.allowance > self.rate:
                self.allowance = self.rate

            if self.allowance < amount:
                wait_time = (amount - self.allowance) * (self.per / self.rate)
                if wait_time > 0:
                    await asyncio.sleep(wait_time)
                # 等待期间产生的配额已用于本次请求，须从此刻重新计时，否则实际速率会翻倍
                self.last_check = monotonic()
                self.allowance = 0.0
            else:
                self.allowance -= amount


class BaseClient:
    """HTTP 客户端基类，提供通用的请求发送、重试与响应解析能力"""

    def __init__(
        self,
        client: httpx2.AsyncClient,
        *,
        on_request_error: RequestErrorHook | None = None,
        on_request_recovered: RequestRecoveredHook | None = None,
    ):
        """初始化 HTTP 客户端基类。

        Args:
            client: 底层异步 HTTP 客户端实例。
            on_request_error: 请求连续失败或返回异常状态码时的异步告警回调。
            on_request_recovered: 故障恢复后首次成功响应时的异步恢复回调。
        """
        self._client = client
        self._on_request_error: RequestErrorHook | None = on_request_error
        self._on_request_recovered: RequestRecoveredHook | None = on_request_recovered
        self._is_service_down = False

    def set_request_hooks(
        self,
        *,
        on_request_error: RequestErrorHook | None = None,
        on_request_recovered: RequestRecoveredHook | None = None,
    ) -> None:
        """绑定或替换外部请求异常与恢复回调钩子。

        Args:
            on_request_error: 请求失败后触发的异步回调 ``(operation, status_code, error_message, service_down)``。
            on_request_recovered: 故障后首次恢复正常响应时触发的异步回调 ``(operation)``。
        """
        self._on_request_error = on_request_error
        self._on_request_recovered = on_request_recovered

    async def _notify_request_error(
        self,
        *,
        operation: str,
        status_code: int | None,
        error_message: str,
        service_down: bool,
    ) -> None:
        """安全触发错误钩子（吞掉钩子自身异常，避免掩盖原始业务错误）。

        仅当 ``service_down`` 表明整个服务不可用时才进入故障态并在之后发出恢复通知；单个接口
        报错时其它接口仍会成功，若也计入故障态会反复发出“异常 / 恢复”。
        """
        if service_down:
            self._is_service_down = True
        if self._on_request_error is None:
            return
        try:
            await self._on_request_error(
                operation, status_code, error_message, service_down
            )
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning("执行客户端请求错误钩子失败: {}", exc)

    async def _notify_request_recovered(self, *, operation: str) -> None:
        """若此前处于故障态则复位并触发一次恢复钩子。"""
        if not self._is_service_down:
            return
        # 先复位状态再 await，避免并发请求同时成功时重复发射恢复通知
        self._is_service_down = False
        if self._on_request_recovered is None:
            return
        try:
            await self._on_request_recovered(operation)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning("执行客户端请求恢复钩子失败: {}", exc)

    async def close(self):
        """关闭HTTP客户端连接"""
        if self._client:
            await self._client.aclose()

    async def _notify_http_exception(
        self,
        operation: str,
        exc: httpx2.HTTPStatusError | httpx2.RequestError,
        *,
        suppress_auth_error: bool = False,
    ) -> None:
        """统一将超时、连接失败、5xx 或鉴权失败等 HTTP 异常分派至错误监控钩子。"""
        if not isinstance(exc, httpx2.HTTPStatusError):
            await self._notify_request_error(
                operation=operation,
                status_code=None,
                error_message=str(exc) or type(exc).__name__,
                # 能建立连接但响应过慢或本地连接池耗尽，不代表服务整体不可用
                service_down=not isinstance(
                    exc, (httpx2.ReadTimeout, httpx2.WriteTimeout, httpx2.PoolTimeout)
                ),
            )
            return

        status_code = exc.response.status_code
        is_blocked = is_cloudflare_block(exc.response)
        is_auth_error = status_code in (401, 403)
        if status_code < 500 and not is_auth_error:
            return
        if is_auth_error and suppress_auth_error and not is_blocked:
            # 即将重新登录并重试，由重试结果决定是否告警
            return
        await self._notify_request_error(
            operation=operation,
            status_code=status_code,
            error_message=f"HTTP {status_code}: {exc.response.text[:300]}",
            service_down=is_blocked or status_code in (401, 502, 503, 504),
        )

    async def _request(
        self,
        method: str,
        url: str,
        *,
        response_model: type[T] | None = None,
        parser: Callable[[Any], T_parser] | None = None,
        raw: bool = False,
        _suppress_auth_error: bool = False,
        **kwargs,
    ) -> httpx2.Response | T | T_parser | None:
        """发送HTTP请求，子类可以重写此方法以实现特定的认证逻辑
        Args:
            method (str): HTTP方法，如'GET', 'POST', 'DELETE'等。
            url (str): 请求的URL路径。
            response_model (type[T], optional): 用于验证响应数据的Pydantic模型类。
            parser (Callable[[Any], T_parser], optional): 自定义响应 JSON 解析回调，优先级高于 ``response_model``。
            raw (bool): 为 True 时直接返回原始 ``httpx2.Response`` 对象。
            _suppress_auth_error (bool): 为 True 时由子类先行尝试 401/403 重登录后再决定是否触发异常钩子。
            **kwargs: 传递给httpx请求方法的其他参数，如params, json, headers等。
        Returns:
            httpx2.Response | T | T_parser | None: 依参数返回原始响应、自定义解析结果、校验模型实例或 None。
        """
        if self._client is None:
            raise RuntimeError("HTTP 客户端未初始化。首先调用 login()。")

        # 设置识别程序的 User-Agent
        kwargs["headers"] = {
            "User-Agent": USER_AGENT,
            **(kwargs.get("headers") or {}),
        }

        max_retries = 3
        operation = f"{method.upper()} {url}"

        for attempt in range(max_retries + 1):
            try:
                response = await self._client.request(method, url, **kwargs)

                if is_cloudflare_block(response):
                    logger.error(
                        "HTTP 错误 403：请求被 Cloudflare 拦截。这通常是因为站点启用了 WAF 机器人检测或“我在受攻击”模式。"
                    )
                    logger.error("URL: {}", url)
                    logger.error(
                        "提示：请尝试将运行该程序的服务器 IP 加入站点的 Cloudflare 白名单。"
                    )

                response.raise_for_status()
                if response_model and parser:
                    raise ValueError("response_model 和 parser 不能同时使用")

                await self._notify_request_recovered(operation=operation)

                if raw:
                    return response
                if response.status_code == 204 or not response.content:
                    return None

                data = response.json()

                if parser is not None:
                    return parser(data)

                if response_model is not None:
                    return response_model.model_validate(data)
                return None

            except ValidationError as e:
                logger.error("响应验证错误: {}", repr(e.errors()))
                raise
            except httpx2.TimeoutException as e:
                # 写请求在读超时后可能已被服务端执行，仅在确定未发出时才重试
                retryable = method.upper() in _IDEMPOTENT_METHODS or isinstance(
                    e, (httpx2.ConnectTimeout, httpx2.PoolTimeout)
                )
                if attempt == max_retries or not retryable:
                    logger.error("请求超时（已重试{}次）：{}", attempt, e)
                    await self._notify_http_exception(operation, e)
                    raise
                logger.warning(
                    t"请求超时，正在进行第 {attempt + 1}/{max_retries} 次重试... URL: {url}"
                )
                await asyncio.sleep(1)
            except httpx2.HTTPStatusError as e:
                if not is_cloudflare_block(e.response):
                    # 折叠多行错误响应体中的空白字符，避免日志检索时仅截获首行 "{"
                    response_preview = " ".join(e.response.text.split())[:500]
                    logger.error(
                        "HTTP 错误（{}）：{} - {}",
                        operation,
                        e.response.status_code,
                        response_preview,
                    )
                await self._notify_http_exception(
                    operation, e, suppress_auth_error=_suppress_auth_error
                )
                raise
            except httpx2.RequestError as e:
                logger.error("请求错误（{}）：{}", operation, e)
                await self._notify_http_exception(operation, e)
                raise
            except Exception as e:  # pylint: disable=broad-exception-caught
                logger.error("未知错误（{}）：{}", operation, e)
                raise

        return None

    @overload
    async def get(
        self,
        url: str,
        *,
        response_model: None = None,
        parser: None = None,
        raw: Literal[False] = False,
        **kwargs,
    ) -> None: ...

    @overload
    async def get(
        self,
        url: str,
        *,
        response_model: type[T],
        parser: None = None,
        raw: Literal[False] = False,
        **kwargs,
    ) -> T | None: ...

    @overload
    async def get(
        self,
        url: str,
        *,
        response_model: None = None,
        parser: Callable[[Any], T_parser],
        raw: Literal[False] = False,
        **kwargs,
    ) -> T_parser | None: ...

    @overload
    async def get(
        self,
        url: str,
        *,
        response_model: None = None,
        parser: None = None,
        raw: Literal[True],
        **kwargs,
    ) -> httpx2.Response: ...

    async def get(
        self,
        url: str,
        *,
        response_model: type[T] | None = None,
        parser: Callable[[Any], T_parser] | None = None,
        raw: bool = False,
        **kwargs,
    ) -> httpx2.Response | T | T_parser | None:
        """发送GET请求"""
        return await self._request(
            "GET", url, response_model=response_model, parser=parser, raw=raw, **kwargs
        )

    @overload
    async def post(
        self,
        url: str,
        *,
        response_model: None = None,
        parser: None = None,
        raw: Literal[False] = False,
        **kwargs,
    ) -> None: ...

    @overload
    async def post(
        self,
        url: str,
        *,
        response_model: type[T],
        parser: None = None,
        raw: Literal[False] = False,
        **kwargs,
    ) -> T | None: ...

    @overload
    async def post(
        self,
        url: str,
        *,
        response_model: None = None,
        parser: Callable[[Any], T_parser],
        raw: Literal[False] = False,
        **kwargs,
    ) -> T_parser | None: ...

    @overload
    async def post(
        self,
        url: str,
        *,
        response_model: None = None,
        parser: None = None,
        raw: Literal[True],
        **kwargs,
    ) -> httpx2.Response: ...

    async def post(
        self,
        url: str,
        *,
        response_model: type[T] | None = None,
        parser: Callable[[Any], T_parser] | None = None,
        raw: bool = False,
        **kwargs,
    ) -> httpx2.Response | T | T_parser | None:
        """发送POST请求"""
        return await self._request(
            "POST", url, response_model=response_model, parser=parser, raw=raw, **kwargs
        )

    @overload
    async def delete(
        self,
        url: str,
        *,
        response_model: None = None,
        parser: None = None,
        raw: Literal[False] = False,
        **kwargs,
    ) -> None: ...

    @overload
    async def delete(
        self,
        url: str,
        *,
        response_model: type[T],
        parser: None = None,
        raw: Literal[False] = False,
        **kwargs,
    ) -> T | None: ...

    @overload
    async def delete(
        self,
        url: str,
        *,
        response_model: None = None,
        parser: Callable[[Any], T_parser],
        raw: Literal[False] = False,
        **kwargs,
    ) -> T_parser | None: ...

    @overload
    async def delete(
        self,
        url: str,
        *,
        response_model: None = None,
        parser: None = None,
        raw: Literal[True],
        **kwargs,
    ) -> httpx2.Response: ...

    async def delete(
        self,
        url: str,
        *,
        response_model: type[T] | None = None,
        parser: Callable[[Any], T_parser] | None = None,
        raw: bool = False,
        **kwargs,
    ) -> httpx2.Response | T | T_parser | None:
        """发送DELETE请求"""
        return await self._request(
            "DELETE",
            url,
            response_model=response_model,
            parser=parser,
            raw=raw,
            **kwargs,
        )


class AuthenticatedClient(BaseClient):
    def __init__(
        self,
        client: httpx2.AsyncClient,
        *,
        on_request_error: RequestErrorHook | None = None,
        on_request_recovered: RequestRecoveredHook | None = None,
    ):
        """初始化支持自动重登录的认证客户端基类。

        Args:
            client: 底层异步 HTTP 客户端实例。
            on_request_error: 请求失败时的异步异常钩子。
            on_request_recovered: 故障恢复时的异步恢复钩子。
        """
        super().__init__(
            client,
            on_request_error=on_request_error,
            on_request_recovered=on_request_recovered,
        )
        self._is_logged_in = False
        self._login_lock = asyncio.Lock()
        self._max_retries = 1  # 最大重试次数

    @abstractmethod
    async def _login(self):
        """子类必须实现登录逻辑"""
        raise NotImplementedError("子类必须实现 _login 方法")

    @abstractmethod
    async def _apply_auth(self):
        """子类可以重写此方法以应用特定的认证头"""
        raise NotImplementedError("子类必须实现 _apply_auth 方法")

    async def check_connection(self) -> None:
        """确认地址与凭据可用，否则抛出异常；供保存服务器配置时即时校验。"""
        await self.login()

    async def login(self):
        async with self._login_lock:
            # 确保只有一个协程在执行登录操作
            if self._is_logged_in:
                return
            try:
                await self._login()
                self._is_logged_in = True
                logger.info("已成功登录 {}", self.__class__.__name__)
            except httpx2.HTTPStatusError as e:
                logger.error("登录失败： {}", e.response.text)
                raise
            except httpx2.RequestError as e:
                logger.error("登录期间请求错误：{}", e)
                raise
            except Exception as e:  # pylint: disable=broad-exception-caught
                logger.error("登录期间出现意外错误：{}", e)
                raise

    async def _request(
        self,
        method: str,
        url: str,
        *,
        response_model: type[T] | None = None,
        parser: Callable[[Any], T_parser] | None = None,
        raw: bool = False,
        _retry: int = 0,
        **kwargs,
    ) -> httpx2.Response | T | T_parser | None:
        """自动登录逻辑"""
        if not self._is_logged_in:
            await self.login()

        # 确保请求头中包含认证信息
        auth_headers = await self._apply_auth()
        if auth_headers:
            kwargs["headers"] = {**kwargs.get("headers", {}), **auth_headers}
        try:
            return await super()._request(
                method,
                url,
                response_model=response_model,
                parser=parser,
                raw=raw,
                _suppress_auth_error=(_retry < self._max_retries),
                **kwargs,
            )
        except httpx2.HTTPStatusError as e:
            if e.response.status_code in (401, 403):
                # 如果是 Cloudflare 拦截，则不应尝试重新登录
                if is_cloudflare_block(e.response):
                    raise

                if _retry >= self._max_retries:
                    logger.error("达到最大重试次数，无法重新登录")
                    raise

                logger.warning("会话已过期，重新登录")
                self._is_logged_in = False
                await self.login()

                auth_headers = await self._apply_auth()
                if auth_headers:
                    kwargs["headers"] = {**kwargs.get("headers", {}), **auth_headers}
                return await self._request(
                    method,
                    url,
                    response_model=response_model,
                    parser=parser,
                    raw=raw,
                    _retry=_retry + 1,
                    **kwargs,
                )

            raise
