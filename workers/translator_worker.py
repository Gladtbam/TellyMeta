import contextlib
import re
from datetime import timedelta
from typing import Any, cast

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from loguru import logger

from clients.ai_client import AIClientWarper
from clients.tmdb_client import TmdbClient
from core.config import genre_mapping
from core.time_utils import utc_now
from models.protocols import BaseItem
from models.tmdb import TmdbEpisode
from repositories.server_repo import is_server_feature_enabled
from services.media_service import MediaService
from services.notification_renderer import TranslatorErrorPayload
from services.notification_service import emit_notification_safely, resolve_active_app

TRANSLATE_JOB_PREFIX = "translate_media_item_"
_AI_SUFFIX = "（AI翻译）"
# 仅翻译影视条目；提示词针对剧情类元数据，用于专辑、图片或人物只会产生错误译名
_TRANSLATABLE_TYPES = frozenset({"Movie", "Series", "Season", "Episode"})
# 首次翻译后最多再重试的次数，避免 TMDB 始终没有中文资料的条目被无限重试
_MAX_RETRIES = 4
_CHINESE_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")


def remove_server_translate_jobs(
    scheduler: AsyncIOScheduler | Any | None,
    server_id: int,
) -> None:
    """移除指定媒体服务器尚未执行的全部定时 LLM 翻译及重试任务。

    Args:
        scheduler: APScheduler 调度器实例；为 ``None`` 时安全跳过。
        server_id: 目标媒体服务器 ID。
    """
    if scheduler is None:
        return
    prefix = f"{TRANSLATE_JOB_PREFIX}{server_id}_"
    for job in list(scheduler.get_jobs()):
        job_id = getattr(job, "id", "")
        if isinstance(job_id, str) and job_id.startswith(prefix):
            with contextlib.suppress(JobLookupError, Exception):
                if scheduler.get_job(job_id) is not None:
                    scheduler.remove_job(job_id)


async def _emit_translator_error(
    app: Any,
    *,
    server_id: int,
    server_name: str,
    item_id: str,
    item_name: str,
    stage: str,
    error_message: str,
) -> None:
    """通过统一通知管线发射 AI 翻译或媒体写回运维告警（异常时安全降级）。"""
    await emit_notification_safely(
        app,
        TranslatorErrorPayload(
            server_name=server_name,
            item_id=item_id,
            item_name=item_name,
            stage=stage,
            error_message=error_message,
        ),
        server_id=server_id,
        source_key=f"translator:{server_id}:{stage}",
    )


async def _get_tmdb_episode_info(
    item: BaseItem, tmdb_client: TmdbClient, media_client: MediaService
) -> TmdbEpisode | None:
    """Helper: 获取单集的 TMDB 信息，包含复杂的 ID 关联和回退逻辑"""
    provider_ids = item.ProviderIds or {}
    tvdb_id = provider_ids.get("Tvdb") or provider_ids.get("TVDB")
    if tvdb_id:
        tmdb_find = await tmdb_client.find_info_by_external_id("tvdb_id", tvdb_id)
        if tmdb_find and tmdb_find.tv_episode_results:
            return tmdb_find.tv_episode_results[0]

    imdb_id = provider_ids.get("Imdb") or provider_ids.get("IMDB")
    if imdb_id:
        tmdb_find = await tmdb_client.find_info_by_external_id("imdb_id", imdb_id)
        if tmdb_find and tmdb_find.tv_episode_results:
            return tmdb_find.tv_episode_results[0]

    if not item.SeriesId:
        return None

    series_info: BaseItem | None = await media_client.get_item_info(str(item.SeriesId))
    if not series_info:
        return None

    series_tmdb_id = series_info.ProviderIds.get("Tmdb") or series_info.ProviderIds.get(
        "TMDB"
    )
    if not series_tmdb_id:
        return None

    season_num = item.ParentIndexNumber
    if season_num is None:
        return None

    tmdb_season = await tmdb_client.get_tv_seasons_details(series_tmdb_id, season_num)

    if not tmdb_season:
        logger.warning(t"获取 TMDB S{season_num} 失败，尝试获取最新季进行匹配")
        series_detail = await tmdb_client.get_tv_series_details(series_tmdb_id)
        if series_detail and series_detail.seasons:
            last_season = series_detail.seasons[-1]
            tmdb_season = await tmdb_client.get_tv_seasons_details(
                series_tmdb_id, last_season.season_number
            )

    if not tmdb_season or not item.PremiereDate:
        return None
    return tmdb_season.find_aired_on(
        item.PremiereDate.strftime("%Y-%m-%d"), item.IndexNumber
    )


