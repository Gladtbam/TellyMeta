"""影视片库竞猜：NSFW 排除抽题、Pillow 渐进模糊图、简介脱敏与片名标准化匹配。"""

from __future__ import annotations

import asyncio
import io
import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from random import choice
from typing import Any

from loguru import logger
from PIL import Image, ImageFilter

from core.config import genre_mapping
from models.orm import MEDIA_SERVER_TYPES, ServerInstance

# 规范化片名时移除的标点与装饰括号集合
_TITLE_PUNCT_RE = re.compile(
    r"[\s《》〈〉「」『』【】\[\]()（）{}.,，。!！?？:：;；'\"“”‘’\-—_·•~～/\\|+]+"
)
# 排除音频/照片/电子书等非影视类媒体库
_EXCLUDED_COLLECTION_TYPES = {"music", "audiobooks", "books", "homevideos", "photos"}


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


def _parse_pipe_set(raw: str | None) -> set[str]:
    """解析以 ``|`` 分隔的 NSFW 媒体库或子文件夹标识集合。"""
    if not raw:
        return set()
    return {part.strip() for part in raw.split("|") if part.strip()}


def _is_item_nsfw(
    item: Any,
    *,
    nsfw_ids: set[str],
    nsfw_sub_ids: set[str],
    nsfw_paths: set[str],
) -> bool:
    """判断单个媒体条目是否命中服务器的 NSFW 媒体库、子目录或路径规则。"""
    parent_id = str(_get_attr(item, "ParentId") or "").strip()
    if parent_id and (parent_id in nsfw_ids or parent_id in nsfw_sub_ids):
        return True
    item_path = str(_get_attr(item, "Path") or "").strip()
    if item_path:
        for blocked in nsfw_paths:
            if blocked and blocked in item_path:
                return True
        for sub_id in nsfw_sub_ids:
            if sub_id and sub_id in item_path:
                return True
    return False


def _get_attr(obj: Any, key: str, default: Any = None) -> Any:
    """同时兼容 Pydantic 模型对象与普通字典的字段读取辅助函数。"""
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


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
        name = str(_get_attr(person, "Name") or "").strip()
        if name and name not in names:
            names.append(name)
        if len(names) >= 4:
            break
    return names


