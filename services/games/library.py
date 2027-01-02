"""从媒体库随机选片：竞猜、排序和翻牌共用，已排除 NSFW 内容。"""

from __future__ import annotations

import asyncio
import io
import re
import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace
from itertools import islice
from typing import Any

import httpx2
from loguru import logger
from PIL import Image

from core.randomness import choices
from models.orm import MEDIA_SERVER_TYPES, ServerInstance
from services.accounts.base import split_ids

# 规范化片名时移除的标点与装饰括号集合
_TITLE_PUNCT_RE = re.compile(
    r"[\s《》〈〉「」『』【】\[\]()（）{}.,，。!！?？:：;；'\"“”‘’\-—_·•~～/\\|+]+"
)
# 排除音频/照片/电子书等非影视类媒体库
_EXCLUDED_COLLECTION_TYPES = {"music", "audiobooks", "books", "homevideos", "photos"}
_LIST_TIMEOUT_SECONDS = 15
# 挑选海报时每个媒体库列出多少部
_POSTER_ITEMS = 60
# 服务器设置变更时客户端会被关闭，此后的请求抛出 RuntimeError
REQUEST_ERRORS = (httpx2.HTTPError, ValueError, RuntimeError)


def normalize_title(text: str) -> str:
    """将用户输入或影片标题标准化（全半角折叠、小写化并剔除空白与常见标点）。"""
    if not text:
        return ""
    nfkc = unicodedata.normalize("NFKC", text).strip().lower()
    return _TITLE_PUNCT_RE.sub("", nfkc)


def _decode_image(raw_bytes: bytes) -> None:
    """完整解码图片，数据损坏或被截断时抛出异常。"""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.load()


@dataclass(frozen=True, slots=True)
class _NsfwRules:
    """一台服务器上不能用来出题的媒体库、子目录与路径。"""

    library_ids: frozenset[str]
    sub_library_ids: frozenset[str]
    paths: frozenset[str]

    def matches(self, item: dict[str, Any]) -> bool:
        parent_id = str(item.get("ParentId") or "").strip()
        if parent_id in self.library_ids or parent_id in self.sub_library_ids:
            return True
        path = str(item.get("Path") or "").strip()
        return any(blocked in path for blocked in self.paths | self.sub_library_ids)


@dataclass(frozen=True, slots=True)
class Pool:
    """一个可以出题的媒体库；``library_id`` 为空表示整台服务器。"""

    server: ServerInstance
    client: Any
    library_id: str | None
    nsfw: _NsfwRules
    size: int = 0


async def query_items(client: Any, params: dict[str, Any]) -> dict[str, Any]:
    """查询影片与剧集的原始数据，失败时返回空字典（客户端已记录原因）。"""
    try:
        result = await client.get(
            "/Items",
            parser=lambda data: data if isinstance(data, dict) else {},
            params={"Recursive": "true", **params},
        )
    except REQUEST_ERRORS:
        return {}
    return result or {}


async def _list_server_pools(client: Any, server: ServerInstance) -> list[Pool]:
    """列出一台服务器上可以出题的媒体库及其影片数量。

    遵循 ADR-0006 的失败即关闭原则：设置了 NSFW 媒体库却读取不到媒体库列表时，
    无法判断哪些可以出题，因此整台服务器都不用。
    """
    nsfw_ids = frozenset(split_ids(server.nsfw_library_ids))
    nsfw_sub_ids = frozenset(split_ids(server.nsfw_sub_library_ids))
    try:
        libraries = await client.get_libraries()
    except REQUEST_ERRORS:
        libraries = None
    if not libraries and (nsfw_ids or nsfw_sub_ids):
        return []

    library_ids: list[str | None] = [] if libraries else [None]
    nsfw_paths: set[str] = set()
    for library in libraries or ():
        item_id = (library.ItemId or "").strip()
        guid = (getattr(library, "Guid", None) or "").strip()
        if item_id in nsfw_ids or guid in nsfw_ids:
            nsfw_paths.update(
                path.strip() for path in library.Locations or () if path.strip()
            )
            continue
        kind = str(library.CollectionType or "").lower()
        if item_id and kind not in _EXCLUDED_COLLECTION_TYPES:
            library_ids.append(item_id)

    rules = _NsfwRules(nsfw_ids, nsfw_sub_ids, frozenset(nsfw_paths))

    async def measure(library_id: str | None) -> Pool:
        pool = Pool(server, client, library_id, rules)
        result = await query_items(client, _pool_params(pool) | {"Limit": 1})
        size = result.get("TotalRecordCount")
        return replace(pool, size=size if isinstance(size, int) else 0)

    pools = await asyncio.gather(*(measure(library_id) for library_id in library_ids))
    return [pool for pool in pools if pool.size > 0]


async def list_pools(
    servers: Sequence[ServerInstance],
    media_clients: dict[int, Any],
    allowed_server_ids: Sequence[int] = (),
) -> list[Pool]:
    """列出可以出题的媒体库；过久没有回应的服务器本次不参与，避免拖住开局。

    Args:
        servers: 全部已启用的服务器。
        media_clients: 已连接的媒体服务器客户端。
        allowed_server_ids: 只使用这些服务器，为空时不限制。
    """
    usable = [
        server
        for server in servers
        if server.is_enabled
        and server.server_type in MEDIA_SERVER_TYPES
        and server.id in media_clients
        and (not allowed_server_ids or server.id in allowed_server_ids)
    ]

    async def list_or_skip(server: ServerInstance) -> list[Pool]:
        try:
            async with asyncio.timeout(_LIST_TIMEOUT_SECONDS):
                return await _list_server_pools(media_clients[server.id], server)
        except TimeoutError:
            logger.warning("服务器 {} 响应过慢，本局小游戏不从中出题", server.name)
            return []

    return [
        pool
        for pools in await asyncio.gather(*(list_or_skip(srv) for srv in usable))
        for pool in pools
    ]


