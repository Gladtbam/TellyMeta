import contextlib
import json

import httpx2
from apscheduler.triggers.cron import CronTrigger
from fastapi import FastAPI
from loguru import logger
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from clients.ai_client import AIClientWarper
from clients.cached_tmdb_client import CachedTmdbClient
from clients.cached_tvdb_client import CachedTvdbClient
from clients.emby_client import EmbyClient
from clients.jellyfin_client import JellyfinClient
from clients.qb_client import QbittorrentClient
from clients.radarr_client import RadarrClient
from clients.sonarr_client import SonarrClient
from core.config import get_settings
from core.scheduler_jobs import apply_ops_schedules, remove_server_lifecycle_jobs
from core.telegram_manager import TelethonClientWarper
from core.telegram_message import TelegramMessage
from models.emby import MediaFolder
from models.orm import ServerInstance, ServerType
from models.schemas import (
    ArrServerDto,
    BindingDto,
    ChatDropGamesConfigUpdateDto,
    LibraryDto,
    LlmConfigUpdateDto,
    MetadataConfigUpdateDto,
    NsfwLibraryDto,
    OpsConfigUpdateDto,
    PointsConfigUpdateDto,
    PolicyConfigUpdateDto,
    QualityProfileDto,
    RootFolderDto,
    TrafficConfigUpdateDto,
    WatchTimeConfigUpdateDto,
)
from repositories.binding_repo import BindingRepository
from repositories.config_repo import ConfigRepository
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from services.account_service import AccountService, format_traffic_release_summary
from services.media_service import MediaService
from services.notification_service import attach_external_client_hooks
from services.traffic_service import (
    invalidate_traffic_server_cache,
    sync_traffic_listener,
)
from services.user_service import Result
from services.watch_time_service import (
    WatchTimeService,
    clear_all_emby_heartbeat_jobs,
    remove_emby_heartbeat_job,
    reschedule_emby_heartbeat_jobs,
)
from workers.translator_worker import remove_server_translate_jobs

settings = get_settings()