async def _fetch_safe_items_from_client(
    client: Any,
    server: ServerInstance,
    *,
    choice_fn: Callable[[Sequence[Any]], Any] = choice,
) -> list[Any]:
    """从单个 Emby/Jellyfin 客户端拉取排除 NSFW 媒体库后的随机影视候选列表。

    安全策略（遵循 ADR-0006 失败即关闭原则）：
    - 若服务器配置了 NSFW 媒体库或子目录，必须成功读取媒体库列表并限定在非 NSFW 库内查询；
      一旦 ``get_libraries()`` 失败或返回空，直接返回空列表绝不回退全库遍历。
    - 对真实 Emby/Jellyfin 客户端（基于 ``BaseClient``）显式传入 ``parser`` 解析 JSON，
      并通过 ``ParentId`` + ``SortBy=Random`` 直接在安全库内随机抽题。
    """
    nsfw_ids = _parse_pipe_set(server.nsfw_library_ids)
    nsfw_sub_ids = _parse_pipe_set(server.nsfw_sub_library_ids)
    has_nsfw_config = bool(nsfw_ids or nsfw_sub_ids)
    nsfw_paths: set[str] = set()
    safe_parent_ids: list[str] = []

    get_libs: Any = getattr(client, "get_libraries", None)
    libs_loaded = False
    if get_libs is not None:
        try:
            libs = await get_libs()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.debug("拉取服务器 {} 媒体库列表失败: {}", server.name, exc)
            libs = None
        if libs:
            libs_loaded = True
            for lib in libs:
                item_id = str(_get_attr(lib, "ItemId") or "").strip()
                guid = str(_get_attr(lib, "Guid") or "").strip()
                ctype = str(_get_attr(lib, "CollectionType") or "").strip().lower()
                locations = _get_attr(lib, "Locations") or ()
                is_nsfw_lib = (item_id and item_id in nsfw_ids) or (
                    guid and guid in nsfw_ids
                )
                if is_nsfw_lib:
                    for loc in locations:
                        if isinstance(loc, str) and loc.strip():
                            nsfw_paths.add(loc.strip())
                    continue
                if ctype in _EXCLUDED_COLLECTION_TYPES:
                    continue
                if item_id:
                    safe_parent_ids.append(item_id)

            # 若服务器所有媒体库均被标记为 NSFW 或非影视库，直接返回空列表（绝不穿透抽 NSFW）
            if not safe_parent_ids:
                return []

    # 失败即关闭：存在 NSFW 配置但媒体库列表拉取失败时，绝不回退全库扫描以免泄露 NSFW 条目
    if has_nsfw_config and not libs_loaded:
        return []

    raw_items: list[Any] = []
    # 优先使用支持 SortBy=Random 与 ParentId 过滤的轻量分页查询，并显式传入 parser 解析 BaseClient JSON
    get_method: Any = getattr(client, "get", None)
    if get_method is not None and (safe_parent_ids or not has_nsfw_config):
        parent_candidates = list(safe_parent_ids) if safe_parent_ids else [None]
        while parent_candidates and not raw_items:
            picked_parent = choice_fn(parent_candidates)
            parent_candidates.remove(picked_parent)
            params: dict[str, Any] = {
                "Recursive": "true",
                "IncludeItemTypes": "Movie,Series",
                "SortBy": "Random",
                "Limit": 15,
                "Fields": "Overview,ProductionYear,Genres,People,OriginalTitle,ProviderIds,Path,ParentId",
            }
            if picked_parent is not None:
                params["ParentId"] = picked_parent
            try:
                resp = await get_method(
                    "/Items",
                    parser=lambda data: data if isinstance(data, dict) else {},
                    params=params,
                )
            except TypeError:
                try:
                    resp = await get_method("/Items", params=params)
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    logger.debug("随机查询服务器 {} 片库条目失败: {}", server.name, exc)
                    resp = None
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logger.debug("随机查询服务器 {} 片库条目失败: {}", server.name, exc)
                resp = None
            items = _get_attr(resp, "Items") if resp is not None else None
            if isinstance(items, list):
                raw_items = items

    # 仅在客户端不支持 .get("/Items")（如轻量测试替身）且安全过滤信息完备时回退 get_all_items
    if not raw_items and get_method is None:
        get_all: Any = getattr(client, "get_all_items", None)
        if get_all is not None:
            try:
                async for item in get_all():
                    raw_items.append(item)
                    if len(raw_items) >= 40:
                        break
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logger.debug("遍历服务器 {} 片库条目失败: {}", server.name, exc)

    filtered: list[Any] = []
    for item in raw_items:
        itype = str(_get_attr(item, "Type") or "").strip()
        if itype not in ("Movie", "Series"):
            continue
        name = str(_get_attr(item, "Name") or "").strip()
        if not name:
            continue
        if _is_item_nsfw(
            item, nsfw_ids=nsfw_ids, nsfw_sub_ids=nsfw_sub_ids, nsfw_paths=nsfw_paths
        ):
            continue
        filtered.append(item)
    return filtered


