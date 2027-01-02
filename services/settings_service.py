import contextlib
from datetime import datetime

import httpx2
from fastapi import FastAPI
from loguru import logger
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from clients.ai_client import AIClientWarper
from clients.cached_tmdb_client import CachedTmdbClient
from clients.cached_tvdb_client import CachedTvdbClient
from core.config import get_settings
from core.crontab import CrontabError, normalize_crontab
from core.economy_policy import parse_discount_timestamp
from core.telegram_manager import TelethonClientWarper
from core.time_utils import utc_now
from core.url_utils import is_http_url, is_same_host
from models.blind_boxes import BlindBoxConfigDto
from models.games import RiddleBankUpdateDto
from models.giveaways import CODE_PRIZES, GiveawayConfigDto
from models.orm import MEDIA_SERVER_TYPES, BoxPrizeKind
from models.schemas import (
    AdminDto,
    ChatDropGamesConfigUpdateDto,
    GroupFilterConfigUpdateDto,
    HumanCheckConfigUpdateDto,
    JoinNoticeConfigUpdateDto,
    JoinWelcomeConfigUpdateDto,
    LeaderboardConfigUpdateDto,
    LlmConfigUpdateDto,
    MetadataConfigUpdateDto,
    OpsConfigUpdateDto,
    PointsConfigUpdateDto,
    PolicyConfigUpdateDto,
    SubtitleConfigUpdateDto,
    TrafficConfigUpdateDto,
    UsernameConfigUpdateDto,
    WatchTimeConfigUpdateDto,
)
from repositories import settings_schema as schema
from repositories.config_repo import ConfigRepository
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from services.account_service import AccountService
from services.accounts.blocked_names import parse_blocked_names
from services.accounts.traffic import format_traffic_release_summary
from services.games.riddle_rules import list_builtin_riddles, list_riddles
from services.group_filter import parse_commands, parse_keywords, parse_messages
from services.group_members import resolve_tg_display_names
from services.human_check import find_key_problem
from services.job_schedule import apply_ops_schedules
from services.join_notice import normalize_join_notice
from services.join_welcome import normalize_join_welcome
from services.points_discount_announcement_service import (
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


def _to_timestamp(moment: datetime | None) -> str:
    return str(int(moment.timestamp())) if moment else "0"


class SettingsServices:
    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
        self.session = session
        self.client: TelethonClientWarper = app.state.telethon_client
        self.telegram_repo = TelegramRepository(session)
        self.config_repo = ConfigRepository(session)
        self.server_repo = ServerRepository(session)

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

        llm_cfg = self.config_repo.get_llm_config()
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

        meta_cfg = self.config_repo.get_metadata_config()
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
        submitted = {name: key.strip() for name, key in payload.model_dump().items()}
        # 掩码表示没有修改
        changed = {name: key for name, key in submitted.items() if key != "******"}
        await self.config_repo.save_group(schema.METADATA, changed)

        await self.reload_metadata_clients()
        return Result(success=True, message="TMDB/TVDB 元数据配置已保存并生效")

    async def update_chat_drop_games_config(
        self, payload: ChatDropGamesConfigUpdateDto
    ) -> Result:
        """持久化聊天掉落与限时小游戏全量配置并即时同步内存配置缓存。"""
        await self.config_repo.save_group(schema.GAMES, payload.model_dump())
        return Result(success=True, message="聊天掉落与限时小游戏配置已保存并生效")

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

    async def toggle_system_setting(self, key: str) -> Result:
        """切换系统功能开关设置。

        Args:
            key: 数据库配置键名。

        Returns:
            切换结果与提示文案。
        """
        try:
            enabled = not self.config_repo.is_on(key)
            await self.config_repo.set_switch(key, enabled)

            if key == ConfigRepository.KEY_ENABLE_LLM_TRANSLATE:
                await self.reload_ai_client()
            elif key == ConfigRepository.KEY_ENABLE_WATCH_TIME and not enabled:
                # 全局关闭播放时长统计时停用所有活跃会话并清空全部 Emby 心跳（保留历史累计）
                await stop_watch_time_tracking(self.app, self.session, None)
            elif key == ConfigRepository.KEY_ENABLE_TRAFFIC:
                try:
                    await sync_traffic_listener(self.app)
                except (OSError, ValueError) as exc:
                    # 端口占用等监听启动异常时回滚开关状态，避免管理端显示开启但实际未监听
                    await self.config_repo.set_switch(key, not enabled)
                    return Result(
                        success=False,
                        message=f"流量 UDP 监听切换失败: {exc!s}",
                    )
                if not enabled:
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

            elif key == ConfigRepository.KEY_ENABLE_POINTS:
                # 关闭积分时折扣随之失效，撤下置顶的公告；重新开启时恢复
                await sync_points_discount_announcement(
                    self.app,
                    self.session,
                    close_reason="manual" if enabled else "points_disabled",
                )

            status_text = "开启" if enabled else "关闭"
            label = schema.POINTS_SWITCH_LABELS.get(key)
            if label is not None:
                if enabled and not self.config_repo.is_points_enabled():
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
        saved = self.config_repo.get_llm_config()
        if (
            submitted_key == "******"
            and saved["ai_api_key"]
            and not is_same_host(str(saved["ai_base_url"]), base_url)
        ):
            # 否则任何管理员都能把地址改成自己的服务器来取得已隐藏的密钥
            return Result(success=False, message="更换了接口地址，请重新填写 API Key")
        values = payload.model_dump() | {
            "ai_api_key": submitted_key,
            "ai_base_url": base_url,
            "ai_model": model,
        }
        if submitted_key == "******":
            del values["ai_api_key"]
        await self.config_repo.save_group(schema.LLM, values)

        client = await self.reload_ai_client()
        llm_cfg = self.config_repo.get_llm_config()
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
        if payload.points_message_pool < 1:
            return Result(success=False, message="发放总量至少为 1 积分")
        if payload.points_message_pool_per_speaker < 0:
            return Result(success=False, message="每人增加的总量不能为负数")
        if not 0 <= payload.points_message_interval_seconds <= 86400:
            return Result(success=False, message="计分间隔必须在 0 到 86400 秒之间")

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

        await self.config_repo.save_group(
            schema.POINTS,
            payload.model_dump()
            | {
                "points_discount_rate": discount_rate,
                "points_discount_start_at": _to_timestamp(start_dt),
                "points_discount_end_at": _to_timestamp(end_dt),
            },
        )

        warning = await sync_points_discount_announcement(self.app, self.session)
        return Result(
            success=True,
            message="积分、签到与续费规则已保存并生效"
            + (f"（{warning}）" if warning else ""),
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
        if payload.verification_timeout_minutes > schema.MAX_INTERVAL_MINUTES:
            return Result(success=False, message="入群验证超时时间不能超过 7 天")
        if not (
            0 <= payload.verification_max_failures <= schema.MAX_VERIFICATION_FAILURES
        ):
            return Result(success=False, message="验证失败次数上限应为 0 到 100")
        days = (
            payload.account_delete_grace_days,
            payload.account_renew_advance_days,
            payload.request_expire_days,
        )
        if max(days) > schema.MAX_DAYS:
            return Result(success=False, message=f"天数不能超过 {schema.MAX_DAYS}")
        if payload.account_delete_grace_days < 0:
            return Result(success=False, message="过期账号删除宽限期不能为负数")
        if payload.account_renew_advance_days < 0:
            return Result(success=False, message="允许提前续期天数不能为负数")
        if payload.request_expire_days < 1:
            return Result(success=False, message="待审核求片超时天数至少为 1 天")

        await self.config_repo.save_group(schema.POLICY, payload.model_dump())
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

        await self.config_repo.save_group(
            schema.WATCH_TIME,
            {
                f"watch_time_{name}": value
                for name, value in payload.model_dump().items()
            },
        )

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
        try:
            lists = {
                "command_blacklist": parse_commands(payload.command_blacklist),
                "command_whitelist": parse_commands(payload.command_whitelist),
                "unscored_messages": parse_messages(payload.unscored_messages),
                "blocked_messages": parse_messages(payload.blocked_messages),
                "blocked_keywords": parse_keywords(payload.blocked_keywords),
            }
        except ValueError as exc:
            return Result(success=False, message=str(exc))
        await self.config_repo.save_group(
            schema.GROUP_FILTER,
            {name: "\n".join(entries) for name, entries in lists.items()}
            | {"command_filter_mode": payload.command_filter_mode},
        )
        return Result(success=True, message="名单已保存并生效")

    async def update_username_config(self, payload: UsernameConfigUpdateDto) -> Result:
        """保存禁用的用户名，对之后的注册与改名生效，已有账号不受影响。"""
        try:
            lists = {
                name: parse_blocked_names(raw)
                for name, raw in payload.model_dump().items()
            }
        except ValueError as exc:
            return Result(success=False, message=str(exc))
        await self.config_repo.save_group(
            schema.USERNAMES,
            {name: "\n".join(entries) for name, entries in lists.items()},
        )
        return Result(success=True, message="禁用的用户名已保存并生效")

    async def update_join_welcome_config(
        self, payload: JoinWelcomeConfigUpdateDto
    ) -> Result:
        """保存欢迎消息与禁言时长，对之后入群的人生效。"""
        try:
            items = normalize_join_welcome(payload)
        except ValueError as exc:
            return Result(success=False, message=str(exc))
        await self.config_repo.save_group(schema.JOIN_WELCOME, items)
        return Result(success=True, message="欢迎消息与新成员禁言已保存并生效")

    async def update_human_check_config(
        self, payload: HumanCheckConfigUpdateDto
    ) -> Result:
        """保存真人验证的密钥；只有用它们实际通过一次验证才会启用。"""
        site_key = payload.turnstile_site_key.strip()
        secret_key = payload.turnstile_secret_key.strip()
        is_disabling = not site_key and not secret_key
        if not is_disabling and (
            problem := await find_key_problem(site_key, secret_key, payload.token)
        ):
            return Result(success=False, message=problem)
        await self.config_repo.save_group(
            schema.HUMAN_CHECK,
            {"turnstile_site_key": site_key, "turnstile_secret_key": secret_key},
        )
        return Result(
            success=True,
            message="真人验证已停用，改用图片验证码"
            if is_disabling
            else "真人验证已启用",
        )

    async def update_join_notice_config(
        self, payload: JoinNoticeConfigUpdateDto
    ) -> Result:
        """保存入群须知，对之后打开验证页面的人生效。"""
        policy = self.config_repo.get_policy_config()
        try:
            items = normalize_join_notice(
                payload, policy["verification_timeout_minutes"]
            )
        except ValueError as exc:
            return Result(success=False, message=str(exc))
        await self.config_repo.save_group(schema.JOIN_NOTICE, items)
        return Result(success=True, message="入群须知已保存并生效")

    async def update_riddle_bank(self, payload: RiddleBankUpdateDto) -> Result:
        """保存脑筋急转弯的题库，对之后开始的局生效。"""
        builtin = {riddle.question for riddle in list_builtin_riddles()}
        config = {
            "riddle_use_builtin": payload.use_builtin,
            "riddle_custom": payload.custom.strip(),
            "riddle_disabled": "\n".join(q for q in payload.disabled if q in builtin),
        }
        try:
            count = len(list_riddles(config))
        except ValueError as exc:
            return Result(success=False, message=str(exc))
        await self.config_repo.save_group(schema.RIDDLES, config)
        if not count:
            return Result(
                success=True,
                message="题库已保存；现在没有可以出的题，不会出现脑筋急转弯",
            )
        return Result(success=True, message=f"题库已保存，共有 {count} 题可以出")

    async def update_subtitle_config(self, payload: SubtitleConfigUpdateDto) -> Result:
        """保存允许的字幕格式与每人每天的上限，对之后的上传生效。"""
        await self.config_repo.save_group(schema.SUBTITLES, payload.model_dump())
        return Result(success=True, message="上传字幕的设置已保存并生效")

    async def update_giveaway_config(self, payload: GiveawayConfigDto) -> Result:
        """保存红包与抽奖的设置，对之后发出的红包和抽奖生效。"""
        await self.config_repo.save_group(schema.GIVEAWAYS, payload.model_dump())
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
            and not self.config_repo.is_traffic_enabled()
        ):
            return Result(False, "流量统计已关闭，盲盒里不能放流量包。")
        if (
            payload.enabled
            and payload.points_mode == "ratio"
            and await self.telegram_repo.get_renew_score() <= 0
        ):
            return Result(False, "续期现在不需要积分，不能按比例计算，请改用固定积分。")
        await self.config_repo.set_settings(
            self.config_repo.KEY_BLIND_BOX, payload.model_dump_json()
        )
        return Result(success=True, message="盲盒的设置已保存并生效")

    async def update_leaderboard_config(
        self, payload: LeaderboardConfigUpdateDto
    ) -> Result:
        """保存观看时长榜的发布时间，并立即调整定时任务。"""
        try:
            hhmm = schema.parse_hhmm(payload.schedule_watch_time_leaderboard_time)
        except ValueError:
            return Result(
                success=False, message="发布时间格式无效，请使用 HH:MM（如 10:00）"
            )
        await self.config_repo.save_group(
            schema.OPS,
            payload.model_dump() | {"schedule_watch_time_leaderboard_time": hhmm},
        )
        apply_ops_schedules(
            getattr(self.app.state, "scheduler", None),
            self.config_repo.get_ops_config(),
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

        prev_cfg = self.config_repo.get_traffic_config()
        await self.config_repo.save_group(
            schema.TRAFFIC,
            {
                "traffic_udp_host": udp_host,
                "traffic_udp_port": payload.udp_port,
                "traffic_flush_interval_seconds": payload.flush_interval_seconds,
            },
        )

        try:
            await sync_traffic_listener(self.app)
        except (OSError, ValueError) as exc:
            # 监听重载失败时自动回滚到上一组可用 UDP 参数，防止配置与运行态撕裂
            await self.config_repo.save_group(schema.TRAFFIC, prev_cfg)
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
        if payload.schedule_request_expire_hours > schema.MAX_INTERVAL_HOURS:
            return Result(success=False, message="超时求片检查间隔不能超过 30 天")
        if payload.schedule_nsfw_retry_minutes > schema.MAX_INTERVAL_MINUTES:
            return Result(success=False, message="NSFW 撤权重试间隔不能超过 7 天")
        if not 0 <= payload.db_backup_retention_days <= schema.MAX_DAYS:
            return Result(
                success=False,
                message=f"数据库备份保留天数应在 0 到 {schema.MAX_DAYS} 之间",
            )

        intervals = payload.model_dump(exclude=set(schedules))
        await self.config_repo.save_settings(
            {schema.schedule_key(name): value for name, value in schedules.items()}
            | {schema.OPS[name].key: str(value) for name, value in intervals.items()}
        )

        ops_cfg = self.config_repo.get_ops_config()
        apply_ops_schedules(getattr(self.app.state, "scheduler", None), ops_cfg)

        return Result(success=True, message="定时任务与运维策略已保存并生效")
