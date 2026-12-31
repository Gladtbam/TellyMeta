import contextlib

import httpx2
from fastapi import FastAPI
from loguru import logger
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from clients.ai_client import AIClientWarper
from clients.cached_tmdb_client import CachedTmdbClient
from clients.cached_tvdb_client import CachedTvdbClient
from clients.media_service import MediaService
from clients.radarr_client import RadarrClient
from clients.sonarr_client import SonarrClient
from core.config import get_settings
from core.crontab import CrontabError, normalize_crontab
from core.economy_policy import parse_discount_timestamp
from core.telegram_manager import TelethonClientWarper
from core.time_utils import utc_now
from core.url_utils import is_http_url, is_same_host
from models.blind_boxes import BlindBoxConfigDto
from models.emby import MediaFolder
from models.giveaways import CODE_PRIZES, GiveawayConfigDto
from models.orm import MEDIA_SERVER_TYPES, BoxPrizeKind, ServerType
from models.schemas import (
    AdminDto,
    ArrServerDto,
    BindingDto,
    ChatDropGamesConfigUpdateDto,
    GroupFilterConfigUpdateDto,
    JoinNoticeConfigUpdateDto,
    LeaderboardConfigUpdateDto,
    LibraryDto,
    LlmConfigUpdateDto,
    MetadataConfigUpdateDto,
    NsfwLibraryDto,
    OpsConfigUpdateDto,
    PointsConfigUpdateDto,
    PolicyConfigUpdateDto,
    QualityProfileDto,
    RootFolderDto,
    SubtitleConfigUpdateDto,
    TrafficConfigUpdateDto,
    WatchTimeConfigUpdateDto,
)
from repositories.binding_repo import BindingRepository
from repositories.config_repo import ConfigRepository
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from services.account_service import AccountService
from services.accounts.traffic import format_traffic_release_summary
from services.group_filter import parse_commands, parse_keywords, parse_messages
from services.job_schedule import apply_ops_schedules
from services.join_notice import normalize_join_notice
from services.notification_service import resolve_tg_display_names
from services.points_discount_announcement_service import (
    DiscountCloseReason,
    sync_points_discount_announcement,
)
from services.result import Result
from services.server_clients import (
    create_http_client,
)
from services.traffic_service import (
    sync_traffic_listener,
)
from services.watch_time.heartbeat import reschedule_emby_heartbeat_jobs
from services.watch_time_service import stop_watch_time_tracking

settings = get_settings()

