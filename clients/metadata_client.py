import asyncio
from collections.abc import Awaitable, Callable
from typing import ClassVar, override

import httpx2
from loguru import logger
from pydantic import BaseModel

from clients.base_client import AuthenticatedClient, RateLimiter
from repositories.cache_repo import ApiCacheRepository

_MAX_RATE_LIMIT_RETRIES = 5


class MetadataClient(AuthenticatedClient):
    """TMDB / TVDB 公共客户端：本地限速、404 视为缺失、429 按 Retry-After 有限重试。"""

    source_name: ClassVar[str]
    requests_per_second: ClassVar[int]

    # 404 表示没有收录，429 会等待后重试
    handled_statuses = frozenset({404, 429})

    def __init__(self, client: httpx2.AsyncClient, api_key: str) -> None:
        super().__init__(client)
        self.api_key = api_key
        self._limiter = RateLimiter(rate=self.requests_per_second, per=1.0)

    @property
    @override
    def _log_name(self) -> str:
        return self.source_name

    async def _request(self, *args, **kwargs):
        """附加限速与 404 / 429 处理；连续触发 429 超过上限时抛出最后一次异常。"""
        for attempt in range(_MAX_RATE_LIMIT_RETRIES + 1):
            await self._limiter.acquire()
            try:
                return await super()._request(*args, **kwargs)
            except httpx2.HTTPStatusError as e:
                if e.response.status_code == 404:
                    logger.debug(
                        "{} 资源未找到 (404): {}", self.source_name, e.request.url
                    )
                    return None
                if e.response.status_code != 429 or attempt == _MAX_RATE_LIMIT_RETRIES:
                    raise
                logger.warning(
                    "{} 速率限制已触发 (429)，等待后重试 ({}/{})。URL: {}",
                    self.source_name,
                    attempt + 1,
                    _MAX_RATE_LIMIT_RETRIES,
                    e.request.url,
                )
                retry_after = e.response.headers.get("Retry-After")
                try:
                    sleep_time = int(retry_after) + 1 if retry_after else 1
                except ValueError:
                    sleep_time = 1
                await asyncio.sleep(sleep_time)
        return None


async def fetch_with_cache[ModelT: BaseModel](
    key: str,
    model: type[ModelT],
    ttl: int,
    fetch: Callable[[], Awaitable[ModelT | None]],
) -> ModelT | None:
    """优先读取缓存；未命中时执行 ``fetch`` 并仅缓存非空结果。"""
    cached = await ApiCacheRepository.get(key, model)
    if isinstance(cached, model):
        logger.debug("缓存命中：{}", key)
        return cached
    result = await fetch()
    if result:
        await ApiCacheRepository.set(key, result, ttl)
    return result
