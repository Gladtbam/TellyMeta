import asyncio
from datetime import datetime, timedelta
from typing import Any, Literal

from fastapi import FastAPI
from httpx2 import HTTPError, HTTPStatusError, TimeoutException
from loguru import logger
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from clients.radarr_client import RadarrClient
from clients.sonarr_client import SonarrClient
from clients.tmdb_client import TmdbClient
from clients.tvdb_client import TvdbClient
from core.config import get_settings
from core.database import async_session
from core.economy_policy import (
    calculate_request_points_cost,
    evaluate_request_access,
)
from core.task_utils import create_background_task
from core.telegram_manager import TelethonClientWarper
from core.telegram_message import TelegramMessage
from core.time_utils import to_utc, utc_now
from models.events import NotificationEvent, NotificationRouteCategory
from models.orm import LibraryBinding, MediaRequest, ServerInstance
from models.radarr import MovieResource
from models.schemas import MyRequestDto, OpenRequestDto
from models.sonarr import SeriesResource
from models.tvdb import TvdbData
from repositories.binding_repo import BindingRepository
from repositories.config_repo import ConfigRepository
from repositories.media_repo import MediaRepository
from repositories.request_repo import RequestRepository
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from services.notification_renderer import (
    EffectiveEconomyContext,
    NotificationPayload,
    NotificationRenderer,
    RequestApprovedPayload,
    RequestArrFailedPayload,
    RequestCompletedPayload,
    RequestExpiredPayload,
    RequestFollowClosedPayload,
    RequestRejectedPayload,
    RequestSubmitPayload,
    render_request_topic_card_status,
)
from services.notification_service import (
    NotificationService,
    emit_notification_safely,
    resolve_tg_display_name,
    resolve_tg_username,
)
from services.user_service import Result

settings = get_settings()

_DUPLICATE_REQUEST_MESSAGE = (
    "这部影片已有人求，正在等待审核。重新搜索后点「我也想看」，入库时会一起通知您。"
)
_OVERVIEW_MAX_LENGTH = 500
_MAX_CANCELS_PER_HOUR = 5


def _describe_arr_error(error: Exception) -> str:
    """将 Arr 接口异常转换为可展示的原因。

    原始异常带有内网地址，而失败原因会发给申请人、跟随者和审核群，只能写入日志。
    """
    match error:
        case HTTPStatusError():
            return f"添加失败：下载服务返回错误 {error.response.status_code}"
        case TimeoutException():
            return "添加失败：下载服务响应超时"
        case HTTPError():
            return "添加失败：无法连接下载服务"
        case _:
            return "添加失败：下载服务返回了无法识别的数据"


async def resolve_request_applicant_name(
    app: Any,
    session: AsyncSession,
    user_id: int,
    media_server_id: int,
) -> str:
    """解析求片申请人展示名：Telegram 用户名 -> 媒体账号用户名 -> Telegram 昵称 -> 用户 ID。"""
    if username := await resolve_tg_username(app, user_id):
        return username
    media_user = await MediaRepository(session).get_by_id(user_id, media_server_id)
    if media_user is not None and media_user.media_name:
        return media_user.media_name
    return await resolve_tg_display_name(app, user_id) or str(user_id)


async def sync_request_topic_card_status(
    notification_service: NotificationService,
    req: MediaRequest,
    *,
    session: AsyncSession,
    stage: Literal[
        "approved", "rejected", "failed", "expired", "canceled", "completed"
    ],
    server_name: str,
    media_title: str,
    economy: EffectiveEconomyContext,
    approver_name: str | None = None,
    detail_text: str | None = None,
) -> None:
    """将该求片已发出的全部审核卡片更新为最新状态并移除按钮；更新失败不影响主流程。

    Args:
        notification_service: 统一通知服务实例。
        req: 求片 ORM 记录。
        session: 异步数据库会话。
        stage: 终结或入库阶段标识。
        server_name: 目标媒体服务器名称。
        media_title: 展示用的媒体标题。
        economy: ADR-0004 有效经济开关快照。
        approver_name: 可选审核管理员展示名。
        detail_text: 可选失败/拒绝/超时详情说明。
    """
    cards = RequestRepository.parse_review_cards(req.review_cards_json)
    if not cards and req.topic_message_id:
        # 旧记录没有保存会话，只能按当前路由推断；旧卡片只会发到群组或频道，
        # 路由改为管理员私聊后不能按消息 ID 去改私聊中的其他消息
        chat_id = await notification_service.get_route_chat_id(
            category=NotificationRouteCategory.MEDIA_REQUEST,
            server_id=req.arr_id,
            session=session,
        )
        if chat_id is not None and chat_id < 0:
            cards = [(chat_id, req.topic_message_id)]
    if not cards:
        return
    card_html = render_request_topic_card_status(
        stage=stage,
        request_id=req.id,
        user_id=req.user_id,
        server_name=server_name,
        media_title=media_title,
        media_type=req.media_type,
        media_id=req.media_id,
        library_name=req.library_name,
        reserved_cost=req.reserved_cost,
        approver_name=approver_name,
        detail_text=detail_text,
        user_name=await resolve_request_applicant_name(
            notification_service.app, session, req.user_id, req.media_server_id
        ),
        economy=economy,
    )
    await notification_service.edit_messages(cards, card_html)


async def notify_request_followers(
    app: Any,
    session: AsyncSession,
    req: MediaRequest,
    payload: RequestCompletedPayload | RequestFollowClosedPayload,
) -> None:
    """将求片结果私聊告知全部跟随者。"""
    server_id = req.media_server_id
    for user_id in await RequestRepository(session).get_follower_ids(req.id):
        await emit_notification_safely(
            app, payload, user_id=user_id, server_id=server_id, session=session
        )