_MAX_INTERVAL_SECONDS = 3600
_SCHEDULE_LABELS = {
    "schedule_ban_expired": "封禁过期账号",
    "schedule_delete_banned": "删除封禁到期的账号",
    "schedule_cleanup_inactive": "清理已退群的用户",
    "schedule_settle_scores": "结算发言积分",
    "schedule_cleanup_cache": "清理缓存",
    "schedule_backup_db": "备份数据库",
}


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

    async def reload_ai_client(self) -> AIClientWarper | None:
        """根据数据库中的 LLM 配置重新加载或关闭全局 AI 客户端。

        Returns:
            启用且配置了 API Key 时返回新建的 ``AIClientWarper``，否则返回 ``None``。
        """
        old_client: AIClientWarper | None = getattr(self.app.state, "ai_client", None)
        self.app.state.ai_client = None
        if old_client is not None:
            with contextlib.suppress(Exception):
                await old_client.close()

        llm_cfg = await self.config_repo.get_llm_config()
        if not llm_cfg["enable_llm_translate"] or not llm_cfg["ai_api_key"]:
            return None
        try:
            self.app.state.ai_client = AIClientWarper(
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
        except (httpx2.InvalidURL, ValueError, TypeError) as exc:
            # 翻译只是附加功能，配置有误时不能影响程序启动
            logger.error("AI 翻译配置无效，已停用翻译: {}", exc)
        return self.app.state.ai_client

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
                client=create_http_client("https://api.themoviedb.org/3"),
                api_key=meta_cfg["tmdb_api_key"],
            )

        if meta_cfg["tvdb_api_key"]:
            tvdb_client = CachedTvdbClient(
                client=create_http_client("https://api4.thetvdb.com/v4"),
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
            (
                repo.KEY_GAME_TRIGGER_PROBABILITY,
                f"{payload.trigger_probability:.4f}".rstrip("0").rstrip("."),
            ),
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
            (
                repo.KEY_GAME_SUDOKU_ENABLED,
                "true" if payload.sudoku_enabled else "false",
            ),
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
            (
                repo.KEY_GAME_REWARD_TRAFFIC_RATIO,
                f"{payload.reward_traffic_ratio:.2f}".rstrip("0").rstrip("."),
            ),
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

    async def list_admins(self) -> list[AdminDto]:
        """列出主群管理员，以及已不是群管理员但仍有 Bot 管理权限的用户。"""
        bot_admins: set[int] = self.app.state.admin_ids
        group_admins = await self.client.get_chat_admins()
        # 群组可能在运行期间转让
        self.app.state.creator_id = next(
            (admin.user.id for admin in group_admins if admin.is_creator),
            self.app.state.creator_id,
        )
        result = [
            AdminDto(
                id=user.id,
                name=f"{user.first_name or ''} {user.last_name or ''}".strip(),
                username=user.username,
                is_bot_admin=user.id in bot_admins,
                is_creator=is_creator,
            )
            for user, is_creator in group_admins
        ]
        others = sorted(bot_admins - {admin.id for admin in result})
        names = await resolve_tg_display_names(self.app, others)
        result += [
            AdminDto(id=uid, name=name, is_bot_admin=True, is_group_admin=False)
            for uid, name in zip(others, names, strict=True)
        ]
        return result

    async def toggle_admin(self, user_id: int) -> Result:
        """切换用户的管理员状态。
        Args:
            user_id (int): 用户的 Telegram ID。
        Returns:
            Result: 包含操作结果的对象。
        """
        admin_ids: set[int] = self.app.state.admin_ids
        if user_id in admin_ids:
            if user_id == self.app.state.creator_id:
                return Result(success=False, message="不能撤销群组创建者的权限")
            await self.telegram_repo.toggle_admin(user_id, is_admin=False)
            admin_ids.discard(user_id)
            return Result(success=True, message=f"已撤销用户 {user_id} 的管理员权限。")
        await self.telegram_repo.toggle_admin(user_id, is_admin=True)
        admin_ids.add(user_id)
        return Result(success=True, message=f"已授予用户 {user_id} 管理员权限。")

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
                    ConfigRepository.KEY_ENABLE_WATCH_TIME_LEADERBOARD,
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
                await stop_watch_time_tracking(self.app, self.session, None)
            elif key == ConfigRepository.KEY_ENABLE_TRAFFIC:
                try:
                    await sync_traffic_listener(self.app)
                except (OSError, ValueError) as exc:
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

        if not is_http_url(base_url):
            return Result(
                success=False, message="Base URL 无效，应以 http:// 或 https:// 开头"
            )

        # 保留掩码对应的已有密钥，仅在输入新密钥或显式清空时覆盖
        submitted_key = payload.ai_api_key.strip()
        if not submitted_key.isascii():
            return Result(
                success=False, message="API Key 含有中文或全角字符，请重新复制"
            )
        saved = await self.config_repo.get_llm_config()
        if (
            submitted_key == "******"
            and saved["ai_api_key"]
            and not is_same_host(str(saved["ai_base_url"]), base_url)
        ):
            # 否则任何管理员都能把地址改成自己的服务器来取得已隐藏的密钥
            return Result(success=False, message="更换了接口地址，请重新填写 API Key")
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
        if payload.points_checkin_max < payload.points_checkin_min:
            return Result(success=False, message="签到积分最大值不能小于最小值")
        if payload.points_checkin_consecutive_bonus < 0:
            return Result(success=False, message="连签额外奖励不能为负数")
        if payload.points_checkin_lucky_interval < 0:
            return Result(success=False, message="幸运签到周期不能为负数")
        if payload.points_message_daily_cap < 0 or payload.points_spam_threshold < 0:
            return Result(success=False, message="发言积分上限与刷屏阈值不能为负数")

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
                    payload.points_discount_apply_rename,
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
            ConfigRepository.KEY_POINTS_DISCOUNT_APPLY_RENAME: (
                "true" if payload.points_discount_apply_rename else "false"
            ),
            ConfigRepository.KEY_POINTS_DISCOUNT_APPLY_TRAFFIC_PACK: (
                "true" if payload.points_discount_apply_traffic_pack else "false"
            ),
            ConfigRepository.KEY_POINTS_DISCOUNT_PIN_ANNOUNCEMENT: (
                "true" if payload.points_discount_pin_announcement else "false"
            ),
            ConfigRepository.KEY_POINTS_DISCOUNT_PIN_NOTIFY: (
                "true" if payload.points_discount_pin_notify else "false"
            ),
        }
        for key, value in items.items():
            await self.config_repo.set_settings(key, value)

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

    async def update_policy_config(self, payload: PolicyConfigUpdateDto) -> Result:
        """校验并保存入群验证超时与账号/求片宽限期配置。

        Args:
            payload: 策略与宽限期配置更新请求体。

        Returns:
            操作结果。
        """
        if payload.verification_timeout_minutes < 1:
            return Result(success=False, message="入群验证超时时间至少为 1 分钟")
        if payload.verification_timeout_minutes > ConfigRepository.MAX_INTERVAL_MINUTES:
            return Result(success=False, message="入群验证超时时间不能超过 7 天")
        if not (
            0
            <= payload.welcome_message_keep_minutes
            <= ConfigRepository.MAX_WELCOME_KEEP_MINUTES
        ):
            return Result(success=False, message="欢迎消息最多保留 1440 分钟")
        if not (
            0
            <= payload.verification_max_failures
            <= ConfigRepository.MAX_VERIFICATION_FAILURES
        ):
            return Result(success=False, message="验证失败次数上限应为 0 到 100")
        days = (
            payload.account_delete_grace_days,
            payload.account_renew_advance_days,
            payload.request_expire_days,
        )
        if max(days) > ConfigRepository.MAX_DAYS:
            return Result(
                success=False, message=f"天数不能超过 {ConfigRepository.MAX_DAYS}"
            )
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
            ConfigRepository.KEY_VERIFICATION_MAX_FAILURES: str(
                payload.verification_max_failures
            ),
            ConfigRepository.KEY_WELCOME_KEEP_MINUTES: str(
                payload.welcome_message_keep_minutes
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
        if max(payload.heartbeat_interval_seconds, payload.disconnect_grace_seconds) > (
            _MAX_INTERVAL_SECONDS
        ):
            return Result(success=False, message="心跳间隔与宽限窗口不能超过 1 小时")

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

    async def update_group_filter_config(
        self, payload: GroupFilterConfigUpdateDto
    ) -> Result:
        """保存主群的指令与消息名单，立即生效。"""
        repo = self.config_repo
        try:
            lists = {
                repo.KEY_COMMAND_BLACKLIST: parse_commands(payload.command_blacklist),
                repo.KEY_COMMAND_WHITELIST: parse_commands(payload.command_whitelist),
                repo.KEY_UNSCORED_MESSAGES: parse_messages(payload.unscored_messages),
                repo.KEY_BLOCKED_MESSAGES: parse_messages(payload.blocked_messages),
                repo.KEY_BLOCKED_KEYWORDS: parse_keywords(payload.blocked_keywords),
            }
        except ValueError as exc:
            return Result(success=False, message=str(exc))
        for key, entries in lists.items():
            await repo.set_settings(key, "\n".join(entries))
        # 最后切换限制方式，避免新方式短暂套用旧名单而误伤
        await repo.set_settings(
            repo.KEY_COMMAND_FILTER_MODE, payload.command_filter_mode
        )
        return Result(success=True, message="名单已保存并生效")

    async def update_join_notice_config(
        self, payload: JoinNoticeConfigUpdateDto
    ) -> Result:
        """保存入群须知，对之后打开验证页面的人生效。"""
        policy = await self.config_repo.get_policy_config()
        try:
            items = normalize_join_notice(
                payload, policy["verification_timeout_minutes"]
            )
        except ValueError as exc:
            return Result(success=False, message=str(exc))
        for key, value in items.items():
            await self.config_repo.set_settings(key, value)
        return Result(success=True, message="入群须知已保存并生效")

    async def update_subtitle_config(self, payload: SubtitleConfigUpdateDto) -> Result:
        """保存允许的字幕格式与每人每天的上限，对之后的上传生效。"""
        repo = self.config_repo
        await repo.set_settings(
            repo.KEY_SUBTITLE_FORMATS, ",".join(payload.subtitle_formats)
        )
        await repo.set_settings(
            repo.KEY_SUBTITLE_DAILY_UPLOADS, str(payload.subtitle_daily_uploads)
        )
        await repo.set_settings(
            repo.KEY_SUBTITLE_DAILY_MB, str(payload.subtitle_daily_mb)
        )
        return Result(success=True, message="上传字幕的设置已保存并生效")

    async def update_giveaway_config(self, payload: GiveawayConfigDto) -> Result:
        """保存红包与抽奖的设置，对之后发出的红包和抽奖生效。"""
        repo = self.config_repo
        values = {
            repo.KEY_RED_PACKET_MEMBERS_CAN_SEND: str(
                payload.red_packet_members_can_send
            ).lower(),
            repo.KEY_RED_PACKET_DAILY_POINTS: str(payload.red_packet_daily_points),
            repo.KEY_RED_PACKET_MIN_SHARES: str(payload.red_packet_min_shares),
            repo.KEY_RED_PACKET_EXPIRE_HOURS: str(payload.red_packet_expire_hours),
            repo.KEY_GIVEAWAY_TOPIC_ID: str(payload.giveaway_topic_id),
        }
        for key, value in values.items():
            await repo.set_settings(key, value)
        return Result(success=True, message="红包与抽奖的设置已保存并生效")

    async def update_blind_box_config(self, payload: BlindBoxConfigDto) -> Result:
        """保存盲盒的设置，对之后请求的盲盒生效。"""
        media_servers = {
            server.id
            for server in await self.server_repo.get_all_enabled()
            if server.server_type in MEDIA_SERVER_TYPES
        }
        if any(
            prize.kind in CODE_PRIZES and prize.server_id not in media_servers
            for prize in payload.prizes
        ):
            return Result(False, "激活码所属的媒体服务器不存在或已停用。")
        if (
            any(prize.kind == BoxPrizeKind.TRAFFIC for prize in payload.prizes)
            and not await self.config_repo.is_traffic_enabled()
        ):
            return Result(False, "流量统计已关闭，盲盒里不能放流量包。")
        await self.config_repo.set_settings(
            self.config_repo.KEY_BLIND_BOX, payload.model_dump_json()
        )
        return Result(success=True, message="盲盒的设置已保存并生效")

    async def update_leaderboard_config(
        self, payload: LeaderboardConfigUpdateDto
    ) -> Result:
        """保存观看时长榜的发布时间，并立即调整定时任务。"""
        hhmm = ConfigRepository._parse_hhmm(
            payload.schedule_watch_time_leaderboard_time, ""
        )
        if not hhmm:
            return Result(
                success=False, message="发布时间格式无效，请使用 HH:MM（如 10:00）"
            )
        await self.config_repo.set_settings(
            ConfigRepository.KEY_SCHEDULE_WATCH_TIME_LEADERBOARD_WEEKDAY,
            str(payload.schedule_watch_time_leaderboard_weekday),
        )
        await self.config_repo.set_settings(
            ConfigRepository.KEY_SCHEDULE_WATCH_TIME_LEADERBOARD_TIME, hhmm
        )
        apply_ops_schedules(
            getattr(self.app.state, "scheduler", None),
            await self.config_repo.get_ops_config(),
        )
        return Result(success=True, message="榜单发布时间已保存并生效")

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
        if payload.flush_interval_seconds > _MAX_INTERVAL_SECONDS:
            return Result(success=False, message="内存聚合刷盘间隔不能超过 1 小时")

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
        except (OSError, ValueError) as exc:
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
            with contextlib.suppress(OSError, ValueError):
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
        schedules: dict[str, str] = {}
        for name, label in _SCHEDULE_LABELS.items():
            try:
                schedules[name] = normalize_crontab(getattr(payload, name))
            except CrontabError as exc:
                return Result(success=False, message=f"{label}：{exc}")

        if payload.schedule_request_expire_hours < 1:
            return Result(success=False, message="超时求片检查间隔至少为 1 小时")
        if payload.schedule_nsfw_retry_minutes < 1:
            return Result(success=False, message="NSFW 撤权重试间隔至少为 1 分钟")
        if payload.schedule_request_expire_hours > ConfigRepository.MAX_INTERVAL_HOURS:
            return Result(success=False, message="超时求片检查间隔不能超过 30 天")
        if payload.schedule_nsfw_retry_minutes > ConfigRepository.MAX_INTERVAL_MINUTES:
            return Result(success=False, message="NSFW 撤权重试间隔不能超过 7 天")
        if not 0 <= payload.db_backup_retention_days <= ConfigRepository.MAX_DAYS:
            return Result(
                success=False,
                message=f"数据库备份保留天数应在 0 到 {ConfigRepository.MAX_DAYS} 之间",
            )

        for name, expression in schedules.items():
            await self.config_repo.set_settings(
                ConfigRepository.schedule_key(name), expression
            )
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

        await self.server_repo.update(server_id, nsfw_library_ids="|".join(nsfw_ids))
        if is_emby:
            await self.server_repo.update(
                server_id, nsfw_sub_library_ids="|".join(nsfw_sub_ids)
            )

        return Result(success=True, message=f"已{action}该媒体库。")