class SettingsServices:
    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
        self.session = session
        self.client: TelethonClientWarper = app.state.telethon_client
        self.telegram_repo = TelegramRepository(session)
        self.config_repo = ConfigRepository(session)
        self.binding_repo = BindingRepository(session)
        self.server_repo = ServerRepository(session)
        self.media_clients: dict[int, MediaService] = app.state.media_clients
        self._sonarr_clients = app.state.sonarr_clients
        self._radarr_clients = app.state.radarr_clients
        self._qb_clients = getattr(app.state, "qb_clients", None)

    async def reload_ai_client(self) -> AIClientWarper | None:
        """根据数据库中的 LLM 配置重新加载或关闭全局 AI 客户端。

        Returns:
            启用且配置了 API Key 时返回新建的 ``AIClientWarper``，否则返回 ``None``。
        """
        old_client: AIClientWarper | None = getattr(self.app.state, "ai_client", None)
        if old_client is not None:
            with contextlib.suppress(Exception):
                await old_client.close()

        llm_cfg = await self.config_repo.get_llm_config()
        if llm_cfg["enable_llm_translate"] and llm_cfg["ai_api_key"]:
            new_client = AIClientWarper(
                base_url=llm_cfg["ai_base_url"],
                api_key=llm_cfg["ai_api_key"],
                model=llm_cfg["ai_model"],
                temperature=llm_cfg["ai_temperature"],
                rpm=llm_cfg["ai_rpm"],
                rpd=llm_cfg["ai_rpd"],
                tpm=llm_cfg["ai_tpm"],
                concurrency=llm_cfg["ai_concurrency"],
                proxy=settings.proxy,
            )
            self.app.state.ai_client = new_client
            return new_client

        self.app.state.ai_client = None
        return None

    async def reload_metadata_clients(
        self,
    ) -> tuple[CachedTmdbClient | None, CachedTvdbClient | None]:
        """根据数据库配置热重载全局 TMDB 与 TVDB 客户端。

        Returns:
            ``(tmdb_client, tvdb_client)`` 元组；未配置对应 Key 时对应项为 ``None``。
        """
        old_tmdb: CachedTmdbClient | None = getattr(self.app.state, "tmdb_client", None)
        if old_tmdb is not None:
            with contextlib.suppress(Exception):
                await old_tmdb.close()

        old_tvdb: CachedTvdbClient | None = getattr(self.app.state, "tvdb_client", None)
        if old_tvdb is not None:
            with contextlib.suppress(Exception):
                await old_tvdb.close()

        meta_cfg = await self.config_repo.get_metadata_config()
        tmdb_client: CachedTmdbClient | None = None
        tvdb_client: CachedTvdbClient | None = None

        if meta_cfg["tmdb_api_key"]:
            tmdb_client = CachedTmdbClient(
                client=httpx2.AsyncClient(
                    base_url="https://api.themoviedb.org/3",
                    timeout=httpx2.Timeout(10.0, read=30.0),
                    proxy=settings.proxy or None,
                ),
                api_key=meta_cfg["tmdb_api_key"],
            )

        if meta_cfg["tvdb_api_key"]:
            tvdb_client = CachedTvdbClient(
                client=httpx2.AsyncClient(
                    base_url="https://api4.thetvdb.com/v4",
                    timeout=httpx2.Timeout(10.0, read=30.0),
                    proxy=settings.proxy or None,
                ),
                api_key=meta_cfg["tvdb_api_key"],
            )

        self.app.state.tmdb_client = tmdb_client
        self.app.state.tvdb_client = tvdb_client
        return tmdb_client, tvdb_client

    async def update_metadata_config(self, payload: MetadataConfigUpdateDto) -> Result:
        """保存 Mini App 提交的 TMDB/TVDB API Key 并热重载客户端。

        Args:
            payload: TMDB/TVDB API Key 更新请求体。

        Returns:
            操作结果。
        """
        tmdb_key = payload.tmdb_api_key.strip()
        tvdb_key = payload.tvdb_api_key.strip()

        if tmdb_key != "******":
            await self.config_repo.set_settings(
                ConfigRepository.KEY_TMDB_API_KEY, tmdb_key
            )
        if tvdb_key != "******":
            await self.config_repo.set_settings(
                ConfigRepository.KEY_TVDB_API_KEY, tvdb_key
            )

        await self.reload_metadata_clients()
        return Result(success=True, message="TMDB/TVDB 元数据配置已保存并生效")

    async def update_chat_drop_games_config(
        self, payload: ChatDropGamesConfigUpdateDto
    ) -> Result:
        """持久化聊天掉落与限时小游戏全量配置并即时同步内存配置缓存。"""
        repo = self.config_repo
        pairs: list[tuple[str, str]] = [
            (repo.KEY_GAME_COOLDOWN_MINUTES, str(payload.cooldown_minutes)),
            (repo.KEY_GAME_MIN_ACTIVE_USERS, str(payload.min_active_users)),
            (repo.KEY_GAME_MIN_MESSAGES, str(payload.min_messages)),
            (repo.KEY_GAME_MAX_MESSAGES, str(payload.max_messages)),
            (repo.KEY_GAME_TRIGGER_PROBABILITY, f"{payload.trigger_probability:.4f}".rstrip("0").rstrip(".")),
            (repo.KEY_GAME_DAILY_AWARD_LIMIT, str(payload.daily_award_limit)),
            (
                repo.KEY_GAME_ALLOW_ADMIN_PARTICIPATE,
                "true" if payload.allow_admin_participate else "false",
            ),
            (
                repo.KEY_GAME_ALLOWED_TOPIC_IDS,
                ",".join(str(x) for x in payload.allowed_topic_ids),
            ),
            (repo.KEY_GAME_CHEST_ENABLED, "true" if payload.chest_enabled else "false"),
            (repo.KEY_GAME_CHEST_WEIGHT, str(payload.chest_weight)),
            (repo.KEY_GAME_CHEST_DURATION_SECONDS, str(payload.chest_duration_seconds)),
            (repo.KEY_GAME_CHEST_SLOTS, str(payload.chest_slots)),
            (repo.KEY_GAME_QUIZ_ENABLED, "true" if payload.quiz_enabled else "false"),
            (repo.KEY_GAME_QUIZ_WEIGHT, str(payload.quiz_weight)),
            (repo.KEY_GAME_QUIZ_DURATION_SECONDS, str(payload.quiz_duration_seconds)),
            (
                repo.KEY_GAME_QUIZ_SERVER_IDS,
                ",".join(str(x) for x in payload.quiz_server_ids),
            ),
            (repo.KEY_GAME_QUIZ_MAX_ATTEMPTS, str(payload.quiz_max_attempts)),
            (repo.KEY_GAME_BOMB_ENABLED, "true" if payload.bomb_enabled else "false"),
            (repo.KEY_GAME_BOMB_WEIGHT, str(payload.bomb_weight)),
            (repo.KEY_GAME_BOMB_DURATION_SECONDS, str(payload.bomb_duration_seconds)),
            (repo.KEY_GAME_BOMB_MAX_NUMBER, str(payload.bomb_max_number)),
            (
                repo.KEY_GAME_BOMB_PARTICIPATION_REWARD,
                "true" if payload.bomb_participation_reward else "false",
            ),
            (repo.KEY_GAME_SUDOKU_ENABLED, "true" if payload.sudoku_enabled else "false"),
            (repo.KEY_GAME_SUDOKU_WEIGHT, str(payload.sudoku_weight)),
            (
                repo.KEY_GAME_SUDOKU_DURATION_SECONDS,
                str(payload.sudoku_duration_seconds),
            ),
            (repo.KEY_GAME_SUDOKU_DIFFICULTY, payload.sudoku_difficulty),
            (repo.KEY_GAME_SUDOKU_MAX_WINNERS, str(payload.sudoku_max_winners)),
            (
                repo.KEY_GAME_SUDOKU_MIN_SOLVE_SECONDS,
                str(payload.sudoku_min_solve_seconds),
            ),
            (
                repo.KEY_GAME_REWARD_POINTS_ENABLED,
                "true" if payload.reward_points_enabled else "false",
            ),
            (repo.KEY_GAME_REWARD_POINTS_WEIGHT, str(payload.reward_points_weight)),
            (repo.KEY_GAME_REWARD_POINTS_MIN, str(payload.reward_points_min)),
            (repo.KEY_GAME_REWARD_POINTS_MAX, str(payload.reward_points_max)),
            (
                repo.KEY_GAME_REWARD_TRAFFIC_ENABLED,
                "true" if payload.reward_traffic_enabled else "false",
            ),
            (repo.KEY_GAME_REWARD_TRAFFIC_WEIGHT, str(payload.reward_traffic_weight)),
            (repo.KEY_GAME_REWARD_TRAFFIC_RATIO, f"{payload.reward_traffic_ratio:.2f}".rstrip("0").rstrip(".")),
            (
                repo.KEY_GAME_REWARD_CODE_SIGNUP_ENABLED,
                "true" if payload.reward_code_signup_enabled else "false",
            ),
            (
                repo.KEY_GAME_REWARD_CODE_SIGNUP_WEIGHT,
                str(payload.reward_code_signup_weight),
            ),
            (
                repo.KEY_GAME_REWARD_CODE_RENEW_ENABLED,
                "true" if payload.reward_code_renew_enabled else "false",
            ),
            (
                repo.KEY_GAME_REWARD_CODE_RENEW_WEIGHT,
                str(payload.reward_code_renew_weight),
            ),
            (
                repo.KEY_GAME_REWARD_EXTEND_ENABLED,
                "true" if payload.reward_extend_enabled else "false",
            ),
            (repo.KEY_GAME_REWARD_EXTEND_WEIGHT, str(payload.reward_extend_weight)),
            (repo.KEY_GAME_REWARD_EXTEND_DAYS, str(payload.reward_extend_days)),
        ]
        for key, value in pairs:
            await repo.set_settings(key, value)
        return Result(success=True, message="聊天掉落与限时小游戏配置已保存并生效")

    @property
    def sonarr_clients(self) -> dict[int, SonarrClient]:
        if self._sonarr_clients is None:
            raise RuntimeError("Sonarr 客户端未配置")
        return self._sonarr_clients

    @property
    def radarr_clients(self) -> dict[int, RadarrClient]:
        if self._radarr_clients is None:
            raise RuntimeError("Radarr 客户端未配置")
        return self._radarr_clients

    async def toggle_admin(self, user_id: int) -> Result:
        """切换用户的管理员状态。
        Args:
            user_id (int): 用户的 Telegram ID。
        Returns:
            Result: 包含操作结果的对象。
        """
        try:
            if user_id in self.app.state.admin_ids:
                await self.telegram_repo.toggle_admin(user_id, is_admin=False)
                self.app.state.admin_ids.discard(user_id)
                return Result(
                    success=True, message=f"已撤销用户 {user_id} 的管理员权限。"
                )
            await self.telegram_repo.toggle_admin(user_id, is_admin=True)
            self.app.state.admin_ids.add(user_id)
            return Result(success=True, message=f"已授予用户 {user_id} 管理员权限。")
        except (ValueError, KeyError) as e:
            return Result(success=False, message=str(e))

    async def toggle_server_status(self, server_id: int) -> Result:
        """切换服务器启用状态并同步外部客户端连接与生命周期调度。

        副作用：
        - 启用时初始化外部媒体客户端、刷新流量服务器缓存，并对该服存量账号执行生命周期校准与节点补调度；
        - 停用时断开外部客户端、清理遗留活跃播放会话与 Emby 心跳任务，并移除该服关联的全部生命周期单次调度任务（保留历史库表数据）。

        Args:
            server_id: 目标服务器实例 ID。

        Returns:
            包含操作成功状态与 Markdown 提示文本的 ``Result`` 对象。
        """
        server = await self.server_repo.toggle_enabled(server_id)
        if not server:
            return Result(False, "服务器不存在")

        if server.is_enabled:
            try:
                await self._init_and_add_client(server)
                invalidate_traffic_server_cache(self.app)
                await AccountService(
                    self.app, self.session
                ).calibrate_account_lifecycles(server_id=server_id)
                from services.registration_announcement_service import (
                    sync_registration_announcement,
                )

                await sync_registration_announcement(self.app, self.session, server_id)
                return Result(
                    True,
                    TelegramMessage.render_markdown(
                        t"✅ 服务器 **{server.name}** 已启用并连接。"
                    ),
                )
            except (httpx2.HTTPError, ValueError, OSError) as e:
                await self.server_repo.toggle_enabled(server_id)
                return Result(
                    False,
                    TelegramMessage.render_markdown(
                        t"❌ 启用失败，无法连接到服务器: {e!s}"
                    ),
                )
        else:
            await self._remove_and_close_client(server)
            # 停用服务器时同步停用遗留活跃会话并清理 Emby 按需播放心跳与账号生命周期调度（保留历史数据）
            await self.handle_watch_time_disabled(server_id)
            remove_server_lifecycle_jobs(
                getattr(self.app.state, "scheduler", None), server_id
            )
            from services.registration_announcement_service import (
                sync_registration_announcement,
            )

            await sync_registration_announcement(
                self.app,
                self.session,
                server_id,
                close_reason="server_disabled",
            )
            invalidate_traffic_server_cache(self.app)
            return Result(
                True,
                TelegramMessage.render_markdown(
                    t"🔴 服务器 **{server.name}** 已停用并断开连接。"
                ),
            )

    @property
    def qb_clients(self) -> dict[int, QbittorrentClient]:
        """获取所有已初始化的 qBittorrent 客户端字典。"""
        if self._qb_clients is None:
            self._qb_clients = getattr(self.app.state, "qb_clients", {})
        return self._qb_clients

    @staticmethod
    def _build_qb_client(
        url: str, api_key: str, qb_username: str | None
    ) -> QbittorrentClient:
        """构造 qBittorrent 客户端实例（提供用户名时走账密登录，否则走 API Key）。"""
        username = qb_username.strip() if qb_username else None
        return QbittorrentClient(
            client=httpx2.AsyncClient(
                base_url=url,
                timeout=httpx2.Timeout(10.0, read=30.0),
                proxy=settings.proxy or None,
            ),
            username=username or None,
            password=api_key if username else None,
            api_key=None if username else (api_key or None),
        )

    async def _init_and_add_client(self, server: ServerInstance):
        """(内部) 初始化单个客户端并添加到 app.state"""
        client = None
        mappings = {}
        if server.path_mappings:
            with contextlib.suppress(json.JSONDecodeError):
                mappings = json.loads(server.path_mappings)

        if server.server_type == ServerType.EMBY:
            client = EmbyClient(
                client=httpx2.AsyncClient(
                    base_url=f"{server.url}/emby",
                    timeout=httpx2.Timeout(10.0, read=30.0),
                ),
                api_key=server.api_key,
                server_name=server.name,
                notify_topic_id=server.notify_topic_id,
            )
            self.media_clients[server.id] = client
        elif server.server_type == ServerType.JELLYFIN:
            client = JellyfinClient(
                client=httpx2.AsyncClient(
                    base_url=server.url, timeout=httpx2.Timeout(10.0, read=30.0)
                ),
                api_key=server.api_key,
                server_name=server.name,
                notify_topic_id=server.notify_topic_id,
            )
            self.media_clients[server.id] = client
        elif server.server_type == ServerType.SONARR:
            client = SonarrClient(
                client=httpx2.AsyncClient(
                    base_url=server.url, timeout=httpx2.Timeout(10.0, read=30.0)
                ),
                api_key=server.api_key,
                server_name=server.name,
                path_mappings=mappings,
                notify_topic_id=server.notify_topic_id,
                request_notify_topic_id=server.request_notify_topic_id,
            )
            self.sonarr_clients[server.id] = client
        elif server.server_type == ServerType.RADARR:
            client = RadarrClient(
                client=httpx2.AsyncClient(
                    base_url=server.url, timeout=httpx2.Timeout(10.0, read=30.0)
                ),
                api_key=server.api_key,
                server_name=server.name,
                path_mappings=mappings,
                notify_topic_id=server.notify_topic_id,
                request_notify_topic_id=server.request_notify_topic_id,
            )
            self.radarr_clients[server.id] = client
        elif server.server_type == ServerType.QBITTORRENT:
            client = self._build_qb_client(
                server.url, server.api_key, server.qb_username
            )
            self.qb_clients[server.id] = client

        if client:
            attach_external_client_hooks(
                client,
                app=self.app,
                server_id=server.id,
                server_name=server.name,
                server_type=str(server.server_type),
            )
            await client.login()

    async def _remove_and_close_client(self, server: ServerInstance):
        """(内部) 移除并关闭单个客户端"""
        client = None
        if server.server_type in (ServerType.EMBY, ServerType.JELLYFIN):
            client = self.media_clients.pop(server.id, None)
        elif server.server_type == ServerType.SONARR:
            client = self.sonarr_clients.pop(server.id, None)
        elif server.server_type == ServerType.RADARR:
            client = self.radarr_clients.pop(server.id, None)
        elif server.server_type == ServerType.QBITTORRENT:
            client = self.qb_clients.pop(server.id, None)

        if client:
            await client.close()  # type: ignore

    async def _reload_server_client(self, server: ServerInstance):
        """(内部) 重载客户端"""
        await self._remove_and_close_client(server)
        await self._init_and_add_client(server)

    async def get_libraries_data(self, server_id: int) -> list[LibraryDto]:
        """获取服务器媒体库及绑定状态 (API)"""
        server = await self.server_repo.get_by_id(server_id)
        if not server or server.id not in self.media_clients:
            raise ValueError("未找到服务器或未连接")

        client = self.media_clients[server.id]
        libraries = await client.get_libraries() or []

        # 获取该媒体服务器下所有绑定
        bindings = await self.binding_repo.get_by_media_id(server_id)
        binding_map = {b.library_name: b for b in bindings}

        result = []
        for lib in libraries:
            lib_name = lib.Name
            # Emby uses Guid, Jellyfin uses ItemId (sometimes Id in API response)
            lib_id = (
                getattr(lib, "ItemId", None)
                or getattr(lib, "Guid", None)
                or getattr(lib, "Id", None)
            )

            dto = LibraryDto(name=lib_name, id=lib_id)

            # 填充绑定信息
            if lib_name in binding_map:
                binding = binding_map[lib_name]
                arr_server = await self.server_repo.get_by_id(binding.arr_id)
                dto.binding = BindingDto(
                    arr_id=binding.arr_id,
                    arr_name=arr_server.name if arr_server else "Unknown",
                    arr_type=arr_server.server_type if arr_server else "unknown",
                    quality_profile_id=binding.quality_profile_id,
                    root_folder=binding.root_folder,
                )
            result.append(dto)

        return result

    async def get_arr_servers_data(self) -> list[ArrServerDto]:
        """获取所有 Sonarr/Radarr 实例 (API)"""
        servers = []
        for s in await self.server_repo.get_by_type(ServerType.SONARR):
            servers.append(ArrServerDto(id=s.id, name=s.name, type="sonarr"))
        for r in await self.server_repo.get_by_type(ServerType.RADARR):
            servers.append(ArrServerDto(id=r.id, name=r.name, type="radarr"))
        return servers

    async def get_arr_resources(
        self, server_id: int
    ) -> tuple[list[QualityProfileDto], list[RootFolderDto]]:
        """获取 Sonarr/Radarr 的资源 (API)"""
        client = self.sonarr_clients.get(server_id) or self.radarr_clients.get(
            server_id
        )
        if not client:
            raise ValueError("Server instance not found")

        profiles = await client.get_quality_profiles() or []
        folders = await client.get_root_folders() or []

        p_dtos = [
            QualityProfileDto(id=p.id, name=p.name)
            for p in profiles
            if p.id is not None
        ]
        f_dtos = [
            RootFolderDto(id=f.id, path=f.path, freeSpace=f.freeSpace)
            for f in folders
            if f.path and f.id is not None
        ]

        return p_dtos, f_dtos

    async def save_library_binding(
        self,
        library_name: str,
        media_server_id: int,
        arr_server_id: int,
        quality_id: int,
        root_folder: str,
    ) -> None:
        """保存媒体库绑定 (API)"""
        arr_server = await self.server_repo.get_by_id(arr_server_id)
        if not arr_server:
            raise ValueError("Arr server not found")

        await self.binding_repo.upsert(
            library_name=library_name,
            media_id=media_server_id,
            arr_id=arr_server_id,
            quality_profile_id=quality_id,
            root_folder=root_folder,
        )

    async def unbind_library(self, media_server_id: int, library_name: str) -> None:
        """解绑媒体库 (API)"""
        await self.binding_repo.delete(media_server_id, library_name)

    async def toggle_system_setting(self, key: str) -> Result:
        """切换系统功能开关设置。

        Args:
            key: 数据库配置键名。

        Returns:
            切换结果与提示文案。
        """
        try:
            default_val = (
                "false"
                if key
                in (
                    ConfigRepository.KEY_ENABLE_LLM_TRANSLATE,
                    ConfigRepository.KEY_ENABLE_TRAFFIC,
                    ConfigRepository.KEY_ENABLE_CLEANUP_INACTIVE_USERS,
                )
                else "true"
            )
            current = await self.config_repo.get_settings(key, default_val)
            new_state_str = "false" if current == "true" else "true"
            await self.config_repo.set_settings(key, new_state_str)

            if key == ConfigRepository.KEY_ENABLE_LLM_TRANSLATE:
                await self.reload_ai_client()
            elif (
                key == ConfigRepository.KEY_ENABLE_WATCH_TIME
                and new_state_str == "false"
            ):
                # 全局关闭播放时长统计时停用所有活跃会话并清空全部 Emby 心跳（保留历史累计）
                await self.handle_watch_time_disabled(None)
            elif key == ConfigRepository.KEY_ENABLE_TRAFFIC:
                try:
                    await sync_traffic_listener(self.app)
                except OSError as exc:
                    # 端口占用等监听启动异常时回滚开关状态，避免管理端显示开启但实际未监听
                    await self.config_repo.set_settings(key, current or default_val)
                    return Result(
                        success=False,
                        message=f"流量 UDP 监听切换失败: {exc!s}",
                    )
                if new_state_str == "false":
                    (
                        released_count,
                        failed_count,
                    ) = await AccountService(
                        self.app, self.session
                    ).release_traffic_suspensions(None)
                    summary = format_traffic_release_summary(
                        released_count, failed_count
                    )
                    if summary:
                        return Result(success=True, message=summary)

            status_text = "开启" if new_state_str == "true" else "关闭"
            label = ConfigRepository.get_points_sub_switch_label(key)
            if label is not None:
                if new_state_str == "true":
                    allowed, _ = await self.config_repo.check_points_feature(key)
                    if not allowed:
                        return Result(
                            success=True,
                            message=(
                                f"已保存「{label}」为开启，但全局积分总开关已关闭，"
                                "该子能力暂不会实际生效。"
                            ),
                        )
                return Result(success=True, message=f"已{status_text}「{label}」。")
            return Result(success=True, message=f"已{status_text}该功能。")
        except (SQLAlchemyError, ValueError) as e:
            return Result(success=False, message=f"设置失败: {e!s}")

    async def update_llm_config(self, payload: LlmConfigUpdateDto) -> Result:
        """保存 Mini App 提交的 LLM 翻译参数并热重载 AI 客户端。

        Args:
            payload: LLM 配置更新请求体。

        Returns:
            操作结果。
        """
        base_url = payload.ai_base_url.strip()
        model = payload.ai_model.strip()
        if not base_url or not model:
            return Result(success=False, message="Base URL 和模型名称不能为空")
        if payload.ai_temperature < 0 or payload.ai_temperature > 2:
            return Result(success=False, message="Temperature 必须在 0 到 2 之间")
        if payload.ai_concurrency < 1:
            return Result(success=False, message="并发数至少为 1")

        # 保留掩码对应的已有密钥，仅在输入新密钥或显式清空时覆盖
        submitted_key = payload.ai_api_key.strip()
        if submitted_key != "******":
            await self.config_repo.set_settings(
                ConfigRepository.KEY_AI_API_KEY, submitted_key
            )

        await self.config_repo.set_settings(ConfigRepository.KEY_AI_BASE_URL, base_url)
        await self.config_repo.set_settings(ConfigRepository.KEY_AI_MODEL, model)
        await self.config_repo.set_settings(
            ConfigRepository.KEY_AI_TEMPERATURE, str(payload.ai_temperature)
        )
        await self.config_repo.set_settings(
            ConfigRepository.KEY_AI_RPM,
            str(payload.ai_rpm) if payload.ai_rpm and payload.ai_rpm > 0 else "",
        )
        await self.config_repo.set_settings(
            ConfigRepository.KEY_AI_RPD,
            str(payload.ai_rpd) if payload.ai_rpd and payload.ai_rpd > 0 else "",
        )
        await self.config_repo.set_settings(
            ConfigRepository.KEY_AI_TPM,
            str(payload.ai_tpm) if payload.ai_tpm and payload.ai_tpm > 0 else "",
        )
        await self.config_repo.set_settings(
            ConfigRepository.KEY_AI_CONCURRENCY, str(payload.ai_concurrency)
        )

        client = await self.reload_ai_client()
        llm_cfg = await self.config_repo.get_llm_config()
        if llm_cfg["enable_llm_translate"] and client is None:
            return Result(
                success=True,
                message="LLM 配置已保存（当前未填写 API Key，翻译客户端尚未激活）",
            )
        return Result(success=True, message="LLM 翻译配置已保存并生效")

    async def update_points_config(self, payload: PointsConfigUpdateDto) -> Result:
        """校验并保存全局积分、签到与续费定价规则配置。

        Args:
            payload: 积分与续费定价规则更新请求体。

        Returns:
            操作结果。
        """
        if payload.points_renew_mode not in ("median", "fixed"):
            return Result(success=False, message="续费积分模式必须为 median 或 fixed")
        if (
            payload.points_renew_fixed < 0
            or payload.points_renew_min < 0
            or payload.points_renew_max < 0
        ):
            return Result(success=False, message="续费/注册积分不能为负数")
        if payload.points_renew_max < payload.points_renew_min:
            return Result(success=False, message="动态中位数上限不能小于下限")
        if payload.points_checkin_min < 0 or payload.points_checkin_max < 0:
            return Result(success=False, message="签到基础积分不能为负数")
        if payload.points_checkin_max < payload.points_checkin_min:
            return Result(success=False, message="签到积分最大值不能小于最小值")
        if payload.points_checkin_consecutive_bonus < 0:
            return Result(success=False, message="连签额外奖励不能为负数")
        if payload.points_checkin_lucky_interval < 0:
            return Result(success=False, message="幸运签到周期不能为负数")
        if payload.points_message_daily_cap < 0 or payload.points_spam_threshold < 0:
            return Result(success=False, message="发言积分上限与刷屏阈值不能为负数")

        from core.economy_policy import parse_discount_timestamp
        from core.time_utils import utc_now

        discount_rate = round(float(payload.points_discount_rate), 2)
        if discount_rate < 0.01 or discount_rate > 0.99:
            return Result(
                success=False,
                message="限时折扣系数必须在 0.01 到 0.99 之间（例如 0.8 表示 8 折）",
            )
        start_dt = parse_discount_timestamp(payload.points_discount_start_at)
        end_dt = parse_discount_timestamp(payload.points_discount_end_at)
        if payload.points_discount_enabled:
            if end_dt is None or end_dt <= utc_now():
                return Result(
                    success=False,
                    message="开启积分限时折扣时，必须设置晚于当前时间的截止时间",
                )
            if start_dt is not None and end_dt <= start_dt:
                return Result(
                    success=False,
                    message="限时折扣截止时间必须晚于开始时间",
                )
            if not any(
                (
                    payload.points_discount_apply_register,
                    payload.points_discount_apply_renew,
                    payload.points_discount_apply_generate_code,
                    payload.points_discount_apply_request,
                    payload.points_discount_apply_traffic_pack,
                )
            ):
                return Result(
                    success=False,
                    message="开启积分限时折扣时，请至少勾选一项适用范围",
                )

        prev_pin_enabled = (
            await self.config_repo.get_settings(
                ConfigRepository.KEY_POINTS_DISCOUNT_PIN_ANNOUNCEMENT, "false"
            )
            == "true"
        )
        items = {
            ConfigRepository.KEY_POINTS_RENEW_MODE: payload.points_renew_mode,
            ConfigRepository.KEY_POINTS_RENEW_FIXED: str(payload.points_renew_fixed),
            ConfigRepository.KEY_POINTS_RENEW_MIN: str(payload.points_renew_min),
            ConfigRepository.KEY_POINTS_RENEW_MAX: str(payload.points_renew_max),
            ConfigRepository.KEY_POINTS_CHECKIN_MIN: str(payload.points_checkin_min),
            ConfigRepository.KEY_POINTS_CHECKIN_MAX: str(payload.points_checkin_max),
            ConfigRepository.KEY_POINTS_CHECKIN_CONSECUTIVE_BONUS: str(
                payload.points_checkin_consecutive_bonus
            ),
            ConfigRepository.KEY_POINTS_CHECKIN_LUCKY_INTERVAL: str(
                payload.points_checkin_lucky_interval
            ),
            ConfigRepository.KEY_POINTS_MESSAGE_DAILY_CAP: str(
                payload.points_message_daily_cap
            ),
            ConfigRepository.KEY_POINTS_SPAM_THRESHOLD: str(
                payload.points_spam_threshold
            ),
            ConfigRepository.KEY_POINTS_DISCOUNT_ENABLED: (
                "true" if payload.points_discount_enabled else "false"
            ),
            ConfigRepository.KEY_POINTS_DISCOUNT_RATE: f"{discount_rate:.2f}",
            ConfigRepository.KEY_POINTS_DISCOUNT_START_AT: (
                str(int(start_dt.timestamp())) if start_dt is not None else "0"
            ),
            ConfigRepository.KEY_POINTS_DISCOUNT_END_AT: (
                str(int(end_dt.timestamp())) if end_dt is not None else "0"
            ),
            ConfigRepository.KEY_POINTS_DISCOUNT_APPLY_REGISTER: (
                "true" if payload.points_discount_apply_register else "false"
            ),
            ConfigRepository.KEY_POINTS_DISCOUNT_APPLY_RENEW: (
                "true" if payload.points_discount_apply_renew else "false"
            ),
            ConfigRepository.KEY_POINTS_DISCOUNT_APPLY_GENERATE_CODE: (
                "true" if payload.points_discount_apply_generate_code else "false"
            ),
            ConfigRepository.KEY_POINTS_DISCOUNT_APPLY_REQUEST: (
                "true" if payload.points_discount_apply_request else "false"
            ),
            ConfigRepository.KEY_POINTS_DISCOUNT_APPLY_TRAFFIC_PACK: (
                "true" if payload.points_discount_apply_traffic_pack else "false"
            ),
            ConfigRepository.KEY_POINTS_DISCOUNT_PIN_ANNOUNCEMENT: (
                "true" if payload.points_discount_pin_announcement else "false"
            ),
        }
        for key, value in items.items():
            await self.config_repo.set_settings(key, value)

        from services.points_discount_announcement_service import (
            DiscountCloseReason,
            sync_points_discount_announcement,
        )

        close_reason: DiscountCloseReason = (
            "pin_disabled"
            if prev_pin_enabled and not payload.points_discount_pin_announcement
            else "manual"
        )
        pin_sync = await sync_points_discount_announcement(
            self.app,
            self.session,
            close_reason=close_reason,
        )
        warning_suffix = f"（{pin_sync['warning']}）" if pin_sync.get("warning") else ""
        return Result(
            success=True,
            message=f"积分、签到与续费规则已保存并生效{warning_suffix}",
        )

    @staticmethod
    def validate_server_pricing(
        *,
        request_points_mode: str = "fixed",
        request_points_fixed: int = 0,
        request_points_ratio: float = 0.0,
        traffic_pack_points_mode: str = "fixed",
        traffic_pack_points_fixed: int = 50,
        traffic_pack_points_ratio: float = 0.5,
        traffic_pack_size_gib: float = 10.0,
    ) -> Result | None:
        """统一校验服务器级求片与流量包定价及单包容量约束（单包至少 1 积分、容量换算后至少 1 字节）。

        Args:
            request_points_mode: 求片定价模式。
            request_points_fixed: 求片固定积分。
            request_points_ratio: 求片比例系数。
            traffic_pack_points_mode: 流量包定价模式。
            traffic_pack_points_fixed: 流量包固定积分。
            traffic_pack_points_ratio: 流量包比例系数。
            traffic_pack_size_gib: 流量包单包容量（GiB）。

        Returns:
            校验不通过时返回失败 ``Result``，合法时返回 ``None``。
        """
        if request_points_mode not in ("fixed", "ratio"):
            return Result(success=False, message="求片定价模式必须为 fixed 或 ratio")
        if request_points_fixed < 0 or request_points_ratio < 0:
            return Result(success=False, message="求片积分与比例系数不能为负数")
        if traffic_pack_points_mode not in ("fixed", "ratio"):
            return Result(success=False, message="流量包定价模式必须为 fixed 或 ratio")
        if traffic_pack_points_fixed < 1:
            return Result(success=False, message="流量包固定消耗积分至少为 1")
        if traffic_pack_points_ratio <= 0:
            return Result(success=False, message="流量包积分比例系数必须大于 0")
        if traffic_pack_size_gib <= 0 or round(traffic_pack_size_gib * (1024**3)) < 1:
            return Result(success=False, message="流量包单包容量（GiB）必须大于 0")
        return None

    async def update_policy_config(self, payload: PolicyConfigUpdateDto) -> Result:
        """校验并保存入群验证超时与账号/求片宽限期配置。

        Args:
            payload: 策略与宽限期配置更新请求体。

        Returns:
            操作结果。
        """
        if payload.verification_timeout_minutes < 1:
            return Result(success=False, message="入群验证超时时间至少为 1 分钟")
        if payload.account_delete_grace_days < 0:
            return Result(success=False, message="过期账号删除宽限期不能为负数")
        if payload.account_renew_advance_days < 0:
            return Result(success=False, message="允许提前续期天数不能为负数")
        if payload.request_expire_days < 1:
            return Result(success=False, message="待审核求片超时天数至少为 1 天")

        items = {
            ConfigRepository.KEY_VERIFICATION_TIMEOUT_MINUTES: str(
                payload.verification_timeout_minutes
            ),
            ConfigRepository.KEY_ACCOUNT_DELETE_GRACE_DAYS: str(
                payload.account_delete_grace_days
            ),
            ConfigRepository.KEY_ACCOUNT_RENEW_ADVANCE_DAYS: str(
                payload.account_renew_advance_days
            ),
            ConfigRepository.KEY_REQUEST_EXPIRE_DAYS: str(payload.request_expire_days),
        }
        for key, value in items.items():
            await self.config_repo.set_settings(key, value)

        return Result(success=True, message="验证超时与宽限期配置已保存并生效")

    async def handle_watch_time_disabled(self, server_id: int | None = None) -> None:
        """在关闭全局或单台服务器播放时长统计时停用活跃会话并清理 Emby 心跳任务

        Args:
            server_id: 目标服务器 ID；传入 ``None`` 时停用全部服务器的遗留活跃会话并移除全部心跳任务。
        """
        await WatchTimeService(self.session).deactivate_server_sessions(
            server_id, commit=True
        )
        scheduler = getattr(self.app.state, "scheduler", None)
        if server_id is None:
            clear_all_emby_heartbeat_jobs(scheduler)
        else:
            remove_emby_heartbeat_job(scheduler, server_id)

    async def update_watch_time_config(
        self, payload: WatchTimeConfigUpdateDto
    ) -> Result:
        """校验并保存播放时长上限、Emby 主动心跳间隔与断线宽限期配置

        Args:
            payload: 播放时长配置更新载体。

        Returns:
            包含校验或保存结果的 ``Result`` 对象。
        """
        if payload.daily_cap_seconds < 0:
            return Result(
                success=False, message="单日有效播放上限不能为负数（0 表示不限制）"
            )
        if payload.heartbeat_interval_seconds < 5:
            return Result(success=False, message="Emby 会话心跳间隔至少为 5 秒")
        if payload.disconnect_grace_seconds < 5:
            return Result(success=False, message="断线/无事件宽限窗口至少为 5 秒")

        items = {
            ConfigRepository.KEY_WATCH_TIME_DAILY_CAP_SECONDS: str(
                payload.daily_cap_seconds
            ),
            ConfigRepository.KEY_WATCH_TIME_HEARTBEAT_INTERVAL_SECONDS: str(
                payload.heartbeat_interval_seconds
            ),
            ConfigRepository.KEY_WATCH_TIME_DISCONNECT_GRACE_SECONDS: str(
                payload.disconnect_grace_seconds
            ),
        }
        for key, value in items.items():
            await self.config_repo.set_settings(key, value)

        # 若当前已有运行中的 Emby 心跳任务，同步刷新其触发间隔
        reschedule_emby_heartbeat_jobs(
            getattr(self.app.state, "scheduler", None),
            payload.heartbeat_interval_seconds,
        )

        return Result(success=True, message="播放时长与 Emby 心跳配置已保存并生效")

    async def update_traffic_config(self, payload: TrafficConfigUpdateDto) -> Result:
        """校验并保存 Nginx 流量 UDP 监听地址、端口与刷盘间隔配置，并按需重载监听

        Args:
            payload: 流量采集 UDP 与刷盘配置更新载体。

        Returns:
            包含校验、重载结果或错误提示的 ``Result`` 对象。
        """
        udp_host = payload.udp_host.strip()
        if not udp_host:
            return Result(success=False, message="UDP 监听地址不能为空")
        if payload.udp_port < 1 or payload.udp_port > 65535:
            return Result(success=False, message="UDP 监听端口必须在 1 到 65535 之间")
        if payload.flush_interval_seconds < 1:
            return Result(success=False, message="内存聚合刷盘间隔至少为 1 秒")

        prev_cfg = await self.config_repo.get_traffic_config()
        items = {
            ConfigRepository.KEY_TRAFFIC_UDP_HOST: udp_host,
            ConfigRepository.KEY_TRAFFIC_UDP_PORT: str(payload.udp_port),
            ConfigRepository.KEY_TRAFFIC_FLUSH_INTERVAL_SECONDS: str(
                payload.flush_interval_seconds
            ),
        }
        for key, value in items.items():
            await self.config_repo.set_settings(key, value)

        try:
            await sync_traffic_listener(self.app)
        except OSError as exc:
            # 监听重载失败时自动回滚到上一组可用 UDP 参数，防止配置与运行态撕裂
            await self.config_repo.set_settings(
                ConfigRepository.KEY_TRAFFIC_UDP_HOST, str(prev_cfg["traffic_udp_host"])
            )
            await self.config_repo.set_settings(
                ConfigRepository.KEY_TRAFFIC_UDP_PORT, str(prev_cfg["traffic_udp_port"])
            )
            await self.config_repo.set_settings(
                ConfigRepository.KEY_TRAFFIC_FLUSH_INTERVAL_SECONDS,
                str(prev_cfg["traffic_flush_interval_seconds"]),
            )
            with contextlib.suppress(OSError):
                await sync_traffic_listener(self.app)
            return Result(success=False, message=f"UDP 监听绑定失败: {exc!s}")

        return Result(success=True, message="流量 UDP 监听与刷盘配置已保存并生效")

    async def update_ops_config(self, payload: OpsConfigUpdateDto) -> Result:
        """校验并保存定时任务调度与运维策略配置，同时热更新调度器。

        Args:
            payload: 运维与定时任务配置更新请求体。

        Returns:
            操作结果。
        """
        day_fields = {
            ConfigRepository.KEY_SCHEDULE_BAN_EXPIRED_DAY: (
                payload.schedule_ban_expired_day,
                "过期用户封禁日期",
            ),
            ConfigRepository.KEY_SCHEDULE_DELETE_BANNED_DAY: (
                payload.schedule_delete_banned_day,
                "已封禁账户删除日期",
            ),
            ConfigRepository.KEY_SCHEDULE_CLEANUP_INACTIVE_DAY: (
                payload.schedule_cleanup_inactive_day,
                "不在群成员清理日期",
            ),
            ConfigRepository.KEY_SCHEDULE_SETTLE_SCORES_DAY: (
                payload.schedule_settle_scores_day,
                "活跃度积分结算日期",
            ),
            ConfigRepository.KEY_SCHEDULE_CLEANUP_CACHE_DAY: (
                payload.schedule_cleanup_cache_day,
                "API 缓存清理日期",
            ),
            ConfigRepository.KEY_SCHEDULE_BACKUP_DB_DAY: (
                payload.schedule_backup_db_day,
                "数据库自动备份日期",
            ),
        }
        normalized_days: dict[str, str] = {}
        for key, (raw_day, label) in day_fields.items():
            day_expr = ConfigRepository._parse_cron_day(raw_day)
            try:
                CronTrigger(day=day_expr)
            except ValueError:
                return Result(
                    success=False,
                    message=f"{label} cron 表达式无效，支持如 *、*/3、1,15",
                )
            normalized_days[key] = day_expr

        hhmm_fields = {
            ConfigRepository.KEY_SCHEDULE_BAN_EXPIRED_TIME: (
                payload.schedule_ban_expired_time,
                "过期用户封禁时间",
            ),
            ConfigRepository.KEY_SCHEDULE_DELETE_BANNED_TIME: (
                payload.schedule_delete_banned_time,
                "已封禁账户删除时间",
            ),
            ConfigRepository.KEY_SCHEDULE_CLEANUP_INACTIVE_TIME: (
                payload.schedule_cleanup_inactive_time,
                "不在群成员清理时间",
            ),
            ConfigRepository.KEY_SCHEDULE_SETTLE_SCORES_TIME: (
                payload.schedule_settle_scores_time,
                "活跃度积分结算时间",
            ),
            ConfigRepository.KEY_SCHEDULE_CLEANUP_CACHE_TIME: (
                payload.schedule_cleanup_cache_time,
                "API 缓存清理时间",
            ),
            ConfigRepository.KEY_SCHEDULE_BACKUP_DB_TIME: (
                payload.schedule_backup_db_time,
                "数据库自动备份时间",
            ),
        }
        normalized_hhmm: dict[str, str] = {}
        for key, (raw_val, label) in hhmm_fields.items():
            parsed = ConfigRepository._parse_hhmm(raw_val, "")
            if not parsed:
                return Result(
                    success=False, message=f"{label} 格式无效，请使用 HH:MM（如 04:00）"
                )
            normalized_hhmm[key] = parsed

        if payload.schedule_request_expire_hours < 1:
            return Result(success=False, message="超时求片检查间隔至少为 1 小时")
        if payload.schedule_nsfw_retry_minutes < 1:
            return Result(success=False, message="NSFW 撤权重试间隔至少为 1 分钟")
        if payload.db_backup_retention_days < 0:
            return Result(success=False, message="数据库备份保留天数不能为负数")

        for key, value in normalized_days.items():
            await self.config_repo.set_settings(key, value)
        for key, value in normalized_hhmm.items():
            await self.config_repo.set_settings(key, value)
        await self.config_repo.set_settings(
            ConfigRepository.KEY_SCHEDULE_REQUEST_EXPIRE_HOURS,
            str(payload.schedule_request_expire_hours),
        )
        await self.config_repo.set_settings(
            ConfigRepository.KEY_SCHEDULE_NSFW_RETRY_MINUTES,
            str(payload.schedule_nsfw_retry_minutes),
        )
        await self.config_repo.set_settings(
            ConfigRepository.KEY_DB_BACKUP_RETENTION_DAYS,
            str(payload.db_backup_retention_days),
        )

        ops_cfg = await self.config_repo.get_ops_config()
        apply_ops_schedules(getattr(self.app.state, "scheduler", None), ops_cfg)

        return Result(success=True, message="定时任务与运维策略已保存并生效")

    async def get_nsfw_libraries_data(self, server_id: int) -> list[NsfwLibraryDto]:
        """获取服务器所有媒体库的 NSFW 状态"""
        server = await self.server_repo.get_by_id(server_id)
        if not server or server.id not in self.media_clients:
            raise ValueError("未找到服务器或未连接")

        client = self.media_clients[server.id]
        libraries = await client.get_libraries() or []

        # 解析当前已存储的 NSFW ID 列表
        current_ids = (
            set(server.nsfw_library_ids.split("|"))
            if server.nsfw_library_ids
            else set()
        )

        result = []
        for lib in libraries:
            lib_id = (
                getattr(lib, "ItemId", None)
                or getattr(lib, "Guid", None)
                or getattr(lib, "Id", None)
            )
            if not lib_id:
                continue

            result.append(
                NsfwLibraryDto(
                    id=lib_id, name=lib.Name, is_nsfw=(lib_id in current_ids)
                )
            )
        return result

    async def toggle_nsfw_library(self, server_id: int, lib_id: str) -> Result:
        """切换 nsfw 媒体库设置"""
        server = await self.server_repo.get_by_id(server_id)
        if not server:
            return Result(False, "服务器不存在")

        client = self.media_clients.get(server_id)
        if not client:
            return Result(False, "客户端未运行")

        is_emby = server.server_type == ServerType.EMBY
        nsfw_ids = (
            {i for i in server.nsfw_library_ids.split("|") if i}
            if server.nsfw_library_ids
            else set()
        )
        nsfw_sub_ids = (
            {i for i in server.nsfw_sub_library_ids.split("|") if i}
            if server.nsfw_sub_library_ids
            else set()
        )

        sub_folders: list[MediaFolder] | None = None

        if is_emby:
            sub_folders = await client.get_selectable_media_folders()

        if lib_id in nsfw_ids:
            nsfw_ids.remove(lib_id)
            if is_emby:
                nsfw_sub_ids = {
                    sub_id
                    for sub_id in nsfw_sub_ids
                    if not sub_id.startswith(f"{lib_id}_")
                }
            action = "移除"
        else:
            nsfw_ids.add(lib_id)
            if is_emby and sub_folders:
                for folder in sub_folders:
                    if folder.Guid == lib_id:
                        nsfw_sub_ids.update(
                            f"{lib_id}_{sub.Id}" for sub in (folder.SubFolders or [])
                        )
            action = "添加"

        await self.server_repo.update_nsfw_config(server_id, lib_ids="|".join(nsfw_ids))
        if is_emby:
            await self.server_repo.update_nsfw_config(
                server_id, sub_lib_ids="|".join(nsfw_sub_ids)
            )

        return Result(success=True, message=f"已{action}该媒体库。")

    async def add_server(
        self,
        name: str,
        server_type: str,
        url: str,
        api_key: str,
        registration_expiry_months: int = 1,
        registration_pin_announcement: bool = False,
        allow_request: bool = False,
        request_points_mode: str = "fixed",
        request_points_fixed: int = 0,
        request_points_ratio: float = 0.0,
        allow_nfo: bool = True,
        enable_mkv_process: bool = True,
        enable_llm_translate: bool = True,
        enable_watch_time: bool = True,
        enable_watch_time_renewal: bool = False,
        watch_time_renewal_threshold_seconds: int = 0,
        enable_traffic: bool = False,
        enable_traffic_alert: bool = True,
        enable_traffic_auto_suspend: bool = False,
        traffic_quota_bytes: int = 0,
        allow_traffic_pack: bool = False,
        traffic_pack_points_mode: str = "fixed",
        traffic_pack_points_fixed: int = 50,
        traffic_pack_points_ratio: float = 0.5,
        traffic_pack_size_gib: float = 10.0,
        default_user_policy: str | None = None,
        qb_username: str | None = None,
        qb_torrent_limit: int = 43200,
        qb_server_id: int | None = None,
    ) -> Result:
        """添加新服务器并初始化运行期客户端连接。

        副作用：校验单服定价并向数据库写入服务器记录，按类型初始化客户端映射并刷新流量路由缓存；
        若客户端初始化失败则自动回滚删除已创建的服务器记录。

        Args:
            name: 服务器显示名称。
            server_type: 服务器类型标识（``emby`` / ``jellyfin`` / ``sonarr`` / ``radarr`` / ``qbittorrent``）。
            url: 服务器访问基础 URL。
            api_key: 鉴权密钥或登录密码。
            registration_expiry_months: 注册及续期有效自然月数（最小 1）。
            allow_request: 是否开启求片功能。
            request_points_mode: 求片定价模式。
            request_points_fixed: 求片固定积分。
            request_points_ratio: 求片比例系数。
            allow_nfo: 是否开启 NFO 生成功能。
            enable_mkv_process: 是否开启服务器级 MKV 清理子开关。
            enable_llm_translate: 是否开启服务器级 LLM 翻译子开关。
            enable_watch_time: 是否开启有效播放时长采集。
            enable_watch_time_renewal: 是否开启时长保活续期。
            watch_time_renewal_threshold_seconds: 时长保活门槛秒数。
            enable_traffic: 是否开启流量采集。
            enable_traffic_alert: 是否开启超流通知。
            enable_traffic_auto_suspend: 是否开启超流自动停用。
            traffic_quota_bytes: 月基础流量配额字节数。
            allow_traffic_pack: 是否允许兑换流量包。
            traffic_pack_points_mode: 流量包定价模式。
            traffic_pack_points_fixed: 流量包固定积分。
            traffic_pack_points_ratio: 流量包比例系数。
            traffic_pack_size_gib: 流量包单包容量（GiB）。
            qb_username: qBittorrent 用户名（可选）。
            qb_torrent_limit: qBittorrent 活跃种子限制数。
            qb_server_id: 关联的 qBittorrent 服务器 ID（可选）。

        Returns:
            包含添加结果状态与提示文案的 ``Result`` 对象。
        """
        pricing_err = self.validate_server_pricing(
            request_points_mode=request_points_mode,
            request_points_fixed=request_points_fixed,
            request_points_ratio=request_points_ratio,
            traffic_pack_points_mode=traffic_pack_points_mode,
            traffic_pack_points_fixed=traffic_pack_points_fixed,
            traffic_pack_points_ratio=traffic_pack_points_ratio,
            traffic_pack_size_gib=traffic_pack_size_gib,
        )
        if pricing_err is not None:
            return pricing_err

        if qb_server_id is not None:
            qb_target = await self.server_repo.get_by_id(qb_server_id)
            if not qb_target or qb_target.server_type != ServerType.QBITTORRENT:
                return Result(False, "绑定的 qBittorrent 服务器不存在或类型不匹配。")

        try:
            # 默认优先级设为 0
            instance = await self.server_repo.add(
                name,
                server_type,
                url,
                api_key,
                priority=0,
                registration_expiry_months=registration_expiry_months,
                registration_pin_announcement=registration_pin_announcement,
                allow_request=allow_request,
                request_points_mode=request_points_mode,
                request_points_fixed=request_points_fixed,
                request_points_ratio=request_points_ratio,
                allow_nfo=allow_nfo,
                enable_mkv_process=enable_mkv_process,
                enable_llm_translate=enable_llm_translate,
                enable_watch_time=enable_watch_time,
                enable_watch_time_renewal=enable_watch_time_renewal,
                watch_time_renewal_threshold_seconds=watch_time_renewal_threshold_seconds,
                enable_traffic=enable_traffic,
                enable_traffic_alert=enable_traffic_alert,
                enable_traffic_auto_suspend=enable_traffic_auto_suspend,
                traffic_quota_bytes=traffic_quota_bytes,
                allow_traffic_pack=allow_traffic_pack,
                traffic_pack_points_mode=traffic_pack_points_mode,
                traffic_pack_points_fixed=traffic_pack_points_fixed,
                traffic_pack_points_ratio=traffic_pack_points_ratio,
                traffic_pack_size_gib=traffic_pack_size_gib,
                default_user_policy=default_user_policy,
                qb_username=qb_username,
                qb_torrent_limit=qb_torrent_limit,
                qb_server_id=qb_server_id,
            )
        except IntegrityError:
            return Result(False, "服务器名称已存在，请勿重复添加。")
        except SQLAlchemyError as e:
            logger.error("数据库错误 when add_server: {}", e)
            return Result(False, "系统数据库错误，请联系管理员")
        except Exception as e:  # pylint: disable=broad-exception-caught
            return Result(False, f"添加失败: {e!s}")

        try:
            new_client = None
            if server_type == ServerType.EMBY:
                new_client = EmbyClient(
                    httpx2.AsyncClient(base_url=f"{url}/emby"), api_key
                )
                self.media_clients[instance.id] = new_client
            elif server_type == ServerType.JELLYFIN:
                new_client = JellyfinClient(httpx2.AsyncClient(base_url=url), api_key)
                self.media_clients[instance.id] = new_client
            elif server_type == ServerType.SONARR:
                new_client = SonarrClient(httpx2.AsyncClient(base_url=url), api_key)
                self.sonarr_clients[instance.id] = new_client
            elif server_type == ServerType.RADARR:
                new_client = RadarrClient(httpx2.AsyncClient(base_url=url), api_key)
                self.radarr_clients[instance.id] = new_client
            elif server_type == ServerType.QBITTORRENT:
                new_client = self._build_qb_client(url, api_key, qb_username)
                await new_client.login()
                self.qb_clients[instance.id] = new_client

            if new_client is not None:
                attach_external_client_hooks(
                    new_client,
                    app=self.app,
                    server_id=instance.id,
                    server_name=name,
                    server_type=str(server_type),
                )

            invalidate_traffic_server_cache(self.app)
            return Result(
                True,
                TelegramMessage.render_markdown(
                    t"✅ 服务器 **{name}** 添加成功并已上线！"
                ),
            )

        except httpx2.HTTPError as e:
            # 初始化连接失败
            await self.server_repo.delete(instance.id)
            return Result(
                False,
                TelegramMessage.render_markdown(t"❌ 连接服务器失败 (已回滚): {e}"),
            )
        except Exception as e:  # pylint: disable=broad-exception-caught
            # 其他初始化失败，回滚数据库
            await self.server_repo.delete(instance.id)
            return Result(
                False,
                TelegramMessage.render_markdown(t"❌ 客户端初始化失败 (已回滚): {e!s}"),
            )

    async def delete_server(self, server_id: int) -> Result:
        """删除服务器并清理其关联的心跳任务与全部媒体账号生命周期单次调度任务

        副作用：移除该服务器的 Emby 心跳及全部媒体账号生命周期调度任务，关闭并移除运行期客户端连接，
        从数据库删除服务器记录并使流量服务器路由缓存失效。

        Args:
            server_id: 待删除的服务器实例 ID。

        Returns:
            表示删除完成的 ``Result`` 对象。
        """
        scheduler = getattr(self.app.state, "scheduler", None)
        remove_emby_heartbeat_job(scheduler, server_id)
        remove_server_lifecycle_jobs(scheduler, server_id)
        remove_server_translate_jobs(scheduler, server_id)
        from services.registration_announcement_service import (
            close_pinned_announcement_before_delete,
        )

        # 删除服务器记录前先取消其主群开放注册置顶公告并标记已关闭
        await close_pinned_announcement_before_delete(self.app, self.session, server_id)
        if server_id in self.media_clients:
            del self.media_clients[server_id]
        if server_id in self.sonarr_clients:
            del self.sonarr_clients[server_id]
        if server_id in self.radarr_clients:
            del self.radarr_clients[server_id]
        qb_client = self.qb_clients.pop(server_id, None)
        if qb_client is not None:
            with contextlib.suppress(Exception):
                await qb_client.close()

        await self.server_repo.delete(server_id)
        invalidate_traffic_server_cache(self.app)
        return Result(True, "服务器已删除")