# 合并一段时间内的登记，且人数没变时不更新卡片：Telegram 的编辑频率限制由全部消息共用，
# 反复登记和取消不能影响审核结果等其他卡片的更新
CARD_REFRESH_DELAY_SECONDS = 30.0
_waiting_card_refreshes: set[int] = set()
_shown_follower_counts: dict[int, int] = {}


async def _refresh_pending_cards_later(app: FastAPI, request_id: int) -> None:
    try:
        await asyncio.sleep(CARD_REFRESH_DELAY_SECONDS)
    finally:
        _waiting_card_refreshes.discard(request_id)
    async with async_session() as session:
        await RequestService(app, session).refresh_pending_cards(request_id)


def schedule_pending_card_refresh(app: FastAPI, request_id: int) -> None:
    """稍后在后台更新待审核卡片上的想看人数。"""
    if request_id not in _waiting_card_refreshes:
        _waiting_card_refreshes.add(request_id)
        create_background_task(_refresh_pending_cards_later(app, request_id))


class RequestService:
    def __init__(self, app: FastAPI, session: AsyncSession):
        self.config_repo = ConfigRepository(session)
        self.binding_repo = BindingRepository(session)
        self.media_repo = MediaRepository(session)
        self.request_repo = RequestRepository(session)
        self.server_repo = ServerRepository(session)
        self.telegram_repo = TelegramRepository(session)
        self.app = app
        self.notification_service = NotificationService(app)
        self._sonarr_clients: dict[int, SonarrClient] = app.state.sonarr_clients
        self._radarr_clients: dict[int, RadarrClient] = app.state.radarr_clients
        self.tmdb_client: TmdbClient | None = app.state.tmdb_client
        self.tvdb_client: TvdbClient | None = app.state.tvdb_client
        self.client: TelethonClientWarper = app.state.telethon_client

    async def _get_client_by_library(
        self, media_server_id: int, library_name: str
    ) -> tuple[SonarrClient | RadarrClient | None, LibraryBinding | None]:
        """根据媒体服务器ID+库名获取对应的 Arr Client 和绑定信息"""
        binding = await self.binding_repo.get_by_key(media_server_id, library_name)
        if not binding:
            return None, None

        client = self._sonarr_clients.get(binding.arr_id) or self._radarr_clients.get(
            binding.arr_id
        )
        return client, binding

    async def _get_media_content(
        self, item: Any, client: Any
    ) -> tuple[str, str, str | None]:
        """获取媒体的中文标题、简介和海报"""
        title = getattr(item, "title", "未知标题")
        overview = getattr(item, "overview", "") or ""
        poster_url = self._extract_poster(item)

        try:
            if isinstance(client, SonarrClient):
                title, overview = await self._fetch_series_metadata(
                    item, title, overview
                )
            elif isinstance(client, RadarrClient):
                title, overview = await self._fetch_movie_metadata(
                    item, title, overview
                )
        except (HTTPError, ValueError, KeyError, TypeError) as e:
            logger.debug(t"元数据增强失败，降级使用原始数据: {e}")

        return title, overview, poster_url

    def _extract_poster(self, item: Any) -> str | None:
        """从 Sonarr/Radarr 对象中提取海报"""
        if hasattr(item, "images") and item.images:
            for img in item.images:
                if getattr(img, "coverType", "") == "poster" and getattr(
                    img, "remoteUrl", None
                ):
                    return img.remoteUrl

        if hasattr(item, "remotePoster") and item.remotePoster:
            return item.remotePoster

        return None

    async def _fetch_series_metadata(
        self, item: Any, default_title: str, default_overview: str
    ) -> tuple[str, str]:
        """获取剧集元数据 (TVDB -> TMDB)"""
        title = default_title
        overview = default_overview

        tvdb_id = getattr(item, "tvdbId", None)
        tmdb_id = getattr(item, "tmdbId", None)

        # TMDB 优先级高于 TVDB：优先使用 TMDB 补充剧集标题与简介
        if tmdb_id and self.tmdb_client:
            try:
                tmdb_info = await self.tmdb_client.get_tv_series_details(tmdb_id)
                if tmdb_info:
                    if tmdb_info.name:
                        title = tmdb_info.name
                    if tmdb_info.overview:
                        overview = tmdb_info.overview
            except (HTTPError, ValueError, TypeError) as e:
                logger.debug(t"TMDB TV 查找失败 ({tmdb_id}): {e}")

        # 仅当 TMDB 未命中或缺少字段时回退到 TVDB
        if (title == default_title or not overview) and tvdb_id and self.tvdb_client:
            try:
                tvdb_resp = await self.tvdb_client.series_translations(
                    tvdb_id, language="zho"
                )
                if tvdb_resp and isinstance(tvdb_resp.data, TvdbData):
                    if title == default_title and tvdb_resp.data.name:
                        title = tvdb_resp.data.name
                    if not overview and tvdb_resp.data.overview:
                        overview = tvdb_resp.data.overview
            except (HTTPError, ValueError, TypeError) as e:
                logger.debug(t"TVDB 查找失败 ({tvdb_id}): {e}")

        return title, overview

    async def _fetch_movie_metadata(
        self, item: Any, default_title: str, default_overview: str
    ) -> tuple[str, str]:
        """获取电影元数据 (TMDB)"""
        title = default_title
        overview = default_overview

        tmdb_id = getattr(item, "tmdbId", None)

        if tmdb_id and self.tmdb_client:
            try:
                tmdb_movie = await self.tmdb_client.get_movie_details(tmdb_id)

                if tmdb_movie:
                    if tmdb_movie.title:
                        title = tmdb_movie.title
                    if tmdb_movie.overview:
                        overview = tmdb_movie.overview
            except (HTTPError, ValueError, TypeError) as e:
                logger.debug(t"TMDB Movie 查找失败 ({tmdb_id}): {e}")

        return title, overview

    async def submit_final_request(
        self,
        user_id: int,
        media_server_id: int,
        library_name: str,
        media_id: int,
        request_cost: int,
    ) -> Result:
        """提交求片申请：开关校验 -> 去重校验 -> 锁定并预留积分 -> 发送管理员通知（失败则回滚释放）。

        Args:
            user_id: 申请人 Telegram 用户 ID。
            media_server_id: 目标媒体服务器 ID。
            library_name: 媒体库名称。
            media_id: TMDB 或 TVDB 媒体 ID。
            request_cost: 提交时计算的固定预留积分数量。

        Returns:
            包含提交状态与提示文案的 ``Result`` 对象；未放行积分求片或校验失败时返回 ``success=False``。

        副作用：原子预留用户积分、创建求片记录并向审核路由的全部目标发送卡片。
        """
        # 查询服务器开关、定价与积分门槛：免费求片（cost == 0）完全独立于积分开关；付费求片受总开关与子开关管控
        media_server = await self.server_repo.get_by_id(media_server_id, fresh=True)
        fixed_cost = max(0, int(request_cost))
        points_allowed, points_reason = (True, "")
        if fixed_cost > 0:
            points_allowed, points_reason = await self.config_repo.check_points_feature(
                ConfigRepository.KEY_ENABLE_POINTS_REQUEST
            )
        req_ok, _, req_err_msg = evaluate_request_access(
            media_server,
            cost=fixed_cost,
            points_request_allowed=points_allowed,
            points_request_reason=points_reason,
        )
        if not req_ok:
            return Result(False, req_err_msg)

        client, binding = await self._get_client_by_library(
            media_server_id, library_name
        )
        if not client or not binding:
            return Result(False, "服务不可用")
        # 撤销会全额退还积分，不加限制时可以反复提交，不断给审核人发送卡片
        if (
            await self.request_repo.count_recent_cancels(user_id, timedelta(hours=1))
            >= _MAX_CANCELS_PER_HOUR
        ):
            return Result(False, "您刚才撤销求片过于频繁，请一小时后再提交。")

        prefix = "tvdb" if isinstance(client, SonarrClient) else "tmdb"
        selected_media = None
        async for item in client.lookup(f"{prefix}:{media_id}"):
            if item:
                selected_media = item
                break

        if not selected_media:
            return Result(False, "获取媒体信息失败")

        # 同一目标 Arr 实例已有该媒体时直接拒绝，不预留积分
        if getattr(selected_media, "id", None):
            return Result(
                False,
                "目标媒体库对应的 Arr 实例已存在该媒体，无需重复申请。",
            )

        # 同一目标 Arr 实例已有待审核求片时直接拒绝，不预留积分
        arr_id = binding.arr_id
        if await self.request_repo.has_pending_for_arr(arr_id, prefix, media_id):
            return Result(False, _DUPLICATE_REQUEST_MESSAGE)

        # 使用绑定的 arr_id 检查求片审核路由目标是否就绪（兼容 NotificationRoute 与遗留 request_notify_topic_id）
        arr_server = await self.server_repo.get_by_id(arr_id)
        if not arr_server:
            return Result(False, "关联的 Arr 服务器实例不存在。")

        has_route = await self.notification_service.has_route_targets(
            NotificationEvent.REQUEST_SUBMIT,
            server_id=arr_id,
            session=self.request_repo.session,
        )
        if not has_route:
            return Result(
                False,
                TelegramMessage.render_markdown(
                    t"管理员未设置服务器 **{arr_server.name}** 的通知，无法提交请求。"
                ),
            )

        title, overview, poster = await self._get_media_content(selected_media, client)

        # 预留积分与创建记录在同一事务内完成；0 分免费求片完全不触碰积分余额
        await self.telegram_repo.get_or_create(user_id)
        try:
            req = await self.request_repo.create_request(
                user_id=user_id,
                media_server_id=media_server_id,
                arr_id=arr_id,
                library_name=library_name,
                media_type=prefix,
                media_id=media_id,
                title=title,
                reserved_cost=fixed_cost,
                media_year=getattr(selected_media, "year", None) or None,
                overview=overview[:_OVERVIEW_MAX_LENGTH],
            )
        except IntegrityError:
            # 并发场景下触发同 Arr 实例同媒体 pending 唯一索引
            return Result(False, _DUPLICATE_REQUEST_MESSAGE)
        if req is None:
            user = await self.telegram_repo.get_or_create(user_id)
            return Result(
                False,
                f"积分不足，需要 {fixed_cost} 积分，您当前仅有 {user.score} 积分。",
            )

        req_id = req.id
        _shown_follower_counts[req_id] = 0
        cards = await self.notification_service.emit_sync(
            await self._build_review_payload(req, poster_url=poster),
            server_id=arr_id,
            session=self.request_repo.session,
        )

        # 至少有一处审核卡片送达，提交才算成功；否则回滚状态并释放全部预留积分
        if not cards:
            failed = await self.request_repo.atomic_transition(
                req_id,
                from_status="pending",
                to_status="failed",
                cost_status="released",
                fail_reason="审核通知发送失败",
            )
            if failed is None:
                # 求片提交后即可在小程序中处理，不必等卡片送达
                return Result(
                    True, f"请求 #{req_id} 已被处理，结果请在「我的求片」中查看。"
                )
            # 发送期间可能已有成员登记想看
            await self._notify_followers_closed(
                failed, *await self._resolve_media_server_and_economy(media_server_id)
            )
            if fixed_cost > 0:
                logger.warning(
                    "求片通知发送失败，已释放预留积分: request_id={}, user_id={}, cost={}",
                    req_id,
                    user_id,
                    fixed_cost,
                )
                return Result(
                    False,
                    "❌ 求片通知发送失败，预留积分已退回，请稍后重试。",
                )
            logger.warning(
                "免费求片通知发送失败: request_id={}, user_id={}",
                req_id,
                user_id,
            )
            return Result(
                False,
                "❌ 求片通知发送失败，请稍后重试。",
            )

        await self.request_repo.record_review_cards(req_id, cards)
        # 多张卡片陆续送达期间可能已有管理员处理或成员登记想看，此时卡片内容已过时
        if not await self.refresh_review_cards(req_id):
            await self.refresh_pending_cards(req_id)

        logger.info(
            "求片提交成功: request_id={}, user_id={}, arr_id={}, media={}:{}, reserved_cost={}",
            req_id,
            user_id,
            arr_id,
            prefix,
            media_id,
            fixed_cost,
        )
        if fixed_cost > 0:
            return Result(
                True,
                f"✅ 请求已成功提交！(已预留 **{fixed_cost}** 积分，请求编号 #{req_id})\n请耐心等待管理员审核。",
            )
        return Result(
            True,
            f"✅ 请求已成功提交！（请求编号 #{req_id}）\n请耐心等待管理员审核。",
        )

    async def _build_review_payload(
        self, req: MediaRequest, *, wanted_count: int = 1, poster_url: str | None = None
    ) -> RequestSubmitPayload:
        """根据求片记录构造待审核卡片。"""
        server_name, economy = await self._resolve_media_server_and_economy(
            req.media_server_id
        )
        user_name = await resolve_request_applicant_name(
            self.app, self.request_repo.session, req.user_id, req.media_server_id
        )
        return RequestSubmitPayload(
            server_name=server_name,
            user_id=req.user_id,
            user_name=user_name,
            media_title=req.title,
            library_name=req.library_name,
            media_year=req.media_year,
            media_type=req.media_type.upper(),
            media_id=req.media_id,
            overview=req.overview,
            request_id=req.id,
            reserved_cost=req.reserved_cost,
            wanted_count=wanted_count,
            poster_url=poster_url,
            economy=economy,
        )

    async def refresh_pending_cards(self, request_id: int) -> None:
        """更新待审核卡片上的想看人数，保留审批按钮。"""
        req = await self.request_repo.get_by_id(request_id)
        if req is None or req.status != "pending":
            _shown_follower_counts.pop(request_id, None)
            return
        cards = self.request_repo.parse_review_cards(req.review_cards_json)
        followers = len(await self.request_repo.get_follower_ids(request_id))
        if not cards or followers == _shown_follower_counts.get(request_id):
            return
        _shown_follower_counts[request_id] = followers
        rendered = NotificationRenderer.render(
            await self._build_review_payload(req, wanted_count=followers + 1)
        )
        await self.notification_service.edit_messages(
            cards, rendered.telegram_html, buttons=rendered.buttons
        )
        # 更新期间管理员可能已处理完，此时上面的更新会把结果盖回待审核
        await self.refresh_review_cards(request_id)

    async def follow_request(
        self, request_id: int, user_id: int, media_server_id: int
    ) -> Result:
        """登记“我也想看”：不扣积分，入库或求片关闭时一并通知。

        Args:
            request_id: 求片记录 ID。
            user_id: 登记的成员。
            media_server_id: 成员发起操作的媒体服务器，须与该求片使用同一 Arr 实例。
        """
        req = await self.request_repo.get_by_id(request_id)
        bindings = await self.binding_repo.get_by_media_id(media_server_id)
        if req is None or req.arr_id not in {binding.arr_id for binding in bindings}:
            return Result(False, "求片记录不存在。")
        if req.user_id == user_id:
            return Result(False, "这是您自己提交的求片，入库后会通知您。")
        is_pending = req.status == "pending"
        await self.telegram_repo.get_or_create(user_id)
        if not await self.request_repo.add_follower(request_id, user_id):
            return Result(False, "该求片已经结束，请重新搜索查看最新状态。")
        if is_pending:
            schedule_pending_card_refresh(self.app, request_id)
        return Result(True, "已登记，入库后会通知您。")

    async def unfollow_request(self, request_id: int, user_id: int) -> Result:
        """取消“我也想看”。"""
        if not await self.request_repo.remove_follower(request_id, user_id):
            return Result(False, "您没有登记过这部影片。")
        schedule_pending_card_refresh(self.app, request_id)
        return Result(True, "已取消，入库后不再通知您。")

    async def _add_media_to_arr(
        self, media_server_id: int, library_name: str, media_id: int
    ) -> tuple[bool, str]:
        """向目标 Arr 实例添加媒体，返回 (是否成功, 媒体标题或可展示的失败原因)"""
        client, binding = await self._get_client_by_library(
            media_server_id, library_name
        )

        if not client or not binding:
            return False, f"媒体库 {library_name} 配置无效或服务未连接。"

        prefix = "tvdb" if isinstance(client, SonarrClient) else "tmdb"

        try:
            target_item = await self._lookup_arr_item(client, prefix, media_id)
            if target_item is None:
                return False, "无法从服务器获取媒体元数据。"
            already_present = bool(target_item.id)

            target_item.qualityProfileId = binding.quality_profile_id
            target_item.rootFolderPath = binding.root_folder
            if hasattr(target_item, "monitored"):
                target_item.monitored = True

            try:
                result = None
                if isinstance(client, SonarrClient) and isinstance(
                    target_item, SeriesResource
                ):
                    result = await client.post_series(target_item)
                elif isinstance(client, RadarrClient) and isinstance(
                    target_item, MovieResource
                ):
                    result = await client.post_movie(target_item)
                if result:
                    return True, getattr(result, "title", str(media_id))
                error = "添加失败，接口未返回确认数据。"
            except (HTTPError, ValueError, KeyError, TypeError) as e:
                logger.warning("向 Arr 添加媒体失败: {}", e)
                error = _describe_arr_error(e)

            # 响应超时或解析失败时媒体可能已经加入，确认后再决定是否退款
            if not already_present:
                current = (
                    await client.get_series_by_tvdb(media_id)
                    if isinstance(client, SonarrClient)
                    else await client.get_movie_by_tmdb(media_id)
                )
                if current is not None:
                    return True, current.title or str(media_id)
            return False, error
        except (HTTPError, ValueError, KeyError, TypeError) as e:
            logger.warning("向 Arr 添加媒体失败: {}", e)
            return False, _describe_arr_error(e)

    @staticmethod
    async def _lookup_arr_item(
        client: SonarrClient | RadarrClient, prefix: str, media_id: int
    ) -> SeriesResource | MovieResource | None:
        """按外部 ID 查询 Arr 媒体；返回对象的 ``id`` 非零表示已在 Arr 库中。"""
        async for item in client.lookup(f"{prefix}:{media_id}"):
            if item:
                return item
        return None

    async def handle_approval(
        self,
        media_server_id: int,
        library_name: str,
        media_id: int,
        approver_name: str = "管理员",
    ) -> Result:
        """兼容旧版无 request_id 回调的直接审批方法"""
        ok, msg = await self._add_media_to_arr(media_server_id, library_name, media_id)
        if ok:
            return Result(
                True,
                TelegramMessage.render_markdown(
                    t"✅ 已批准并添加 **{msg}** (操作人: {approver_name})"
                ),
            )
        return Result(False, msg)

    async def _resolve_media_server_and_economy(
        self, media_server_id: int
    ) -> tuple[str, EffectiveEconomyContext]:
        """读取目标媒体服务器名称与遵循 ADR-0004 的有效经济开关快照。"""
        server = await self.server_repo.get_by_id(media_server_id)
        server_name = server.name if server else f"#{media_server_id}"
        return server_name, EffectiveEconomyContext.from_cache(server)

    async def _sync_topic_card_status(
        self,
        req: MediaRequest,
        *,
        stage: Literal[
            "approved", "rejected", "failed", "expired", "canceled", "completed"
        ],
        server_name: str,
        economy: EffectiveEconomyContext,
        approver_name: str | None = None,
        detail_text: str | None = None,
    ) -> None:
        """更新该求片的全部审核卡片并移除按钮。"""
        _shown_follower_counts.pop(req.id, None)
        await sync_request_topic_card_status(
            self.notification_service,
            req,
            session=self.request_repo.session,
            stage=stage,
            server_name=server_name,
            media_title=req.title or str(req.media_id),
            economy=economy,
            approver_name=approver_name,
            detail_text=detail_text,
        )

    async def refresh_review_cards(self, request_id: int) -> bool:
        """按数据库中的处理结果重新渲染审核卡片。

        Returns:
            求片已有最终结果且留有卡片记录时返回 ``True``。
        """
        req = await self.request_repo.get_by_id(request_id)
        if (
            req is None
            or req.status in ("pending", "processing")
            or not req.review_cards_json
        ):
            return False
        server_name, economy = await self._resolve_media_server_and_economy(
            req.media_server_id
        )
        await self._sync_topic_card_status(
            req,
            stage="completed" if req.completed_at else req.status,  # type: ignore[arg-type]
            server_name=server_name,
            economy=economy,
            approver_name=req.approver_name,
            detail_text=req.fail_reason,
        )
        return True

    async def _emit_requester_dm(
        self,
        request_id: int,
        user_id: int,
        stage: str,
        payload: NotificationPayload,
        *,
        server_id: int,
    ) -> None:
        """通过统一异步管线发射求片状态变更私聊通知（失败自动兜底收件箱，不阻断主流程）。"""
        await emit_notification_safely(
            self.app,
            payload,
            user_id=user_id,
            server_id=server_id,
            session=self.request_repo.session,
        )

    async def _announce_outcome(
        self,
        req: MediaRequest,
        *,
        stage: Literal["approved", "rejected", "failed", "expired"],
        payload_type: type[
            RequestApprovedPayload
            | RequestRejectedPayload
            | RequestArrFailedPayload
            | RequestExpiredPayload
        ],
        approver_name: str | None = None,
        detail_text: str | None = None,
        media_title: str | None = None,
        **payload_fields: Any,
    ) -> None:
        """同步群内审核卡片并私聊告知申请人处理结果。"""
        server_name, economy = await self._resolve_media_server_and_economy(
            req.media_server_id
        )
        await self._sync_topic_card_status(
            req,
            stage=stage,
            server_name=server_name,
            economy=economy,
            approver_name=approver_name,
            detail_text=detail_text,
        )
        if approver_name is not None:
            payload_fields["approver_name"] = approver_name
        await self._emit_requester_dm(
            req.id,
            req.user_id,
            stage,
            payload_type(
                server_name=server_name,
                media_title=media_title or req.title or str(req.media_id),
                library_name=req.library_name,
                reserved_cost=req.reserved_cost,
                request_id=req.id,
                economy=economy,
                **payload_fields,
            ),
            server_id=req.media_server_id,
        )
        if stage != "approved":
            await self._notify_followers_closed(req, server_name, economy)

    async def _notify_followers_closed(
        self, req: MediaRequest, server_name: str, economy: EffectiveEconomyContext
    ) -> None:
        """告知跟随者该求片已关闭，不会入库。"""
        await notify_request_followers(
            self.app,
            self.request_repo.session,
            req,
            RequestFollowClosedPayload(
                server_name=server_name,
                media_title=req.title or str(req.media_id),
                library_name=req.library_name,
                media_year=req.media_year,
                reason=req.fail_reason or "求片已关闭",
                economy=economy,
            ),
        )

    async def _expire_request(
        self, request_id: int, expire_days: int, now: datetime
    ) -> MediaRequest | None:
        """将超期的待审核求片标记为已过期、退回积分并通知；已被其他操作处理时返回 ``None``。"""
        expired = await self.request_repo.atomic_transition(
            request_id,
            from_status="pending",
            to_status="expired",
            cost_status="released",
            fail_reason=f"待审核超过{expire_days}天自动取消",
            now=now,
        )
        if expired is None:
            return None
        logger.info(
            "求片超时自动取消并释放积分: request_id={}, user_id={}, released_cost={}",
            expired.id,
            expired.user_id,
            expired.reserved_cost,
        )
        await self._announce_outcome(
            expired,
            stage="expired",
            payload_type=RequestExpiredPayload,
            detail_text=expired.fail_reason,
            expire_days=expire_days,
        )
        return expired

    async def _fail_processing_request(
        self, request_id: int, reason: str, approver_name: str | None = None
    ) -> MediaRequest | None:
        """将审批中的求片标记为失败、退回积分并通知申请人。"""
        failed = await self.request_repo.atomic_transition(
            request_id,
            from_status="processing",
            to_status="failed",
            cost_status="released",
            approver_name=approver_name,
            fail_reason=reason[:500],
        )
        if failed is None:
            return None
        logger.warning(
            "Arr 添加失败: request_id={}, user_id={}, released_cost={}, reason={}",
            request_id,
            failed.user_id,
            failed.reserved_cost,
            reason,
        )
        await self._announce_outcome(
            failed,
            stage="failed",
            payload_type=RequestArrFailedPayload,
            approver_name=approver_name or failed.approver_name or "管理员",
            detail_text=reason,
            fail_reason=reason,
        )
        return failed

    async def release_interrupted_requests(self) -> int:
        """启动时关闭上次进程退出时仍在审批中的求片，退回其预留积分。"""
        released = 0
        for request_id in await self.request_repo.get_interrupted_ids():
            if await self._fail_processing_request(
                request_id, "服务重启导致审批中断，请重新提交求片"
            ):
                released += 1
        return released

    @staticmethod
    def _valid_days(req: MediaRequest) -> int:
        """求片提交时约定的有效天数。"""
        return max(1, (req.expires_at - req.created_at).days)

    async def handle_approval_by_request_id(
        self, request_id: int, approver_name: str = "管理员"
    ) -> Result:
        """按请求 ID 原子审批求片：成功加入 Arr 后结算预留积分，失败则全额释放"""
        req = await self.request_repo.get_by_id(request_id)
        if not req:
            return Result(False, "求片记录不存在。")

        if req.status != "pending":
            return Result(
                False,
                f"该求片请求状态为 {req.status}，无法重复批准。",
            )

        now = utc_now()
        if req.expires_at <= now:
            # 已超期但定时任务尚未扫描到时，在此直接触发超时释放，禁止再批准
            expire_days = self._valid_days(req)
            expired_req = await self._expire_request(request_id, expire_days, now)
            released_text = (
                "，已释放预留积分"
                if expired_req is not None and expired_req.reserved_cost > 0
                else ""
            )
            return Result(
                False,
                f"该求片请求已超过 {expire_days} 天有效期并自动取消{released_text}，无法批准。",
            )

        # 原子抢占为 processing，防止并发重复审批或与撤销/超时并发冲突
        claimed = await self.request_repo.atomic_transition(
            request_id,
            from_status="pending",
            to_status="processing",
            cost_status="reserved",
            approver_name=approver_name,
            require_unexpired=True,
            now=now,
        )
        if not claimed:
            return Result(False, "该求片请求已被处理或已失效，不能重复操作。")
        title = claimed.title

        ok, msg = await self._add_media_to_arr(
            claimed.media_server_id, claimed.library_name, claimed.media_id
        )
        if ok:
            approved_req = await self.request_repo.atomic_transition(
                request_id,
                from_status="processing",
                to_status="approved",
                cost_status="settled",
                approver_name=approver_name,
            )
            if approved_req is None:
                # 等待 Arr 期间申请人已离开，求片记录随之删除
                return Result(
                    True,
                    TelegramMessage.render_markdown(
                        t"✅ 已添加 **{msg}**，申请人已离开（操作人: {approver_name}）"
                    ),
                )
            logger.info(
                "求片审批成功并结算积分: request_id={}, user_id={}, settled_cost={}, approver={}",
                request_id,
                approved_req.user_id,
                approved_req.reserved_cost,
                approver_name,
            )
            await self._announce_outcome(
                approved_req,
                stage="approved",
                payload_type=RequestApprovedPayload,
                approver_name=approver_name,
                media_title=title or msg,
            )
            if approved_req.reserved_cost > 0:
                return Result(
                    True,
                    TelegramMessage.render_markdown(
                        t"✅ 已批准并添加 **{msg}**（结算积分: {approved_req.reserved_cost}，操作人: {approver_name}）"
                    ),
                )
            return Result(
                True,
                TelegramMessage.render_markdown(
                    t"✅ 已批准并添加 **{msg}**（操作人: {approver_name}）"
                ),
            )

        failed = await self._fail_processing_request(request_id, msg, approver_name)
        reserved_cost = failed.reserved_cost if failed is not None else 0
        if reserved_cost > 0:
            return Result(
                False,
                TelegramMessage.render_markdown(
                    t"❌ {msg}（已释放预留积分 {reserved_cost}）"
                ),
            )
        return Result(False, TelegramMessage.render_markdown(t"❌ {msg}"))

    async def handle_rejection(
        self, request_id: int, approver_name: str = "管理员"
    ) -> Result:
        """管理员拒绝求片：原子更新状态并全额释放预留积分"""
        updated = await self.request_repo.atomic_transition(
            request_id,
            from_status="pending",
            to_status="rejected",
            cost_status="released",
            approver_name=approver_name,
            fail_reason="管理员拒绝",
        )
        if not updated:
            req = await self.request_repo.get_by_id(request_id)
            if not req:
                return Result(False, "求片记录不存在。")
            return Result(
                False,
                f"该求片请求当前状态为 {req.status}，无法重复操作。",
            )

        logger.info(
            "求片已被拒绝并释放预留积分: request_id={}, user_id={}, released_cost={}, approver={}",
            request_id,
            updated.user_id,
            updated.reserved_cost,
            approver_name,
        )
        await self._announce_outcome(
            updated,
            stage="rejected",
            payload_type=RequestRejectedPayload,
            approver_name=approver_name,
            detail_text=updated.fail_reason,
            media_title=updated.title or f"#{request_id}",
            reason=f"管理员（{approver_name}）已拒绝该请求。",
        )
        if updated.reserved_cost > 0:
            return Result(
                True,
                TelegramMessage.render_markdown(
                    t"❌ 已拒绝求片请求 #{request_id}（操作人: {approver_name}），已释放预留积分 {updated.reserved_cost}。"
                ),
            )
        return Result(
            True,
            TelegramMessage.render_markdown(
                t"❌ 已拒绝求片请求 #{request_id}（操作人: {approver_name}）。"
            ),
        )

    async def release_requests_of(self, user_id: int) -> None:
        """成员离开前处理其尚未入库的求片，这些记录会随成员一起删除。

        有人登记想看时转交给最早登记的人，入库后仍会通知；否则撤销待审核的求片，
        并移除审核卡片上的按钮。
        """
        # 先取出所需的值：处理期间状态可能被其他人改变而回滚，回滚后记录对象会过期
        requests = await self.request_repo.get_open_by_user(user_id)
        for request_id, is_pending in [(r.id, r.status == "pending") for r in requests]:
            if await self.request_repo.hand_over(request_id):
                _shown_follower_counts.pop(request_id, None)
                await self.refresh_pending_cards(request_id)
            elif is_pending:
                await self.cancel_request(request_id, user_id, "申请人已离开")

    async def cancel_request(
        self, request_id: int, user_id: int, reason: str = "申请人主动撤销"
    ) -> Result:
        """申请人撤销待审核求片：仅限本人且处于 pending 状态，撤销后全额释放预留积分"""
        req = await self.request_repo.get_by_id(request_id)
        if not req:
            return Result(False, "求片记录不存在。")
        if req.user_id != user_id:
            return Result(False, "无权撤销他人的求片请求。")

        updated = await self.request_repo.atomic_transition(
            request_id,
            from_status="pending",
            to_status="canceled",
            cost_status="released",
            user_id=user_id,
            fail_reason=reason,
        )
        if not updated:
            latest = await self.request_repo.get_by_id(request_id)
            status = latest.status if latest else "unknown"
            return Result(False, f"当前状态（{status}）不可撤销。")

        server_name, economy = await self._resolve_media_server_and_economy(
            updated.media_server_id
        )
        await self._sync_topic_card_status(
            updated,
            stage="canceled",
            server_name=server_name,
            economy=economy,
            detail_text=reason,
        )
        await self._notify_followers_closed(updated, server_name, economy)
        if updated.reserved_cost > 0:
            logger.info(
                "申请人已撤销求片并释放积分: request_id={}, user_id={}, released_cost={}",
                request_id,
                updated.user_id,
                updated.reserved_cost,
            )
            return Result(
                True,
                f"已撤销求片请求 #{request_id}，已释放预留积分 {updated.reserved_cost}。",
            )
        logger.info(
            "申请人已撤销免费求片: request_id={}, user_id={}",
            request_id,
            updated.user_id,
        )
        return Result(True, f"已撤销求片请求 #{request_id}。")

    async def expire_pending_requests(self, now: datetime | None = None) -> int:
        """超时清理：自动取消超过配置天数的待审核求片请求并释放全部预留积分"""
        current_time = to_utc(now) if now is not None else utc_now()
        expired_list = await self.request_repo.find_expired_pending(now=current_time)
        # 单条处理会提交或回滚会话并使 ORM 对象过期，先取出所需标量
        pending = [(req.id, self._valid_days(req)) for req in expired_list]
        expired_count = 0
        for request_id, expire_days in pending:
            if await self._expire_request(request_id, expire_days, current_time):
                expired_count += 1
        return expired_count

    async def get_user_requests(
        self, user_id: int, limit: int = 50
    ) -> list[MyRequestDto]:
        """返回本人提交与跟随的求片，按提交时间倒序；跟随的求片不含申请人与积分信息。"""
        cost_labels = {
            "reserved": "已预留",
            "settled": "已结算",
            "released": "已释放",
        }
        requests = [
            *await self.request_repo.get_by_user(user_id, limit=limit),
            *await self.request_repo.get_followed(user_id, limit=limit),
        ]
        requests.sort(key=lambda req: (req.created_at, req.id), reverse=True)
        requests = requests[:limit]
        followers = await self.request_repo.count_followers([r.id for r in requests])
        items: list[MyRequestDto] = []
        for req in requests:
            is_follower = req.user_id != user_id
            cost = 0 if is_follower else int(req.reserved_cost or 0)
            items.append(
                MyRequestDto(
                    id=req.id,
                    library_name=req.library_name,
                    media_type=req.media_type,
                    media_id=req.media_id,
                    title=req.title,
                    reserved_cost=cost,
                    is_free=cost <= 0,
                    cost_label=(
                        f"积分：{cost} ({cost_labels.get(req.cost_status, req.cost_status)})"
                        if cost > 0
                        else ""
                    ),
                    status=req.status,
                    fail_reason=req.fail_reason,
                    is_follower=is_follower,
                    wanted_count=followers.get(req.id, 0) + 1,
                    created_at=req.created_at,
                    completed_at=req.completed_at,
                )
            )
        return items

    async def get_request_cost(
        self,
        server_id: int | None = None,
        *,
        server: ServerInstance | None = None,
    ) -> int:
        """计算指定服务器单次求片消耗积分（支持 fixed 与 ratio，允许返回 0）。

        Args:
            server_id: 目标媒体服务器 ID。
            server: 可选已加载的服务器实例（避免重复查询）。

        Returns:
            非负整数消耗积分数；0 表示免费求片。
        """
        target = server
        if target is None and server_id is not None:
            target = await self.server_repo.get_by_id(server_id, fresh=True)
        if target is None:
            return 0
        renew_score = 0
        if target.request_points_mode != "fixed":
            renew_score = await self.telegram_repo.get_renew_score(scope="request")
        return calculate_request_points_cost(target, renew_score)

    async def resolve_request_cost_and_access(
        self, server_id: int
    ) -> tuple[ServerInstance | None, int, bool, str, str]:
        """解析目标服务器的求片定价与路由放行状态，确保选库、搜索与提交门禁完全一致。

        Args:
            server_id: 目标媒体服务器 ID。

        Returns:
            ``(server, cost, allowed, error_code, error_message)``。
        """
        server = await self.server_repo.get_by_id(server_id, fresh=True)
        if server is None:
            ok, code, msg = evaluate_request_access(
                None,
                cost=0,
                points_request_allowed=False,
                points_request_reason="",
            )
            return None, 0, ok, code, msg

        cost = await self.get_request_cost(server=server)
        points_allowed, points_reason = (True, "")
        if cost > 0:
            points_allowed, points_reason = await self.config_repo.check_points_feature(
                ConfigRepository.KEY_ENABLE_POINTS_REQUEST
            )
        ok, code, msg = evaluate_request_access(
            server,
            cost=cost,
            points_request_allowed=points_allowed,
            points_request_reason=points_reason,
        )
        return server, cost, ok, code, msg

    async def get_requestable_libraries(self, media_server_id: int) -> list[dict]:
        """API: 获取可求片的库列表（按 Emby/Jellyfin 实例筛选）"""
        bindings = await self.binding_repo.get_by_media_id(media_server_id)
        valid_bindings = []
        for binding in bindings:
            client = self._sonarr_clients.get(
                binding.arr_id
            ) or self._radarr_clients.get(binding.arr_id)
            if client:
                type_ = "sonarr" if isinstance(client, SonarrClient) else "radarr"
                valid_bindings.append({"name": binding.library_name, "type": type_})
        return valid_bindings

    async def search_media_items(
        self, media_server_id: int, library_name: str, query: str, user_id: int
    ) -> list[dict]:
        """API: 搜索媒体，并标出已有人求且尚未入库的影片"""
        client, binding = await self._get_client_by_library(
            media_server_id, library_name
        )
        if not client or not binding:
            return []

        results = []
        try:
            async for item in client.lookup(query):
                results.append(item)
                if len(results) >= 20:  # Limit for API
                    break
        except HTTPError as e:
            logger.error("API Search failed: {}", e)
            # 向上抛给接口层映射为 502/503 错误提示，避免前端误显示“未找到相关结果”
            raise
        except (ValueError, KeyError, TypeError) as e:
            logger.error("API Search failed: {}", e)
            return []

        def media_id_of(item: Any) -> int:
            return getattr(item, "tvdbId", getattr(item, "tmdbId", 0))

        open_requests = await self._describe_open_requests(
            binding.arr_id,
            "tvdb" if isinstance(client, SonarrClient) else "tmdb",
            [media_id_of(item) for item in results],
            user_id,
        )
        data = []
        for item in results:
            media_id = media_id_of(item)
            poster = self._extract_poster(item)
            year = getattr(item, "year", 0)
            status = "new"
            request = open_requests.get(media_id)

            item_id = getattr(item, "id", None)

            if isinstance(item_id, int) and item_id > 0:
                status = "existing"
                if getattr(item, "hasFile", None):
                    # 已有文件但没有收到入库通知（如未配置 Webhook），不再当作等待入库
                    request = None
            elif request is not None and request.is_approved:
                # 批准后又从 Arr 中移除，不会再入库，允许重新求片
                request = None

            data.append(
                {
                    "media_id": media_id,
                    "title": item.title,
                    "year": year,
                    "poster": poster,
                    "status": status,
                    "overview": getattr(item, "overview", ""),
                    "request": request,
                }
            )
        return data

    async def _describe_open_requests(
        self, arr_id: int, media_type: str, media_ids: list[int], user_id: int
    ) -> dict[int, OpenRequestDto]:
        """汇总搜索结果中尚未入库的求片，键为媒体 ID。"""
        requests = await self.request_repo.find_open_by_media(
            arr_id, media_type, media_ids
        )
        request_ids = [req.id for req in requests.values()]
        followers = await self.request_repo.count_followers(request_ids)
        followed = await self.request_repo.get_followed_ids(user_id, request_ids)
        return {
            media_id: OpenRequestDto(
                id=req.id,
                is_approved=req.status == "approved",
                wanted_count=followers.get(req.id, 0) + 1,
                is_own=req.user_id == user_id,
                is_following=req.id in followed,
            )
            for media_id, req in requests.items()
        }

    async def submit_request_api(
        self, user_id: int, media_server_id: int, library_name: str, media_id: int
    ) -> Result:
        """API: 提交求片"""
        cost = await self.get_request_cost(media_server_id)
        return await self.submit_final_request(
            user_id, media_server_id, library_name, media_id, cost
        )