def _pool_params(pool: Pool) -> dict[str, Any]:
    params: dict[str, Any] = {"IncludeItemTypes": "Movie,Series"}
    if pool.library_id is not None:
        params["ParentId"] = pool.library_id
    return params


async def list_random_items(pool: Pool, limit: int) -> list[dict[str, Any]]:
    """从媒体库中随机列出若干部影片，已排除 NSFW 内容。"""
    result = await query_items(
        pool.client,
        _pool_params(pool)
        | {
            "SortBy": "Random",
            "Limit": limit,
            "Fields": "OriginalTitle,Path,ParentId,ProductionYear",
        },
    )
    return [
        item
        for item in result.get("Items") or ()
        if item.get("Id")
        and str(item.get("Name") or "").strip()
        and item.get("Type") in ("Movie", "Series")
        and not pool.nsfw.matches(item)
    ]


def title_keys(titles: Iterable[Any]) -> set[str]:
    """片名用于比较的写法；同一部影片的任意一个名称相同就算重复。"""
    return {normalize_title(str(title or "")) for title in titles} - {""}


def index_recent_titles(recent_titles: Iterable[Sequence[str]]) -> dict[str, int]:
    """片名对应距今多少题，数值越小越近。"""
    ages: dict[str, int] = {}
    for age, titles in enumerate(recent_titles):
        for key in title_keys(titles):
            ages.setdefault(key, age)
    return ages


def read_year(item: dict[str, Any]) -> int | None:
    """影片的上映年份，缺失或明显有误时返回 ``None``。"""
    year = item.get("ProductionYear")
    return year if isinstance(year, int) and year > 1800 else None


def label_kind(item: dict[str, Any]) -> str:
    """影片的类型名称。"""
    return "电影" if item.get("Type") == "Movie" else "剧集"


async def load_image(
    client: Any, item_id: str, image_types: Sequence[str] = ("Backdrop", "Primary")
) -> bytes | None:
    """按顺序取得第一张可以正常解码的图片；默认先找剧照，没有时用海报。"""
    for image_type in image_types:
        image = await client.get_item_image(item_id, image_type=image_type)
        if not image:
            continue
        try:
            # 完整解码一次：verify() 不读取像素数据，发现不了被截断的图片
            await asyncio.to_thread(_decode_image, image)
        except Exception:  # pylint: disable=broad-exception-caught
            continue
        return image
    return None


@dataclass(frozen=True, slots=True)
class Poster:
    """一部影片与它的海报。"""

    title: str
    original_title: str
    kind: str
    year: int | None
    image: bytes


def _draw_items(
    shelves: list[tuple[Pool, list[dict[str, Any]]]],
    recent: set[str],
    *,
    is_year_distinct: bool,
) -> Iterator[tuple[Pool, dict[str, Any]]]:
    """逐部抽取互不重复的影片，最近出过的排在最后。

    先按影片数量选媒体库，再取其中的下一部，使每部影片的机会大致相同。
    """
    used: set[str] = set()
    years: set[int] = set()

    def is_usable(item: dict[str, Any]) -> bool:
        keys = title_keys((item["Name"], item.get("OriginalTitle")))
        year = read_year(item)
        if keys & used or (is_year_distinct and (year is None or year in years)):
            return False
        used.update(keys)
        if year is not None:
            years.add(year)
        return True

    postponed: list[tuple[Pool, dict[str, Any]]] = []
    while shelves:
        shelf = choices(shelves, [pool.size for pool, _ in shelves])[0]
        pool, items = shelf
        if not items:
            shelves.remove(shelf)
            continue
        item = items.pop()
        if title_keys((item["Name"], item.get("OriginalTitle"))) & recent:
            postponed.append((pool, item))
        elif is_usable(item):
            yield pool, item
    for pool, item in postponed:
        if is_usable(item):
            yield pool, item


async def pick_posters(
    pools: Sequence[Pool],
    count: int,
    *,
    recent_titles: Iterable[str] = (),
    is_year_distinct: bool = False,
) -> list[Poster] | None:
    """随机选出若干部有海报的影片。

    Args:
        pools: ``list_pools`` 返回的媒体库。
        count: 需要的数量。
        recent_titles: 最近用过的片名，尽量避开；库里不够时仍会使用。
        is_year_distinct: 是否要求上映年份都已知且互不相同。

    Returns:
        恰好 ``count`` 部影片；片库里凑不够时返回 ``None``。
    """
    listed = await asyncio.gather(
        *(list_random_items(pool, _POSTER_ITEMS) for pool in pools)
    )
    drawn = _draw_items(
        list(zip(pools, listed, strict=True)),
        title_keys(recent_titles),
        is_year_distinct=is_year_distinct,
    )
    posters: list[Poster] = []
    while batch := list(islice(drawn, count - len(posters))):
        images = await asyncio.gather(
            *(load_image(pool.client, item["Id"], ("Primary",)) for pool, item in batch)
        )
        posters += [
            Poster(
                title=str(item["Name"]).strip(),
                original_title=str(item.get("OriginalTitle") or "").strip(),
                kind=label_kind(item),
                year=read_year(item),
                image=image,
            )
            for (_, item), image in zip(batch, images, strict=True)
            if image is not None
        ]
    return posters if len(posters) == count else None
