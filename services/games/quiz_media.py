"""影视片库竞猜：NSFW 排除抽题、Pillow 渐进模糊图、简介脱敏与片名标准化匹配。"""

from __future__ import annotations

import asyncio
import io
import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from typing import Any

import httpx2
from loguru import logger
from PIL import Image, ImageFilter

from core.config import genre_mapping
from core.randomness import choices
from models.orm import MEDIA_SERVER_TYPES, ServerInstance
from services.accounts.base import split_ids

# 规范化片名时移除的标点与装饰括号集合
_TITLE_PUNCT_RE = re.compile(
    r"[\s《》〈〉「」『』【】\[\]()（）{}.,，。!！?？:：;；'\"“”‘’\-—_·•~～/\\|+]+"
)
# 排除音频/照片/电子书等非影视类媒体库
_EXCLUDED_COLLECTION_TYPES = {"music", "audiobooks", "books", "homevideos", "photos"}
_DETAIL_FIELDS = "Overview,ProductionYear,Genres,People,OriginalTitle,ProviderIds"
# 避开最近多少道题出过的影片
RECENT_QUIZ_LIMIT = 200
# 除去可能出过的，每次至少再列出多少部供挑选
_SPARE_ITEMS = 15
# 图片缺失或损坏时，同一个媒体库最多再换几部
_MAX_ATTEMPTS = 5
_LIST_TIMEOUT_SECONDS = 15
# 服务器设置变更时客户端会被关闭，此后的请求抛出 RuntimeError
_REQUEST_ERRORS = (httpx2.HTTPError, ValueError, RuntimeError)


@dataclass(slots=True)
class QuizMediaCandidate:
    """经过 NSFW 过滤与取图验证的影视片库竞猜题面。"""

    server_id: int
    server_name: str
    item_id: str
    title: str
    original_title: str
    accepted_titles: list[str]
    media_type_label: str
    year: int | None
    genres: list[str]
    overview: str
    people: list[str]
    image_bytes: bytes


def normalize_quiz_title(text: str) -> str:
    """将用户输入或影片标题标准化（全半角折叠、小写化并剔除空白与常见标点）。"""
    if not text:
        return ""
    nfkc = unicodedata.normalize("NFKC", text).strip().lower()
    return _TITLE_PUNCT_RE.sub("", nfkc)


def is_quiz_answer_match(guess: str, accepted_titles: Sequence[str]) -> bool:
    """判断群内发言是否精准命中任意一个允许的片名（中文名、原名或别名）。"""
    norm_guess = normalize_quiz_title(guess)
    if not norm_guess:
        return False
    for title in accepted_titles:
        norm_target = normalize_quiz_title(title)
        if not norm_target:
            continue
        if len(norm_guess) < 2 and len(norm_target) >= 2:
            continue
        if norm_guess == norm_target:
            return True
    return False


def mask_overview(overview: str, titles: Sequence[str], max_len: int = 140) -> str:
    """对剧情简介中的片名与原名进行脱敏遮盖并截断长度。"""
    cleaned = " ".join((overview or "").split()).strip()
    if not cleaned:
        return "暂无剧情简介"
    masked = cleaned
    for title in sorted(
        {t.strip() for t in titles if t and len(t.strip()) >= 2},
        key=len,
        reverse=True,
    ):
        masked = re.sub(re.escape(title), "「◯◯」", masked, flags=re.IGNORECASE)
    if len(masked) > max_len:
        masked = masked[:max_len].rstrip() + "…"
    return masked


def build_title_mask_hint(title: str) -> str:
    """生成第 3 阶段线索的片名字数与首字提示（如 ``《星◯◯◯》（共 4 字）``）。"""
    stripped = (title or "").strip()
    if not stripped:
        return "暂无字数提示"
    compact = re.sub(r"\s+", "", stripped)
    if len(compact) <= 1:
        return f"《{compact}》（共 1 字）"
    masked = compact[0] + "◯" * (len(compact) - 1)
    return f"《{masked}》（共 {len(compact)} 字）"


def _decode_image(raw_bytes: bytes) -> None:
    """完整解码图片，数据损坏或被截断时抛出异常。"""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img.load()


def render_quiz_image(
    raw_bytes: bytes, *, blur_radius: float, filename: str = "quiz.jpg"
) -> io.BytesIO:
    """使用 Pillow 将剧照/海报缩放并按指定半径执行高斯模糊，返回可直接上传的字节流。"""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        rgb = img.convert("RGB")
        max_w = 800
        if rgb.width > max_w:
            ratio = max_w / float(rgb.width)
            rgb = rgb.resize(
                (max_w, max(1, int(rgb.height * ratio))),
                Image.Resampling.LANCZOS,
            )
        if blur_radius > 0:
            rgb = rgb.filter(ImageFilter.GaussianBlur(radius=blur_radius))
        buf = io.BytesIO()
        rgb.save(buf, format="JPEG", quality=85)
        buf.seek(0)
        buf.name = filename
        return buf