async def _schedule_retry(
    server_id: int, item_id: str, attempt: int, *, days: int
) -> None:
    """登记下一次重试；达到次数上限后不再重试。"""
    if attempt >= _MAX_RETRIES:
        logger.info("[{}]项目 {} 已达到翻译重试上限，不再重试", server_id, item_id)
        return
    await add_translate_media_item(server_id, item_id, days=days, attempt=attempt + 1)


async def translate_media_item(server_id: int, item_id: str, attempt: int = 0) -> None:
    """翻译 Emby/Jellyfin 媒体项的名称和概述字段，并在异常时发射运维告警。

    Args:
        server_id: 媒体服务器 ID。
        item_id: 媒体项 ID。
        attempt: 此前已重试的次数。
    """
    app = resolve_active_app()
    if app is None:
        logger.warning(
            "应用尚未初始化，跳过翻译任务: server_id={}, item_id={}", server_id, item_id
        )
        return

    tmdb_client: TmdbClient | None = getattr(app.state, "tmdb_client", None)
    media_clients: dict[int, MediaService] = getattr(app.state, "media_clients", {})
    ai_client: AIClientWarper | None = getattr(app.state, "ai_client", None)
    if not ai_client:
        logger.info("LLM 翻译未启用或未配置，跳过翻译任务: {}", item_id)
        return
    if not await is_server_feature_enabled(app, server_id, "enable_llm_translate"):
        logger.info(
            "服务器 [{}] 未启用或已关闭 LLM 翻译子开关，跳过翻译任务: {}",
            server_id,
            item_id,
        )
        return

    media_client = media_clients.get(server_id)
    if not media_client:
        logger.error(
            "服务器 [{}] 客户端未运行或不存在，跳过翻译任务: {}", server_id, item_id
        )
        return
    server_name = str(getattr(media_client, "server_name", "") or f"Server-{server_id}")
    is_translated = False
    needs_retry = False

    try:
        item_info: BaseItem | None = await media_client.get_item_info(item_id)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.error(
            "获取待翻译媒体项失败: server={}, item_id={}, err={}",
            server_name,
            item_id,
            exc,
        )
        await _emit_translator_error(
            app,
            server_id=server_id,
            server_name=server_name,
            item_id=item_id,
            item_name="",
            stage="fetch_item",
            error_message=str(exc) or type(exc).__name__,
        )
        await _schedule_retry(server_id, item_id, attempt, days=1)
        return
    if item_info is None or item_info.Type not in _TRANSLATABLE_TYPES:
        return

    item = cast(BaseItem, item_info)
    item_display_name = str(item.Name or "")

    # 尝试从 TMDB 获取对应的信息
    tmdb_name: str | None = None
    tmdb_overview: str | None = None

    try:
        if item.Type == "Episode":
            if not tmdb_client:
                tmdb_ep = None
            else:
                tmdb_ep = await _get_tmdb_episode_info(item, tmdb_client, media_client)
            if tmdb_ep:
                tmdb_overview = tmdb_ep.overview
                # 过滤无效标题
                if tmdb_ep.name and not re.match(
                    r"^(第[\d ]+集|Episode\s*[\d ]+)$", tmdb_ep.name, re.IGNORECASE
                ):
                    tmdb_name = tmdb_ep.name

        # 电影或剧集处理 (Movie / Series) # Radarr 能够提供足够的中文元数据，因此跳过Movie
        else:
            provider_ids = item.ProviderIds or {}
            imdb_id = provider_ids.get("Imdb") or provider_ids.get("IMDB")
            if imdb_id and tmdb_client:
                tmdb_find_res = await tmdb_client.find_info_by_external_id(
                    "imdb_id", imdb_id
                )
                if tmdb_find_res:
                    res = None
                    if item.Type == "Series" and tmdb_find_res.tv_results:
                        res = tmdb_find_res.tv_results[0]
                        tmdb_name = res.name

                    if res and res.overview:
                        tmdb_overview = res.overview
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning("翻译前查询 TMDB 元数据失败，将降级仅尝试 AI 翻译: {}", exc)
        await _emit_translator_error(
            app,
            server_id=server_id,
            server_name=server_name,
            item_id=item_id,
            item_name=item_display_name,
            stage="tmdb_lookup",
            error_message=str(exc) or type(exc).__name__,
        )

    fields_to_translate_item = {"Name": item.Name, "Overview": item.Overview}

    updates: dict[str, Any] = {}
    ai_failed = False

    for field, text in fields_to_translate_item.items():
        # 检查文本是否为空或包含中文字符
        if (
            not text
            or not isinstance(text, str)
            or (_CHINESE_CHAR_RE.search(text) and _AI_SUFFIX not in text)
        ):
            updates[field] = text
            continue

        # TMDB 的中文文本为正式译文，直接采用；仅 AI 译文带后缀，供后续重试时识别并替换
        tmdb_text = tmdb_name if field == "Name" else tmdb_overview
        if tmdb_text and _CHINESE_CHAR_RE.search(tmdb_text):
            updates[field] = tmdb_text
            is_translated = True
            continue

        # 没有正式译文时稍后重试，以便在 TMDB 补全后替换 AI 译文
        needs_retry = True
        updates[field] = text
        if _AI_SUFFIX in text or ai_failed:
            # 已有 AI 译文时只等待正式译文；把译文再次交给 AI 只会越译越偏
            continue
        try:
            translated_text = await ai_client.translate(field, text)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.error("调用 AI 翻译异常: item_id={}, err={}", item_id, exc)
            await _emit_translator_error(
                app,
                server_id=server_id,
                server_name=server_name,
                item_id=item_id,
                item_name=item_display_name,
                stage="translate",
                error_message=str(exc) or type(exc).__name__,
            )
            ai_failed = True
            continue

        if translated_text:
            updates[field] = f"{translated_text}{_AI_SUFFIX}"
            is_translated = True
        else:
            logger.warning("项目 {} 中的字段 {} 翻译失败：{}", item_id, field, text)

    if item.Genres:
        updates["Genres"] = [genre_mapping.get(genre, genre) for genre in item.Genres]

    if updates:
        item = item.model_copy(update=updates)

    if is_translated:
        logger.info("[{}]正在翻译项目 {}：{}", server_id, item_id, item.Name)
        try:
            await media_client.post_item_info(item_id, item)
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.error(
                "回写翻译后元数据失败: server={}, item_id={}, err={}",
                server_name,
                item_id,
                exc,
            )
            await _emit_translator_error(
                app,
                server_id=server_id,
                server_name=server_name,
                item_id=item_id,
                item_name=item_display_name,
                stage="post_item_info",
                error_message=str(exc) or type(exc).__name__,
            )
            await _schedule_retry(server_id, item_id, attempt, days=1)
            return

    if needs_retry:
        await _schedule_retry(server_id, item_id, attempt, days=1 if ai_failed else 8)
    elif not is_translated:
        logger.info("[{}]无需翻译ID: {}", server_id, item_id)