async def pick_quiz_media_candidate(
    *,
    servers: Sequence[ServerInstance],
    media_clients: dict[int, Any],
    allowed_server_ids: Sequence[int] | None = None,
    tmdb_client: Any = None,
    choice_fn: Callable[[Sequence[Any]], Any] = choice,
) -> QuizMediaCandidate | None:
    """从已启用连通的媒体服务器中抽取 1 部带有效图片的非 NSFW 影视题面。

    Args:
        servers: 全部已启用的服务器实例列表。
        media_clients: 已初始化的媒体服务器客户端映射 ``{server_id: client}``。
        allowed_server_ids: 可选的抽题服务器白名单；为空时允许从全部已启用连通媒体服抽取。
        tmdb_client: 可选 TMDB 客户端，用于在条目含 TMDB ID 时补充中英文别名。
        choice_fn: 随机等权选取函数（支持测试注入）。

    Returns:
        通过 NSFW 排除与 Pillow 解码校验的 ``QuizMediaCandidate``；无可用片源或拉图失败时返回 ``None``。
    """
    allowed_set = set(allowed_server_ids or ())
    eligible_servers = [
        srv
        for srv in servers
        if srv.id is not None
        and srv.is_enabled
        and srv.server_type in MEDIA_SERVER_TYPES
        and srv.id in media_clients
        and (not allowed_set or srv.id in allowed_set)
    ]
    if not eligible_servers:
        return None

    remaining_servers = list(eligible_servers)
    while remaining_servers:
        srv = choice_fn(remaining_servers)
        remaining_servers.remove(srv)
        assert srv.id is not None
        client = media_clients.get(srv.id)
        if client is None:
            continue

        items = await _fetch_safe_items_from_client(client, srv, choice_fn=choice_fn)
        if not items:
            continue

        # 最多尝试 5 个候选条目，保证一定能拿到合法剧照/海报图片
        remaining_items = list(items)
        attempts = 0
        while remaining_items and attempts < 5:
            attempts += 1
            item = choice_fn(remaining_items)
            remaining_items.remove(item)
            item_id = str(_get_attr(item, "Id") or "").strip()
            if not item_id:
                continue

            # 若条目缺少简介/演职员，尝试补拉一次详情
            if not _get_attr(item, "Overview") and callable(
                getattr(client, "get_item_info", None)
            ):
                try:
                    detail = await client.get_item_info(item_id)
                    if detail is not None:
                        item = detail
                except Exception:  # pylint: disable=broad-exception-caught
                    pass

            get_image: Any = getattr(client, "get_item_image", None)
            if get_image is None:
                continue
            image_bytes: bytes | None = None
            for img_type in ("Backdrop", "Primary"):
                try:
                    candidate_bytes = await get_image(item_id, image_type=img_type)
                except TypeError:
                    candidate_bytes = await get_image(item_id, img_type)
                except Exception:  # pylint: disable=broad-exception-caught
                    candidate_bytes = None
                if candidate_bytes:
                    try:
                        # 完整解码一次：verify() 不读取像素数据，发现不了被截断的图片
                        await asyncio.to_thread(_decode_image, candidate_bytes)
                        image_bytes = candidate_bytes
                        break
                    except Exception:  # pylint: disable=broad-exception-caught
                        continue

            if not image_bytes:
                continue

            title = str(_get_attr(item, "Name") or "").strip()
            original_title = str(_get_attr(item, "OriginalTitle") or "").strip()
            accepted = [title]
            if original_title and original_title not in accepted:
                accepted.append(original_title)

            # 如配置了 TMDB 客户端且条目带有 TMDB ID，尽力补充官方中英文别名
            provider_ids = _get_attr(item, "ProviderIds") or {}
            tmdb_raw = (
                provider_ids.get("Tmdb") or provider_ids.get("tmdb")
                if isinstance(provider_ids, dict)
                else None
            )
            itype = str(_get_attr(item, "Type") or "Movie")
            if tmdb_client is not None and tmdb_raw:
                try:
                    tmdb_id = int(str(tmdb_raw).strip())
                    tmdb_detail = (
                        await tmdb_client.get_movie_details(tmdb_id)
                        if itype == "Movie"
                        else await tmdb_client.get_tv_series_details(tmdb_id)
                    )
                    if tmdb_detail is not None:
                        for attr in (
                            "title",
                            "original_title",
                            "name",
                            "original_name",
                        ):
                            alias = str(_get_attr(tmdb_detail, attr) or "").strip()
                            if alias and alias not in accepted:
                                accepted.append(alias)
                except Exception:  # pylint: disable=broad-exception-caught
                    pass

            raw_year = _get_attr(item, "ProductionYear")
            year = (
                int(raw_year) if isinstance(raw_year, int) and raw_year > 1800 else None
            )
            media_type_label = "电影" if itype == "Movie" else "剧集"
            overview = str(_get_attr(item, "Overview") or "").strip()
            genres = _translate_genres(_get_attr(item, "Genres"))
            people = _extract_people_names(_get_attr(item, "People"))

            return QuizMediaCandidate(
                server_id=int(srv.id),
                server_name=str(srv.name),
                item_id=item_id,
                title=title,
                original_title=original_title,
                accepted_titles=accepted,
                media_type_label=media_type_label,
                year=year,
                genres=genres,
                overview=overview,
                people=people,
                image_bytes=image_bytes,
            )

    return None
