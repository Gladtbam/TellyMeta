"""影视片库竞猜：抽题、渐进模糊图、简介脱敏与片名匹配。"""

from __future__ import annotations

import io
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageFilter

from core.config import genre_mapping
from core.randomness import choices
from models.orm import ServerInstance
from services.games.library import (
    REQUEST_ERRORS,
    Pool,
    index_recent_titles,
    label_kind,
    list_pools,
    list_random_items,
    load_image,
    normalize_title,
    query_items,
    read_year,
    title_keys,
)

_DETAIL_FIELDS = "Overview,ProductionYear,Genres,People,OriginalTitle,ProviderIds"
# 避开最近多少道题出过的影片
RECENT_QUIZ_LIMIT = 200
# 除去可能出过的，每次至少再列出多少部供挑选
_SPARE_ITEMS = 15
# 图片缺失或损坏时，同一个媒体库最多再换几部
_MAX_ATTEMPTS = 5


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


def is_quiz_answer_match(guess: str, accepted_titles: Sequence[str]) -> bool:
    """判断群内发言是否精准命中任意一个允许的片名（中文名、原名或别名）。"""
    norm_guess = normalize_title(guess)
    if not norm_guess:
        return False
    for title in accepted_titles:
        norm_target = normalize_title(title)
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
    except REQUEST_ERRORS:
        return []
    fields = ("title", "original_title", "name", "original_name")
    return [str(getattr(detail, field, None) or "").strip() for field in fields]


async def _build_candidate(
    pool: Pool, item_id: str, tmdb_client: Any
) -> QuizMediaCandidate | None:
    """补齐出题所需的图片、简介与别名；没有可用的图片时返回 ``None``。"""
    image = await load_image(pool.client, item_id)
    if image is None:
        return None
    result = await query_items(pool.client, {"Ids": item_id, "Fields": _DETAIL_FIELDS})
    items = result.get("Items")
    if not items:
        return None
    item: dict[str, Any] = items[0]
    title = str(item.get("Name") or "").strip()
    original_title = str(item.get("OriginalTitle") or "").strip()
    aliases = await _list_aliases(tmdb_client, item)
    return QuizMediaCandidate(
        server_id=pool.server.id,
        server_name=pool.server.name,
        item_id=item_id,
        title=title,
        original_title=original_title,
        accepted_titles=list(
            dict.fromkeys(name for name in (title, original_title, *aliases) if name)
        ),
        media_type_label=label_kind(item),
        year=read_year(item),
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
    pools = await list_pools(servers, media_clients, allowed_server_ids)
    ages = index_recent_titles(recent_titles)
    # 比最近出过的题多列一些，只要库里还有没出过的影片就一定能抽到
    limit = len(recent_titles) + _SPARE_ITEMS
    asked: list[tuple[int, Pool, str]] = []
    while pools:
        pool = choices(pools, [candidate.size for candidate in pools])[0]
        pools.remove(pool)
        attempts = 0
        for item in await list_random_items(pool, limit):
            keys = title_keys((item["Name"], item.get("OriginalTitle")))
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