async def add_translate_media_item(
    server_id: int, item_id: str, days: int, *, attempt: int = 0
) -> None:
    """添加媒体项翻译任务到调度器。
    Args:
        server_id (int): 服务器的唯一标识符。
        item_id (str): 媒体项的唯一标识符。
        days (int): 延迟天数。
        attempt (int): 此前已重试的次数。
    """
    app = resolve_active_app()
    if app is None:
        return
    scheduler: AsyncIOScheduler | None = getattr(app.state, "scheduler", None)
    if scheduler is None:
        logger.debug("调度器未初始化，跳过后续翻译重试调度: item_id={}", item_id)
        return

    scheduler.add_job(
        translate_media_item,
        "date",
        run_date=utc_now() + timedelta(days=days),
        id=f"{TRANSLATE_JOB_PREFIX}{server_id}_{item_id}",
        replace_existing=True,
        misfire_grace_time=None,
        args=[server_id, item_id, attempt],
    )
    logger.info("已为项目 {} 添加翻译任务，{} 天后执行", item_id, days)


async def cancel_translate_media_item(server_id: int, item_id: str) -> None:
    """取消已计划的翻译任务。
    Args:
        server_id (int): 服务器 ID。
        item_id (str): 媒体项的唯一标识符。
    """
    app = resolve_active_app()
    if app is None:
        return
    scheduler: AsyncIOScheduler | None = getattr(app.state, "scheduler", None)
    if scheduler is None:
        return

    job_id = f"{TRANSLATE_JOB_PREFIX}{server_id}_{item_id}"
    job = scheduler.get_job(job_id)
    if job:
        scheduler.remove_job(job_id)
        logger.info("已取消项目 {} 的翻译任务", item_id)
    else:
        logger.info("项目 {} 没有计划的翻译任务", item_id)