def _translate_genres(raw_genres: Sequence[Any] | None) -> list[str]:
    """将 Emby/Jellyfin 返回的题材标签映射为易读中文（保留最多 3 个）。"""
    result: list[str] = []
    for g in raw_genres or ():
        label = str(genre_mapping.get(g, g)).strip()
        if label and label not in result:
            result.append(label)
        if len(result) >= 3:
            break
    return result


def _extract_people_names(raw_people: Sequence[Any] | None) -> list[str]:
    """提取影片的主要演职员名单（最多 4 位，优先导演与主演）。"""
    names: list[str] = []
    for person in raw_people or ():
        name = str(person.get("Name") or "").strip()
        if name and name not in names:
            names.append(name)
        if len(names) >= 4:
            break
    return names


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
class _Pool:
    """一个可以出题的媒体库；``library_id`` 为空表示整台服务器。"""

    server: ServerInstance
    client: Any
    library_id: str | None
    nsfw: _NsfwRules
    size: int = 0


async def _query_items(client: Any, params: dict[str, Any]) -> dict[str, Any]:
    """查询影片与剧集的原始数据，失败时返回空字典（客户端已记录原因）。"""
    try:
        result = await client.get(
            "/Items",
            parser=lambda data: data if isinstance(data, dict) else {},
            params={"Recursive": "true", **params},
        )
    except _REQUEST_ERRORS:
        return {}
    return result or {}


async def _list_server_pools(client: Any, server: ServerInstance) -> list[_Pool]:
    """列出一台服务器上可以出题的媒体库及其影片数量。

    遵循 ADR-0006 的失败即关闭原则：设置了 NSFW 媒体库却读取不到媒体库列表时，
    无法判断哪些可以出题，因此整台服务器都不用。
    """
    nsfw_ids = frozenset(split_ids(server.nsfw_library_ids))
    nsfw_sub_ids = frozenset(split_ids(server.nsfw_sub_library_ids))
    try:
        libraries = await client.get_libraries()
    except _REQUEST_ERRORS:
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

    async def measure(library_id: str | None) -> _Pool:
        pool = _Pool(server, client, library_id, rules)
        result = await _query_items(client, _pool_params(pool) | {"Limit": 1})
        size = result.get("TotalRecordCount")
        return replace(pool, size=size if isinstance(size, int) else 0)

    pools = await asyncio.gather(*(measure(library_id) for library_id in library_ids))
    return [pool for pool in pools if pool.size > 0]


async def _list_pools(
    servers: Sequence[ServerInstance], media_clients: dict[int, Any]
) -> list[_Pool]:
    """列出全部可以出题的媒体库；过久没有回应的服务器本次不参与，避免拖住开局。"""

    async def list_or_skip(server: ServerInstance) -> list[_Pool]:
        try:
            async with asyncio.timeout(_LIST_TIMEOUT_SECONDS):
                return await _list_server_pools(media_clients[server.id], server)
        except TimeoutError:
            logger.warning("服务器 {} 响应过慢，本次竞猜不从中出题", server.name)
            return []

    return [
        pool
        for pools in await asyncio.gather(*(list_or_skip(srv) for srv in servers))
        for pool in pools
    ]


def _pool_params(pool: _Pool) -> dict[str, Any]:
    params: dict[str, Any] = {"IncludeItemTypes": "Movie,Series"}
    if pool.library_id is not None:
        params["ParentId"] = pool.library_id
    return params


async def _list_random_items(pool: _Pool, limit: int) -> list[dict[str, Any]]:
    """从媒体库中随机列出若干部影片，已排除 NSFW 内容。"""
    result = await _query_items(
        pool.client,
        _pool_params(pool)
        | {
            "SortBy": "Random",
            "Limit": limit,
            "Fields": "OriginalTitle,Path,ParentId",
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


def _title_keys(titles: Iterable[Any]) -> set[str]:
    return {normalize_quiz_title(str(title or "")) for title in titles} - {""}


def _index_recent_titles(recent_titles: Iterable[Sequence[str]]) -> dict[str, int]:
    """片名对应距今多少题，数值越小越近。"""
    ages: dict[str, int] = {}
    for age, titles in enumerate(recent_titles):
        for key in _title_keys(titles):
            ages.setdefault(key, age)
    return ages


async def _load_image(client: Any, item_id: str) -> bytes | None:
    """取得可以正常解码的剧照，没有剧照时用海报。"""
    for image_type in ("Backdrop", "Primary"):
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


async def _list_aliases(tmdb_client: Any, item: dict[str, Any]) -> list[str]:
    """影片在 TMDB 上的中英文名称；没有配置 TMDB 或查询失败时为空。"""
    provider_ids = item.get("ProviderIds") or {}
    tmdb_id = str(provider_ids.get("Tmdb") or provider_ids.get("tmdb") or "").strip()
    if tmdb_client is None or not tmdb_id.isdecimal():
        return []
    try:
        detail = (
            await tmdb_client.get_movie_details(int(tmdb_id))
            if item.get("Type") == "Movie"
            else await tmdb_client.get_tv_series_details(int(tmdb_id))
        )
    except _REQUEST_ERRORS:
        return []
    fields = ("title", "original_title", "name", "original_name")
    return [str(getattr(detail, field, None) or "").strip() for field in fields]


async def _build_candidate(
    pool: _Pool, item_id: str, tmdb_client: Any
) -> QuizMediaCandidate | None:
    """补齐出题所需的图片、简介与别名；没有可用的图片时返回 ``None``。"""
    image = await _load_image(pool.client, item_id)
    if image is None:
        return None
    result = await _query_items(pool.client, {"Ids": item_id, "Fields": _DETAIL_FIELDS})
    items = result.get("Items")
    if not items:
        return None
    item: dict[str, Any] = items[0]
    title = str(item.get("Name") or "").strip()
    original_title = str(item.get("OriginalTitle") or "").strip()
    aliases = await _list_aliases(tmdb_client, item)
    year = item.get("ProductionYear")
    return QuizMediaCandidate(
        server_id=pool.server.id,
        server_name=pool.server.name,
        item_id=item_id,
        title=title,
        original_title=original_title,
        accepted_titles=list(
            dict.fromkeys(name for name in (title, original_title, *aliases) if name)
        ),
        media_type_label="电影" if item.get("Type") == "Movie" else "剧集",
        year=year if isinstance(year, int) and year > 1800 else None,
        genres=_translate_genres(item.get("Genres")),
        overview=str(item.get("Overview") or "").strip(),
        people=_extract_people_names(item.get("People")),
        image_bytes=image,
    )


async def pick_quiz_media_candidate(
    *,
    servers: Sequence[ServerInstance],
    media_clients: dict[int, Any],
    allowed_server_ids: Sequence[int] = (),
    tmdb_client: Any = None,
    recent_titles: Sequence[Sequence[str]] = (),
) -> QuizMediaCandidate | None:
    """随机抽取一部影片出题，避开 NSFW 内容与最近出过的影片。

    每部影片被抽中的机会大致相同：先按影片数量选媒体库，再从中随机抽取，
    否则只有几部影片的小库会反复出现。全部出过时，优先用最久没出的。

    Args:
        servers: 全部已启用的服务器。
        media_clients: 已连接的媒体服务器客户端。
        allowed_server_ids: 只从这些服务器出题，为空时不限制。
        tmdb_client: 用于补充中英文别名，可以没有。
        recent_titles: 最近每道题的片名与别名，从新到旧。

    Returns:
        题目；没有可用的影片或图片时返回 ``None``。
    """
    pools = await _list_pools(
        [
            server
            for server in servers
            if server.is_enabled
            and server.server_type in MEDIA_SERVER_TYPES
            and server.id in media_clients
            and (not allowed_server_ids or server.id in allowed_server_ids)
        ],
        media_clients,
    )
    ages = _index_recent_titles(recent_titles)
    # 比最近出过的题多列一些，只要库里还有没出过的影片就一定能抽到
    limit = len(recent_titles) + _SPARE_ITEMS
    asked: list[tuple[int, _Pool, str]] = []
    while pools:
        pool = choices(pools, [candidate.size for candidate in pools])[0]
        pools.remove(pool)
        attempts = 0
        for item in await _list_random_items(pool, limit):
            keys = _title_keys((item["Name"], item.get("OriginalTitle")))
            age = min((ages[key] for key in keys if key in ages), default=None)
            if age is not None:
                asked.append((age, pool, item["Id"]))
            elif attempts < _MAX_ATTEMPTS:
                attempts += 1
                if candidate := await _build_candidate(pool, item["Id"], tmdb_client):
                    return candidate

    asked.sort(key=lambda entry: entry[0], reverse=True)
    for _, pool, item_id in asked[:_MAX_ATTEMPTS]:
        if candidate := await _build_candidate(pool, item_id, tmdb_client):
            return candidate
    return None
