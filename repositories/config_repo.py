from typing import Any, ClassVar, TypedDict

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.crontab import CrontabError, normalize_crontab
from core.crypto import decrypt_secret, encrypt_secret
from core.economy_policy import evaluate_points_discount
from models.blind_boxes import DEFAULT_BLIND_BOX_CONFIG, BlindBoxConfigDto
from models.giveaways import GiveawayConfigDto
from models.orm import BotConfiguration


class TrafficConfigDict(TypedDict):
    """流量 UDP 监听与内存聚合刷盘参数配置类型字典"""

    traffic_udp_host: str
    traffic_udp_port: int
    traffic_flush_interval_seconds: int


class ConfigRepository:
    cache: ClassVar[dict[str, str]] = {}

    # 积分细粒度子开关映射：字段名 -> (数据库配置键, 中文能力名称)
    POINTS_SUB_SWITCHES: ClassVar[dict[str, tuple[str, str]]] = {
        "enable_points_checkin": ("points:enable_checkin", "签到积分"),
        "enable_points_chat": ("points:enable_chat", "群聊发言积分"),
        "enable_points_register": ("points:enable_register", "积分自注册"),
        "enable_points_renew": ("points:enable_renew", "积分续期"),
        "enable_points_request": ("points:enable_request", "积分求片"),
        "enable_points_rename": ("points:enable_rename", "积分改名"),
        "enable_points_generate_code": (
            "points:enable_generate_code",
            "积分生成激活码",
        ),
        "enable_points_traffic_pack": (
            "points:enable_traffic_pack",
            "积分兑换流量包",
        ),
        "enable_points_spam": ("points:enable_spam", "刷屏扣分"),
        "enable_points_warn": ("points:enable_warn", "警告扣分"),
    }
    _POINTS_SUB_SWITCH_LABELS: ClassVar[dict[str, str]] = dict(
        POINTS_SUB_SWITCHES.values()
    )

    # System Feature Keys
    KEY_ENABLE_POINTS = "system:enable_points"
    KEY_ENABLE_VERIFICATION = "system:enable_verification"
    KEY_ENABLE_CLEANUP_INACTIVE_USERS = "system:enable_cleanup_inactive_users"
    KEY_SECRET_PURGE_PENDING = "system:secret_purge_pending"
    KEY_PENDING_NSFW_REVOKES = "system:pending_nsfw_revokes"
    # 已通知管理员无法识别的 TRaSH Guides 版本，恢复后清空
    KEY_TRASH_GUIDES_UNSUPPORTED = "system:trash_guides_unsupported"
    KEY_ENABLE_MKV_PROCESS = "system:enable_mkv_process"
    KEY_MKV_EXCLUDE_KEYWORDS = "system:mkv_exclude_keywords"
    KEY_ENABLE_LLM_TRANSLATE = "system:enable_llm_translate"
    KEY_AI_API_KEY = "system:ai_api_key"
    KEY_AI_BASE_URL = "system:ai_base_url"
    KEY_AI_MODEL = "system:ai_model"
    KEY_AI_TEMPERATURE = "system:ai_temperature"
    KEY_AI_RPM = "system:ai_rpm"
    KEY_AI_RPD = "system:ai_rpd"
    KEY_AI_TPM = "system:ai_tpm"
    KEY_AI_CONCURRENCY = "system:ai_concurrency"
    KEY_TMDB_API_KEY = "system:tmdb_api_key"
    KEY_TVDB_API_KEY = "system:tvdb_api_key"

    # 加密保存的配置键及其在日志中的名称；缓存中始终为明文
    SECRET_KEYS: ClassVar[dict[str, str]] = {
        KEY_AI_API_KEY: "AI API Key",
        KEY_TMDB_API_KEY: "TMDB API Key",
        KEY_TVDB_API_KEY: "TVDB API Key",
    }

    # Points / Check-in / Pricing Keys
    KEY_ENABLE_POINTS_CHECKIN = "points:enable_checkin"
    KEY_ENABLE_POINTS_CHAT = "points:enable_chat"
    KEY_ENABLE_POINTS_REGISTER = "points:enable_register"
    KEY_ENABLE_POINTS_RENEW = "points:enable_renew"
    KEY_ENABLE_POINTS_REQUEST = "points:enable_request"
    KEY_ENABLE_POINTS_RENAME = "points:enable_rename"
    KEY_ENABLE_POINTS_GENERATE_CODE = "points:enable_generate_code"
    KEY_ENABLE_POINTS_TRAFFIC_PACK = "points:enable_traffic_pack"
    KEY_ENABLE_POINTS_SPAM = "points:enable_spam"
    KEY_ENABLE_POINTS_WARN = "points:enable_warn"
    KEY_POINTS_RENEW_MODE = "points:renew_mode"
    KEY_POINTS_RENEW_FIXED = "points:renew_fixed"
    KEY_POINTS_RENEW_MIN = "points:renew_min"
    KEY_POINTS_RENEW_MAX = "points:renew_max"
    KEY_POINTS_CHECKIN_MIN = "points:checkin_min"
    KEY_POINTS_CHECKIN_MAX = "points:checkin_max"
    KEY_POINTS_CHECKIN_CONSECUTIVE_BONUS = "points:checkin_consecutive_bonus"
    KEY_POINTS_CHECKIN_LUCKY_INTERVAL = "points:checkin_lucky_interval"
    KEY_POINTS_MESSAGE_DAILY_CAP = "points:message_daily_cap"
    KEY_POINTS_SPAM_THRESHOLD = "points:spam_threshold"
    # 积分限时折扣配置键与主群置顶公告追踪键
    KEY_POINTS_DISCOUNT_ENABLED = "points:discount_enabled"
    KEY_POINTS_DISCOUNT_RATE = "points:discount_rate"
    KEY_POINTS_DISCOUNT_START_AT = "points:discount_start_at"
    KEY_POINTS_DISCOUNT_END_AT = "points:discount_end_at"
    KEY_POINTS_DISCOUNT_APPLY_REGISTER = "points:discount_apply_register"
    KEY_POINTS_DISCOUNT_APPLY_RENEW = "points:discount_apply_renew"
    KEY_POINTS_DISCOUNT_APPLY_GENERATE_CODE = "points:discount_apply_generate_code"
    KEY_POINTS_DISCOUNT_APPLY_REQUEST = "points:discount_apply_request"
    KEY_POINTS_DISCOUNT_APPLY_RENAME = "points:discount_apply_rename"
    KEY_POINTS_DISCOUNT_APPLY_TRAFFIC_PACK = "points:discount_apply_traffic_pack"
    KEY_POINTS_DISCOUNT_PIN_ANNOUNCEMENT = "points:discount_pin_announcement"
    KEY_POINTS_DISCOUNT_PIN_NOTIFY = "points:discount_pin_notify"
    KEY_POINTS_DISCOUNT_PIN_CHAT_ID = "points:discount_pin_chat_id"
    KEY_POINTS_DISCOUNT_PIN_MESSAGE_ID = "points:discount_pin_message_id"

    # 主群消息过滤：指令限制方式（off / blacklist / whitelist）与每行一条的名单
    KEY_COMMAND_FILTER_MODE = "moderation:command_filter_mode"
    KEY_COMMAND_BLACKLIST = "moderation:command_blacklist"
    KEY_COMMAND_WHITELIST = "moderation:command_whitelist"
    # 整条消息只有这些字时不计发言积分 / 算违规；出现在消息中就算违规
    KEY_UNSCORED_MESSAGES = "moderation:unscored_messages"
    DEFAULT_UNSCORED_MESSAGES = "冒泡\n冒个泡\n好\n签到\n观看度"
    KEY_BLOCKED_MESSAGES = "moderation:blocked_messages"
    KEY_BLOCKED_KEYWORDS = "moderation:blocked_keywords"

    # Policy / Grace Period Keys
    # 时间类配置的上限；过大的值会使日期运算溢出，导致任务失败甚至程序无法启动
    MAX_DAYS = 36500
    MAX_INTERVAL_HOURS = 720
    MAX_INTERVAL_MINUTES = 10080
    KEY_VERIFICATION_TIMEOUT_MINUTES = "policy:verification_timeout_minutes"
    KEY_VERIFICATION_MAX_FAILURES = "policy:verification_max_failures"
    MAX_VERIFICATION_FAILURES = 100
    KEY_WELCOME_KEEP_MINUTES = "policy:welcome_message_keep_minutes"
    # 新成员通过入群验证前必须阅读的须知；错误答案每行一条
    KEY_JOIN_NOTICE_ENABLED = "join_notice:enabled"
    KEY_JOIN_NOTICE_TEXT = "join_notice:text"
    KEY_JOIN_NOTICE_URL = "join_notice:url"
    KEY_JOIN_NOTICE_SECONDS = "join_notice:min_seconds"
    KEY_JOIN_NOTICE_QUESTION = "join_notice:question"
    KEY_JOIN_NOTICE_ANSWER = "join_notice:answer"
    KEY_JOIN_NOTICE_WRONG_ANSWERS = "join_notice:wrong_answers"
    MAX_JOIN_NOTICE_SECONDS = 300

    # 允许上传的字幕格式，以逗号分隔
    KEY_SUBTITLE_FORMATS = "subtitle:formats"
    SUBTITLE_FORMATS = ("ass", "srt", "vtt", "sub", "sup")
    # 每人每天上传字幕的上限，0 表示不限
    KEY_SUBTITLE_DAILY_UPLOADS = "subtitle:daily_uploads"
    KEY_SUBTITLE_DAILY_MB = "subtitle:daily_mb"
    # 红包与抽奖；成员发红包等于开放积分转让，因此默认关闭
    KEY_RED_PACKET_MEMBERS_CAN_SEND = "giveaway:members_can_send_red_packets"
    KEY_RED_PACKET_DAILY_POINTS = "giveaway:red_packet_daily_points"
    KEY_RED_PACKET_MIN_SHARES = "giveaway:red_packet_min_shares"
    KEY_RED_PACKET_EXPIRE_HOURS = "giveaway:red_packet_expire_hours"
    KEY_GIVEAWAY_TOPIC_ID = "giveaway:topic_id"
    # 盲盒的全部设置，JSON 格式
    KEY_BLIND_BOX = "blind_box:config"
    MAX_WELCOME_KEEP_MINUTES = 1440
    KEY_ACCOUNT_DELETE_GRACE_DAYS = "policy:account_delete_grace_days"
    KEY_ACCOUNT_RENEW_ADVANCE_DAYS = "policy:account_renew_advance_days"
    KEY_REQUEST_EXPIRE_DAYS = "policy:request_expire_days"

    # Ops / Scheduler Keys
    # 每个任务一条 crontab 表达式；默认值不写入数据库，以便沿用旧版本的设置
    SCHEDULE_DEFAULTS: ClassVar[dict[str, str]] = {
        "schedule_ban_expired": "15 0 * * *",
        "schedule_delete_banned": "30 0 * * *",
        "schedule_cleanup_inactive": "0 1 * * *",
        "schedule_settle_scores": "0 23 * * *",
        "schedule_cleanup_cache": "0 3 * * *",
        "schedule_backup_db": "0 4 * * *",
    }
    KEY_SCHEDULE_REQUEST_EXPIRE_HOURS = "ops:schedule_request_expire_hours"
    KEY_SCHEDULE_NSFW_RETRY_MINUTES = "ops:schedule_nsfw_retry_minutes"
    KEY_DB_BACKUP_RETENTION_DAYS = "ops:db_backup_retention_days"

    # 榜单配置键
    # 当前公告（JSON），空字符串表示没有公告
    KEY_ANNOUNCEMENT = "community:announcement"
    KEY_ENABLE_LEADERBOARDS = "leaderboard:enable"
    KEY_ENABLE_WATCH_TIME_LEADERBOARD = "leaderboard:enable_watch_time"
    KEY_SCHEDULE_WATCH_TIME_LEADERBOARD_WEEKDAY = (
        "ops:schedule_watch_time_leaderboard_weekday"
    )
    KEY_SCHEDULE_WATCH_TIME_LEADERBOARD_TIME = (
        "ops:schedule_watch_time_leaderboard_time"
    )

    # 播放时长统计与 Emby 心跳配置键
    KEY_ENABLE_WATCH_TIME = "watch_time:enable"
    KEY_WATCH_TIME_DAILY_CAP_SECONDS = "watch_time:daily_cap_seconds"
    KEY_WATCH_TIME_HEARTBEAT_INTERVAL_SECONDS = "watch_time:heartbeat_interval_seconds"
    KEY_WATCH_TIME_DISCONNECT_GRACE_SECONDS = "watch_time:disconnect_grace_seconds"

    # 流量统计、UDP 接收与刷盘周期配置键（单服流量包单价已下沉至 ServerInstance）
    KEY_ENABLE_TRAFFIC = "traffic:enable"
    KEY_TRAFFIC_UDP_HOST = "traffic:udp_host"
    KEY_TRAFFIC_UDP_PORT = "traffic:udp_port"
    KEY_TRAFFIC_FLUSH_INTERVAL_SECONDS = "traffic:flush_interval_seconds"

    # 聊天掉落与限时小游戏配置键（独立于全局积分总开关，遵循 ADR-0006）
    KEY_ENABLE_CHAT_DROP_GAMES = "system:enable_chat_drop_games"
    KEY_GAME_COOLDOWN_MINUTES = "game:cooldown_minutes"
    KEY_GAME_MIN_ACTIVE_USERS = "game:min_active_users"
    KEY_GAME_MIN_MESSAGES = "game:min_messages"
    KEY_GAME_MAX_MESSAGES = "game:max_messages"
    KEY_GAME_TRIGGER_PROBABILITY = "game:trigger_probability"
    KEY_GAME_DAILY_AWARD_LIMIT = "game:daily_award_limit"
    KEY_GAME_ALLOW_ADMIN_PARTICIPATE = "game:allow_admin_participate"
    KEY_GAME_ALLOWED_TOPIC_IDS = "game:allowed_topic_ids"
    KEY_GAME_CHEST_ENABLED = "game:chest_enabled"
    KEY_GAME_CHEST_WEIGHT = "game:chest_weight"
    KEY_GAME_CHEST_DURATION_SECONDS = "game:chest_duration_seconds"
    KEY_GAME_CHEST_SLOTS = "game:chest_slots"
    KEY_GAME_QUIZ_ENABLED = "game:quiz_enabled"
    KEY_GAME_QUIZ_WEIGHT = "game:quiz_weight"
    KEY_GAME_QUIZ_DURATION_SECONDS = "game:quiz_duration_seconds"
    KEY_GAME_QUIZ_SERVER_IDS = "game:quiz_server_ids"
    KEY_GAME_QUIZ_MAX_ATTEMPTS = "game:quiz_max_attempts"
    KEY_GAME_BOMB_ENABLED = "game:bomb_enabled"
    KEY_GAME_BOMB_WEIGHT = "game:bomb_weight"
    KEY_GAME_BOMB_DURATION_SECONDS = "game:bomb_duration_seconds"
    KEY_GAME_BOMB_MAX_NUMBER = "game:bomb_max_number"
    KEY_GAME_BOMB_PARTICIPATION_REWARD = "game:bomb_participation_reward"
    KEY_GAME_SUDOKU_ENABLED = "game:sudoku_enabled"
    KEY_GAME_SUDOKU_WEIGHT = "game:sudoku_weight"
    KEY_GAME_SUDOKU_DURATION_SECONDS = "game:sudoku_duration_seconds"
    KEY_GAME_SUDOKU_DIFFICULTY = "game:sudoku_difficulty"
    KEY_GAME_SUDOKU_MAX_WINNERS = "game:sudoku_max_winners"
    KEY_GAME_SUDOKU_MIN_SOLVE_SECONDS = "game:sudoku_min_solve_seconds"
    KEY_GAME_REWARD_POINTS_ENABLED = "game:reward_points_enabled"
    KEY_GAME_REWARD_POINTS_WEIGHT = "game:reward_points_weight"
    KEY_GAME_REWARD_POINTS_MIN = "game:reward_points_min"
    KEY_GAME_REWARD_POINTS_MAX = "game:reward_points_max"
    KEY_GAME_REWARD_TRAFFIC_ENABLED = "game:reward_traffic_enabled"
    KEY_GAME_REWARD_TRAFFIC_WEIGHT = "game:reward_traffic_weight"
    KEY_GAME_REWARD_TRAFFIC_RATIO = "game:reward_traffic_ratio"
    KEY_GAME_REWARD_CODE_SIGNUP_ENABLED = "game:reward_code_signup_enabled"
    KEY_GAME_REWARD_CODE_SIGNUP_WEIGHT = "game:reward_code_signup_weight"
    KEY_GAME_REWARD_CODE_RENEW_ENABLED = "game:reward_code_renew_enabled"
    KEY_GAME_REWARD_CODE_RENEW_WEIGHT = "game:reward_code_renew_weight"
    KEY_GAME_REWARD_EXTEND_ENABLED = "game:reward_extend_enabled"
    KEY_GAME_REWARD_EXTEND_WEIGHT = "game:reward_extend_weight"
    KEY_GAME_REWARD_EXTEND_DAYS = "game:reward_extend_days"

    @staticmethod
    def parse_exclude_keywords(raw: str | None) -> list[str]:
        """解析 MKV 排除关键词列表（支持逗号或换行分隔）"""
        if not raw:
            return []
        normalized = raw.replace("\r\n", "\n").replace(",", "\n")
        return [item.strip() for item in normalized.split("\n") if item.strip()]

    @classmethod
    def _decode(cls, key: str, stored: str) -> str:
        """还原数据库中保存的配置值，密钥类配置需要解密。"""
        return decrypt_secret(stored) if key in cls.SECRET_KEYS else stored

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @classmethod
    async def load_all_to_cache(cls, session: AsyncSession):
        """加载所有配置到缓存，并初始化默认配置"""

        # Load all existing configs
        stmt = select(BotConfiguration)
        result = await session.execute(stmt)
        configs = result.scalars().all()

        cls.cache.clear()
        for config in configs:
            cls.cache[config.key] = cls._decode(config.key, config.value)

        # 定义默认值以确保它们存在于数据库（持久性）和缓存中
        # 字典格式：{key:value}
        persistent_defaults = {
            cls.KEY_ENABLE_POINTS: "true",
            cls.KEY_ENABLE_VERIFICATION: "true",
            cls.KEY_ENABLE_CLEANUP_INACTIVE_USERS: "false",
            cls.KEY_ENABLE_MKV_PROCESS: "true",
            cls.KEY_MKV_EXCLUDE_KEYWORDS: "",
            cls.KEY_ENABLE_LLM_TRANSLATE: "false",
            cls.KEY_AI_API_KEY: "",
            cls.KEY_AI_BASE_URL: "https://api.openai.com/v1",
            cls.KEY_AI_MODEL: "gpt-4o-mini",
            cls.KEY_AI_TEMPERATURE: "1.3",
            cls.KEY_AI_RPM: "60",
            cls.KEY_AI_RPD: "",
            cls.KEY_AI_TPM: "",
            cls.KEY_AI_CONCURRENCY: "1",
            cls.KEY_TMDB_API_KEY: "",
            cls.KEY_TVDB_API_KEY: "",
            cls.KEY_ENABLE_POINTS_CHECKIN: "true",
            cls.KEY_ENABLE_POINTS_CHAT: "true",
            cls.KEY_ENABLE_POINTS_REGISTER: "true",
            cls.KEY_ENABLE_POINTS_RENEW: "true",
            cls.KEY_ENABLE_POINTS_REQUEST: "true",
            cls.KEY_ENABLE_POINTS_RENAME: "true",
            cls.KEY_ENABLE_POINTS_GENERATE_CODE: "true",
            cls.KEY_ENABLE_POINTS_TRAFFIC_PACK: "true",
            cls.KEY_ENABLE_POINTS_SPAM: "true",
            cls.KEY_ENABLE_POINTS_WARN: "true",
            cls.KEY_POINTS_RENEW_MODE: "median",
            cls.KEY_POINTS_RENEW_FIXED: "100",
            cls.KEY_POINTS_RENEW_MIN: "100",
            cls.KEY_POINTS_RENEW_MAX: "1000",
            cls.KEY_POINTS_CHECKIN_MIN: "1",
            cls.KEY_POINTS_CHECKIN_MAX: "3",
            cls.KEY_POINTS_CHECKIN_CONSECUTIVE_BONUS: "2",
            cls.KEY_POINTS_CHECKIN_LUCKY_INTERVAL: "7",
            cls.KEY_POINTS_MESSAGE_DAILY_CAP: "20",
            cls.KEY_POINTS_SPAM_THRESHOLD: "5",
            cls.KEY_POINTS_DISCOUNT_ENABLED: "false",
            cls.KEY_POINTS_DISCOUNT_RATE: "0.8",
            cls.KEY_POINTS_DISCOUNT_START_AT: "0",
            cls.KEY_POINTS_DISCOUNT_END_AT: "0",
            cls.KEY_POINTS_DISCOUNT_APPLY_REGISTER: "true",
            cls.KEY_POINTS_DISCOUNT_APPLY_RENEW: "true",
            cls.KEY_POINTS_DISCOUNT_APPLY_GENERATE_CODE: "false",
            cls.KEY_POINTS_DISCOUNT_APPLY_REQUEST: "false",
            cls.KEY_POINTS_DISCOUNT_APPLY_RENAME: "false",
            cls.KEY_POINTS_DISCOUNT_APPLY_TRAFFIC_PACK: "false",
            cls.KEY_POINTS_DISCOUNT_PIN_ANNOUNCEMENT: "false",
            cls.KEY_POINTS_DISCOUNT_PIN_NOTIFY: "true",
            cls.KEY_POINTS_DISCOUNT_PIN_CHAT_ID: "",
            cls.KEY_POINTS_DISCOUNT_PIN_MESSAGE_ID: "",
            cls.KEY_COMMAND_FILTER_MODE: "off",
            cls.KEY_COMMAND_BLACKLIST: "",
            cls.KEY_COMMAND_WHITELIST: "",
            cls.KEY_UNSCORED_MESSAGES: cls.DEFAULT_UNSCORED_MESSAGES,
            cls.KEY_BLOCKED_MESSAGES: "",
            cls.KEY_BLOCKED_KEYWORDS: "",
            cls.KEY_VERIFICATION_TIMEOUT_MINUTES: "5",
            cls.KEY_WELCOME_KEEP_MINUTES: "5",
            cls.KEY_JOIN_NOTICE_ENABLED: "false",
            cls.KEY_JOIN_NOTICE_TEXT: "",
            cls.KEY_JOIN_NOTICE_URL: "",
            cls.KEY_JOIN_NOTICE_SECONDS: "15",
            cls.KEY_JOIN_NOTICE_QUESTION: "",
            cls.KEY_JOIN_NOTICE_ANSWER: "",
            cls.KEY_JOIN_NOTICE_WRONG_ANSWERS: "",
            cls.KEY_SUBTITLE_FORMATS: ",".join(cls.SUBTITLE_FORMATS),
            cls.KEY_SUBTITLE_DAILY_UPLOADS: "20",
            cls.KEY_SUBTITLE_DAILY_MB: "200",
            cls.KEY_RED_PACKET_MEMBERS_CAN_SEND: "false",
            cls.KEY_RED_PACKET_DAILY_POINTS: "100",
            cls.KEY_RED_PACKET_MIN_SHARES: "3",
            cls.KEY_RED_PACKET_EXPIRE_HOURS: "24",
            cls.KEY_GIVEAWAY_TOPIC_ID: "0",
            cls.KEY_ACCOUNT_DELETE_GRACE_DAYS: "7",
            cls.KEY_ACCOUNT_RENEW_ADVANCE_DAYS: "7",
            cls.KEY_REQUEST_EXPIRE_DAYS: "7",
            cls.KEY_SCHEDULE_REQUEST_EXPIRE_HOURS: "1",
            cls.KEY_SCHEDULE_NSFW_RETRY_MINUTES: "10",
            cls.KEY_DB_BACKUP_RETENTION_DAYS: "7",
            cls.KEY_ENABLE_WATCH_TIME: "true",
            cls.KEY_WATCH_TIME_DAILY_CAP_SECONDS: "43200",
            cls.KEY_WATCH_TIME_HEARTBEAT_INTERVAL_SECONDS: "30",
            cls.KEY_WATCH_TIME_DISCONNECT_GRACE_SECONDS: "45",
            cls.KEY_ENABLE_TRAFFIC: "false",
            cls.KEY_TRAFFIC_UDP_HOST: "0.0.0.0",
            cls.KEY_TRAFFIC_UDP_PORT: "5140",
            cls.KEY_TRAFFIC_FLUSH_INTERVAL_SECONDS: "10",
            cls.KEY_ENABLE_CHAT_DROP_GAMES: "false",
            cls.KEY_GAME_COOLDOWN_MINUTES: "30",
            cls.KEY_GAME_MIN_ACTIVE_USERS: "2",
            cls.KEY_GAME_MIN_MESSAGES: "15",
            cls.KEY_GAME_MAX_MESSAGES: "50",
            cls.KEY_GAME_TRIGGER_PROBABILITY: "0.15",
            cls.KEY_GAME_DAILY_AWARD_LIMIT: "5",
            cls.KEY_GAME_ALLOW_ADMIN_PARTICIPATE: "true",
            cls.KEY_GAME_ALLOWED_TOPIC_IDS: "",
            cls.KEY_GAME_CHEST_ENABLED: "true",
            cls.KEY_GAME_CHEST_WEIGHT: "30",
            cls.KEY_GAME_CHEST_DURATION_SECONDS: "60",
            cls.KEY_GAME_CHEST_SLOTS: "5",
            cls.KEY_GAME_QUIZ_ENABLED: "true",
            cls.KEY_GAME_QUIZ_WEIGHT: "30",
            cls.KEY_GAME_QUIZ_DURATION_SECONDS: "120",
            cls.KEY_GAME_QUIZ_SERVER_IDS: "",
            cls.KEY_GAME_QUIZ_MAX_ATTEMPTS: "5",
            cls.KEY_GAME_BOMB_ENABLED: "true",
            cls.KEY_GAME_BOMB_WEIGHT: "25",
            cls.KEY_GAME_BOMB_DURATION_SECONDS: "120",
            cls.KEY_GAME_BOMB_MAX_NUMBER: "100",
            cls.KEY_GAME_BOMB_PARTICIPATION_REWARD: "true",
            cls.KEY_GAME_SUDOKU_ENABLED: "true",
            cls.KEY_GAME_SUDOKU_WEIGHT: "15",
            cls.KEY_GAME_SUDOKU_DURATION_SECONDS: "300",
            cls.KEY_GAME_SUDOKU_DIFFICULTY: "easy",
            cls.KEY_GAME_SUDOKU_MAX_WINNERS: "3",
            cls.KEY_GAME_SUDOKU_MIN_SOLVE_SECONDS: "8",
            cls.KEY_GAME_REWARD_POINTS_ENABLED: "true",
            cls.KEY_GAME_REWARD_POINTS_WEIGHT: "60",
            cls.KEY_GAME_REWARD_POINTS_MIN: "5",
            cls.KEY_GAME_REWARD_POINTS_MAX: "15",
            cls.KEY_GAME_REWARD_TRAFFIC_ENABLED: "true",
            cls.KEY_GAME_REWARD_TRAFFIC_WEIGHT: "20",
            cls.KEY_GAME_REWARD_TRAFFIC_RATIO: "0.2",
            cls.KEY_GAME_REWARD_CODE_SIGNUP_ENABLED: "false",
            cls.KEY_GAME_REWARD_CODE_SIGNUP_WEIGHT: "5",
            cls.KEY_GAME_REWARD_CODE_RENEW_ENABLED: "false",
            cls.KEY_GAME_REWARD_CODE_RENEW_WEIGHT: "5",
            cls.KEY_GAME_REWARD_EXTEND_ENABLED: "true",
            cls.KEY_GAME_REWARD_EXTEND_WEIGHT: "10",
            cls.KEY_GAME_REWARD_EXTEND_DAYS: "1",
        }

        new_items = []
        for key, value in persistent_defaults.items():
            if key not in cls.cache:
                cls.cache[key] = value
                new_items.append(BotConfiguration(key=key, value=value))

        if new_items:
            session.add_all(new_items)
            await session.commit()

    async def get_settings(self, key: str, default: str | None = None) -> str | None:
        """通过键获取配置值，优先读取缓存
        Args:
            key (str): 配置键
            default (str | None): 默认值，可选
        Returns:
            str | None: 如果找到配置则返回配置值，否则返回默认值
        """
        if key in self.cache:
            return self.cache[key]

        value = await self.session.get(BotConfiguration, key)
        if value:
            self.cache[key] = self._decode(key, value.value)
            return self.cache[key]

        return default

    async def set_settings(self, key: str, value: str) -> BotConfiguration:
        """设置配置值，同时更新缓存
        Args:
            key (str): 配置键
            value (str): 配置值
        """
        setting = await self.session.get(BotConfiguration, key)
        stored = encrypt_secret(value) if key in self.SECRET_KEYS else value

        if setting:
            setting.value = stored
        else:
            setting = BotConfiguration(key=key, value=stored)
            self.session.add(setting)

        await self.session.commit()
        # 落库成功后再更新缓存，避免提交失败时进程内配置与数据库不一致
        self.cache[key] = value
        return setting

    @staticmethod
    def _parse_optional_int(raw: str | None) -> int | None:
        """将配置字符串解析为可选正整数，空字符串或无效值返回 None。"""
        if not raw or not raw.strip():
            return None
        try:
            val = int(raw.strip())
            return val if val > 0 else None
        except ValueError:
            return None

    async def get_llm_config(self) -> dict[str, Any]:
        """读取并解析数据库中的 LLM 翻译开关及全部 AI 参数。

        Returns:
            包含 ``enable_llm_translate`` 及 ``ai_*`` 类型化字段的字典。
        """
        enable_raw = await self.get_settings(self.KEY_ENABLE_LLM_TRANSLATE, "false")
        api_key = (await self.get_settings(self.KEY_AI_API_KEY, "") or "").strip()
        base_url = (
            await self.get_settings(self.KEY_AI_BASE_URL, "https://api.openai.com/v1")
            or "https://api.openai.com/v1"
        ).strip()
        model = (
            await self.get_settings(self.KEY_AI_MODEL, "gpt-4o-mini") or "gpt-4o-mini"
        ).strip()

        temp_raw = await self.get_settings(self.KEY_AI_TEMPERATURE, "1.3")
        try:
            temperature = float(temp_raw) if temp_raw else 1.3
        except ValueError:
            temperature = 1.3

        rpm = self._parse_optional_int(await self.get_settings(self.KEY_AI_RPM, "60"))
        rpd = self._parse_optional_int(await self.get_settings(self.KEY_AI_RPD, ""))
        tpm = self._parse_optional_int(await self.get_settings(self.KEY_AI_TPM, ""))
        concurrency = (
            self._parse_optional_int(
                await self.get_settings(self.KEY_AI_CONCURRENCY, "1")
            )
            or 1
        )

        return {
            "enable_llm_translate": enable_raw == "true",
            "ai_api_key": api_key,
            "ai_base_url": base_url,
            "ai_model": model,
            "ai_temperature": temperature,
            "ai_rpm": rpm,
            "ai_rpd": rpd,
            "ai_tpm": tpm,
            "ai_concurrency": concurrency,
        }

    async def get_metadata_config(self) -> dict[str, str]:
        """读取数据库中的 TMDB 与 TVDB API Key 配置。

        Returns:
            包含 ``tmdb_api_key`` 与 ``tvdb_api_key`` 字符串的字典。
        """
        tmdb_key = (await self.get_settings(self.KEY_TMDB_API_KEY, "") or "").strip()
        tvdb_key = (await self.get_settings(self.KEY_TVDB_API_KEY, "") or "").strip()
        return {
            "tmdb_api_key": tmdb_key,
            "tvdb_api_key": tvdb_key,
        }

    @staticmethod
    def _parse_int(
        raw: str | None,
        default: int,
        minimum: int | None = 0,
        maximum: int | None = None,
    ) -> int:
        """将配置字符串解析为整数，无效或小于 ``minimum`` 时返回默认值，过大时取 ``maximum``。"""
        if not raw or not raw.strip():
            return default
        try:
            val = int(raw.strip())
        except ValueError:
            return default
        if minimum is not None and val < minimum:
            return default
        return val if maximum is None else min(val, maximum)

    @staticmethod
    def _parse_float(raw: str | None, default: float, minimum: float = 0.0) -> float:
        """将配置字符串解析为不小于 ``minimum`` 的浮点数，无效时返回默认值。"""
        if not raw or not raw.strip():
            return default
        try:
            val = float(raw.strip())
            return val if val >= minimum else default
        except ValueError:
            return default

    @classmethod
    def _build_points_config(cls, source: dict[str, str]) -> dict[str, Any]:
        """从配置键值字典解析积分、签到与定价规则配置。"""
        renew_mode = (source.get(cls.KEY_POINTS_RENEW_MODE) or "median").strip()
        if renew_mode not in ("median", "fixed"):
            renew_mode = "median"

        renew_fixed = cls._parse_int(source.get(cls.KEY_POINTS_RENEW_FIXED), 100, 0)
        renew_min = cls._parse_int(source.get(cls.KEY_POINTS_RENEW_MIN), 100, 0)
        renew_max = cls._parse_int(source.get(cls.KEY_POINTS_RENEW_MAX), 1000, 0)
        if renew_max < renew_min:
            renew_max = renew_min

        # 签到区间可以为负数，抽到时扣分
        checkin_min = cls._parse_int(source.get(cls.KEY_POINTS_CHECKIN_MIN), 1, None)
        checkin_max = cls._parse_int(source.get(cls.KEY_POINTS_CHECKIN_MAX), 3, None)
        if checkin_max < checkin_min:
            checkin_max = checkin_min

        checkin_bonus = cls._parse_int(
            source.get(cls.KEY_POINTS_CHECKIN_CONSECUTIVE_BONUS), 2, 0
        )
        checkin_lucky_interval = cls._parse_int(
            source.get(cls.KEY_POINTS_CHECKIN_LUCKY_INTERVAL), 7, 0
        )
        message_daily_cap = cls._parse_int(
            source.get(cls.KEY_POINTS_MESSAGE_DAILY_CAP), 20, 0
        )
        spam_threshold = cls._parse_int(source.get(cls.KEY_POINTS_SPAM_THRESHOLD), 5, 0)

        sub_switches = {
            field: (source.get(db_key, "true") == "true")
            for field, (db_key, _) in cls.POINTS_SUB_SWITCHES.items()
        }

        try:
            discount_rate = round(
                float(source.get(cls.KEY_POINTS_DISCOUNT_RATE) or "0.8"), 2
            )
        except TypeError, ValueError:
            discount_rate = 0.8
        if discount_rate < 0.01 or discount_rate > 0.99:
            discount_rate = 0.8

        return {
            **sub_switches,
            "points_renew_mode": renew_mode,
            "points_renew_fixed": renew_fixed,
            "points_renew_min": renew_min,
            "points_renew_max": renew_max,
            "points_checkin_min": checkin_min,
            "points_checkin_max": checkin_max,
            "points_checkin_consecutive_bonus": checkin_bonus,
            "points_checkin_lucky_interval": checkin_lucky_interval,
            "points_message_daily_cap": message_daily_cap,
            "points_spam_threshold": spam_threshold,
            "points_discount_enabled": (
                source.get(cls.KEY_POINTS_DISCOUNT_ENABLED, "false") == "true"
            ),
            "points_discount_rate": discount_rate,
            "points_discount_start_at": str(
                source.get(cls.KEY_POINTS_DISCOUNT_START_AT) or "0"
            ).strip()
            or "0",
            "points_discount_end_at": str(
                source.get(cls.KEY_POINTS_DISCOUNT_END_AT) or "0"
            ).strip()
            or "0",
            "points_discount_apply_register": (
                source.get(cls.KEY_POINTS_DISCOUNT_APPLY_REGISTER, "true") == "true"
            ),
            "points_discount_apply_renew": (
                source.get(cls.KEY_POINTS_DISCOUNT_APPLY_RENEW, "true") == "true"
            ),
            "points_discount_apply_generate_code": (
                source.get(cls.KEY_POINTS_DISCOUNT_APPLY_GENERATE_CODE, "false")
                == "true"
            ),
            "points_discount_apply_request": (
                source.get(cls.KEY_POINTS_DISCOUNT_APPLY_REQUEST, "false") == "true"
            ),
            "points_discount_apply_rename": (
                source.get(cls.KEY_POINTS_DISCOUNT_APPLY_RENAME, "false") == "true"
            ),
            "points_discount_apply_traffic_pack": (
                source.get(cls.KEY_POINTS_DISCOUNT_APPLY_TRAFFIC_PACK, "false")
                == "true"
            ),
            "points_discount_pin_announcement": (
                source.get(cls.KEY_POINTS_DISCOUNT_PIN_ANNOUNCEMENT, "false") == "true"
            ),
            "points_discount_pin_notify": (
                source.get(cls.KEY_POINTS_DISCOUNT_PIN_NOTIFY, "true") == "true"
            ),
        }

    @classmethod
    def _evaluate_points_feature(
        cls,
        master_raw: str | None,
        sub_raw: str | None,
        sub_key: str,
    ) -> tuple[bool, str]:
        """校验单项目积分能力是否生效（总开关具备一票否决权）。

        Args:
            master_raw: 全局积分总开关原始字符串值（缺省视为 ``"true"``）
            sub_raw: 目标子开关原始字符串值（缺省视为 ``"true"``）
            sub_key: 目标子开关对应的数据库配置键

        Returns:
            ``(是否生效, 禁用原因说明)``；生效时原因文本为空字符串
        """
        label = cls._POINTS_SUB_SWITCH_LABELS.get(sub_key, "该积分功能")
        # 全局积分总开关未开启时对全部子能力一票否决
        if (master_raw if master_raw is not None else "true") != "true":
            return False, f"全局积分总开关已关闭，{label}功能暂不可用。"
        if (sub_raw if sub_raw is not None else "true") != "true":
            return False, f"{label}功能已关闭。"
        return True, ""

    @classmethod
    def is_points_enabled_from_cache(cls) -> bool:
        """同步读取内存缓存，判断全局积分体系总开关是否开启。

        Returns:
            全局积分总开关开启返回 ``True``，否则返回 ``False``。
        """
        return cls.cache.get(cls.KEY_ENABLE_POINTS, "true") == "true"

    @classmethod
    def check_points_feature_from_cache(cls, sub_key: str) -> tuple[bool, str]:
        """同步读取内存缓存，校验指定积分子能力是否生效并返回原因。

        Args:
            sub_key: 目标子开关配置键（如 ``KEY_ENABLE_POINTS_CHECKIN``）

        Returns:
            ``(是否生效, 禁用原因说明)``
        """
        return cls._evaluate_points_feature(
            cls.cache.get(cls.KEY_ENABLE_POINTS, "true"),
            cls.cache.get(sub_key, "true"),
            sub_key,
        )

    @classmethod
    def is_points_feature_enabled_from_cache(cls, sub_key: str) -> bool:
        """同步读取内存缓存，判断指定积分子能力是否在总开关放行下处于开启状态。

        Args:
            sub_key: 目标子开关配置键

        Returns:
            总开关与目标子开关同时开启返回 ``True``，否则返回 ``False``
        """
        return cls.check_points_feature_from_cache(sub_key)[0]

    async def check_points_feature(self, sub_key: str) -> tuple[bool, str]:
        """读取缓存或数据库，校验指定积分子能力是否生效并返回原因。

        Args:
            sub_key: 目标子开关配置键

        Returns:
            ``(是否生效, 禁用原因说明)``
        """
        master_raw = await self.get_settings(self.KEY_ENABLE_POINTS, "true")
        sub_raw = await self.get_settings(sub_key, "true")
        return self._evaluate_points_feature(master_raw, sub_raw, sub_key)

    async def is_points_enabled(self) -> bool:
        """读取数据库或缓存，判断全局积分总开关当前是否处于开启状态。

        Returns:
            全局积分总开关开启返回 ``True``，否则返回 ``False``。
        """
        return await self.get_settings(self.KEY_ENABLE_POINTS, "true") == "true"

    async def is_points_feature_enabled(self, sub_key: str) -> bool:
        """读取缓存或数据库，判断指定积分子能力是否生效。

        Args:
            sub_key: 目标子开关配置键

        Returns:
            总开关与目标子开关同时开启返回 ``True``，否则返回 ``False``
        """
        return (await self.check_points_feature(sub_key))[0]

    @classmethod
    def get_points_sub_switch_label(cls, sub_key: str) -> str | None:
        """根据子开关配置键返回对应中文能力名称，非积分子开关时返回 None。

        Args:
            sub_key: 数据库配置键名。

        Returns:
            中文能力名称字符串或 None。
        """
        return cls._POINTS_SUB_SWITCH_LABELS.get(sub_key)

    async def get_effective_points_switches(self) -> dict[str, bool]:
        """获取各项积分细粒度子开关经过总开关一票否决后的实际生效状态字典。

        Returns:
            以字段名（如 ``enable_points_checkin``）为键、生效布尔值为值的字典
        """
        master_raw = await self.get_settings(self.KEY_ENABLE_POINTS, "true")
        effective: dict[str, bool] = {}
        for field, (db_key, _) in self.POINTS_SUB_SWITCHES.items():
            sub_raw = await self.get_settings(db_key, "true")
            effective[field] = self._evaluate_points_feature(
                master_raw, sub_raw, db_key
            )[0]
        return effective

    @classmethod
    def get_points_config_from_cache(cls) -> dict[str, Any]:
        """同步读取内存缓存中的积分、签到与定价规则配置。"""
        return cls._build_points_config(cls.cache)

    async def get_points_config(self) -> dict[str, Any]:
        """读取数据库/缓存中的积分、签到与定价规则配置。"""
        keys = (
            *(db_key for db_key, _ in self.POINTS_SUB_SWITCHES.values()),
            self.KEY_POINTS_RENEW_MODE,
            self.KEY_POINTS_RENEW_FIXED,
            self.KEY_POINTS_RENEW_MIN,
            self.KEY_POINTS_RENEW_MAX,
            self.KEY_POINTS_CHECKIN_MIN,
            self.KEY_POINTS_CHECKIN_MAX,
            self.KEY_POINTS_CHECKIN_CONSECUTIVE_BONUS,
            self.KEY_POINTS_CHECKIN_LUCKY_INTERVAL,
            self.KEY_POINTS_MESSAGE_DAILY_CAP,
            self.KEY_POINTS_SPAM_THRESHOLD,
            self.KEY_POINTS_DISCOUNT_ENABLED,
            self.KEY_POINTS_DISCOUNT_RATE,
            self.KEY_POINTS_DISCOUNT_START_AT,
            self.KEY_POINTS_DISCOUNT_END_AT,
            self.KEY_POINTS_DISCOUNT_APPLY_REGISTER,
            self.KEY_POINTS_DISCOUNT_APPLY_RENEW,
            self.KEY_POINTS_DISCOUNT_APPLY_GENERATE_CODE,
            self.KEY_POINTS_DISCOUNT_APPLY_REQUEST,
            self.KEY_POINTS_DISCOUNT_APPLY_RENAME,
            self.KEY_POINTS_DISCOUNT_APPLY_TRAFFIC_PACK,
            self.KEY_POINTS_DISCOUNT_PIN_ANNOUNCEMENT,
            self.KEY_POINTS_DISCOUNT_PIN_NOTIFY,
        )
        source: dict[str, str] = {}
        for key in keys:
            val = await self.get_settings(key)
            if val is not None:
                source[key] = val
        return self._build_points_config(source)

    async def get_points_discount_snapshot(self):
        """读取最新配置并计算当前积分限时折扣生效快照。"""

        points_enabled = await self.is_points_enabled()
        points_cfg = await self.get_points_config()
        return evaluate_points_discount(points_cfg, points_enabled=points_enabled)

    async def get_points_discount_pin_message(self) -> tuple[int | None, int | None]:
        """读取当前已置顶的积分限时折扣主群公告 ``(chat_id, message_id)``。"""
        raw_chat = await self.get_settings(self.KEY_POINTS_DISCOUNT_PIN_CHAT_ID, "")
        raw_msg = await self.get_settings(self.KEY_POINTS_DISCOUNT_PIN_MESSAGE_ID, "")
        chat_id = None
        msg_id = None
        try:
            if raw_chat and int(raw_chat) != 0:
                chat_id = int(raw_chat)
        except TypeError, ValueError:
            chat_id = None
        try:
            if raw_msg and int(raw_msg) > 0:
                msg_id = int(raw_msg)
        except TypeError, ValueError:
            msg_id = None
        return chat_id, msg_id

    async def update_points_discount_pin_message(
        self, *, chat_id: int | None, message_id: int | None
    ) -> None:
        """持久化或清空当前积分限时折扣主群置顶公告的群组与消息 ID。"""
        await self.set_settings(
            self.KEY_POINTS_DISCOUNT_PIN_CHAT_ID,
            str(chat_id) if chat_id else "",
        )
        await self.set_settings(
            self.KEY_POINTS_DISCOUNT_PIN_MESSAGE_ID,
            str(message_id) if message_id else "",
        )

    @classmethod
    def _build_policy_config(cls, source: dict[str, str]) -> dict[str, int]:
        """从配置键值字典解析验证超时与账号/求片宽限期配置。"""
        return {
            "verification_timeout_minutes": cls._parse_int(
                source.get(cls.KEY_VERIFICATION_TIMEOUT_MINUTES),
                5,
                1,
                cls.MAX_INTERVAL_MINUTES,
            ),
            "verification_max_failures": cls._parse_int(
                source.get(cls.KEY_VERIFICATION_MAX_FAILURES),
                3,
                0,
                cls.MAX_VERIFICATION_FAILURES,
            ),
            "welcome_message_keep_minutes": cls._parse_int(
                source.get(cls.KEY_WELCOME_KEEP_MINUTES),
                5,
                0,
                cls.MAX_WELCOME_KEEP_MINUTES,
            ),
            "account_delete_grace_days": cls._parse_int(
                source.get(cls.KEY_ACCOUNT_DELETE_GRACE_DAYS), 7, 0, cls.MAX_DAYS
            ),
            "account_renew_advance_days": cls._parse_int(
                source.get(cls.KEY_ACCOUNT_RENEW_ADVANCE_DAYS), 7, 0, cls.MAX_DAYS
            ),
            "request_expire_days": cls._parse_int(
                source.get(cls.KEY_REQUEST_EXPIRE_DAYS), 7, 1, cls.MAX_DAYS
            ),
        }

    async def get_policy_config(self) -> dict[str, int]:
        """读取数据库/缓存中的验证超时与账号/求片宽限期配置。"""
        keys = (
            self.KEY_VERIFICATION_TIMEOUT_MINUTES,
            self.KEY_VERIFICATION_MAX_FAILURES,
            self.KEY_WELCOME_KEEP_MINUTES,
            self.KEY_ACCOUNT_DELETE_GRACE_DAYS,
            self.KEY_ACCOUNT_RENEW_ADVANCE_DAYS,
            self.KEY_REQUEST_EXPIRE_DAYS,
        )
        source: dict[str, str] = {}
        for key in keys:
            val = await self.get_settings(key)
            if val is not None:
                source[key] = val
        return self._build_policy_config(source)

    @classmethod
    def get_group_filter_config(cls) -> dict[str, str]:
        """从缓存读取主群的指令与消息名单；每条群消息都会用到，因此不访问数据库。"""
        return {
            "command_filter_mode": cls.cache.get(cls.KEY_COMMAND_FILTER_MODE, "off"),
            "command_blacklist": cls.cache.get(cls.KEY_COMMAND_BLACKLIST, ""),
            "command_whitelist": cls.cache.get(cls.KEY_COMMAND_WHITELIST, ""),
            "unscored_messages": cls.cache.get(
                cls.KEY_UNSCORED_MESSAGES, cls.DEFAULT_UNSCORED_MESSAGES
            ),
            "blocked_messages": cls.cache.get(cls.KEY_BLOCKED_MESSAGES, ""),
            "blocked_keywords": cls.cache.get(cls.KEY_BLOCKED_KEYWORDS, ""),
        }

    @classmethod
    def get_join_notice_config(cls) -> dict[str, Any]:
        """从缓存读取入群须知。"""
        return {
            "join_notice_enabled": cls.cache.get(cls.KEY_JOIN_NOTICE_ENABLED) == "true",
            "join_notice_text": cls.cache.get(cls.KEY_JOIN_NOTICE_TEXT, ""),
            "join_notice_url": cls.cache.get(cls.KEY_JOIN_NOTICE_URL, ""),
            "join_notice_seconds": cls._parse_int(
                cls.cache.get(cls.KEY_JOIN_NOTICE_SECONDS),
                15,
                0,
                cls.MAX_JOIN_NOTICE_SECONDS,
            ),
            "join_notice_question": cls.cache.get(cls.KEY_JOIN_NOTICE_QUESTION, ""),
            "join_notice_answer": cls.cache.get(cls.KEY_JOIN_NOTICE_ANSWER, ""),
            "join_notice_wrong_answers": cls.cache.get(
                cls.KEY_JOIN_NOTICE_WRONG_ANSWERS, ""
            ),
        }

    @classmethod
    def get_subtitle_formats(cls) -> list[str]:
        """从缓存读取允许上传的字幕格式；没有设置时全部允许。"""
        saved = cls.cache.get(cls.KEY_SUBTITLE_FORMATS, "").split(",")
        allowed = [name for name in cls.SUBTITLE_FORMATS if name in saved]
        return allowed or list(cls.SUBTITLE_FORMATS)

    @classmethod
    def get_subtitle_limits(cls) -> dict[str, int]:
        """从缓存读取每人每天上传字幕的次数与总大小（MB）上限。"""
        return {
            "subtitle_daily_uploads": cls._parse_int(
                cls.cache.get(cls.KEY_SUBTITLE_DAILY_UPLOADS), 20
            ),
            "subtitle_daily_mb": cls._parse_int(
                cls.cache.get(cls.KEY_SUBTITLE_DAILY_MB), 200
            ),
        }

    @classmethod
    def get_giveaway_config(cls) -> GiveawayConfigDto:
        """从缓存读取红包与抽奖的设置。"""

        def number(key: str, default: int) -> int:
            return cls._parse_int(cls.cache.get(key), default)

        members_can_send = cls.cache.get(cls.KEY_RED_PACKET_MEMBERS_CAN_SEND, "false")
        return GiveawayConfigDto(
            red_packet_members_can_send=members_can_send == "true",
            red_packet_daily_points=number(cls.KEY_RED_PACKET_DAILY_POINTS, 100),
            red_packet_min_shares=number(cls.KEY_RED_PACKET_MIN_SHARES, 3),
            red_packet_expire_hours=number(cls.KEY_RED_PACKET_EXPIRE_HOURS, 24),
            giveaway_topic_id=number(cls.KEY_GIVEAWAY_TOPIC_ID, 0),
        )

    @classmethod
    def get_blind_box_config(cls) -> BlindBoxConfigDto:
        """从缓存读取盲盒的设置；没有设置过时返回默认值。"""
        try:
            return BlindBoxConfigDto.model_validate_json(
                cls.cache.get(cls.KEY_BLIND_BOX, "")
            )
        except ValidationError:
            return DEFAULT_BLIND_BOX_CONFIG

    @staticmethod
    def _parse_hhmm(raw: str | None, default: str) -> str:
        """校验并规范化 ``HH:MM`` 时间字符串，无效时返回默认值。"""
        text = (raw or "").strip()
        parts = text.split(":")
        if len(parts) != 2:
            return default
        try:
            hour = int(parts[0])
            minute = int(parts[1])
        except ValueError:
            return default
        if 0 <= hour <= 23 and 0 <= minute <= 59:
            return f"{hour:02d}:{minute:02d}"
        return default

    @staticmethod
    def schedule_key(name: str) -> str:
        """返回任务执行时间的配置键。"""
        return f"ops:{name}"

    @classmethod
    def _parse_schedule(cls, source: dict[str, str], name: str) -> str:
        """读取任务的 crontab 表达式；尚未保存时沿用旧版本分开保存的日期与时间。"""
        default = cls.SCHEDULE_DEFAULTS[name]
        key = cls.schedule_key(name)
        expression = source.get(key)
        if expression is None:
            hhmm = cls._parse_hhmm(source.get(f"{key}_time"), "")
            if not hhmm:
                return default
            hour, minute = map(int, hhmm.split(":"))
            day = "".join((source.get(f"{key}_day") or "*").split())
            day = day.lower().replace("last", "L")
            expression = f"{minute} {hour} {day} * *"
        try:
            return normalize_crontab(expression)
        except CrontabError:
            return default

    @classmethod
    def _build_ops_config(cls, source: dict[str, str]) -> dict[str, Any]:
        """从配置键值字典解析定时任务调度与运维保留策略配置。"""
        return {
            **{
                name: cls._parse_schedule(source, name)
                for name in cls.SCHEDULE_DEFAULTS
            },
            "schedule_watch_time_leaderboard_weekday": min(
                6,
                cls._parse_int(
                    source.get(cls.KEY_SCHEDULE_WATCH_TIME_LEADERBOARD_WEEKDAY), 0
                ),
            ),
            "schedule_watch_time_leaderboard_time": cls._parse_hhmm(
                source.get(cls.KEY_SCHEDULE_WATCH_TIME_LEADERBOARD_TIME), "10:00"
            ),
            "schedule_request_expire_hours": cls._parse_int(
                source.get(cls.KEY_SCHEDULE_REQUEST_EXPIRE_HOURS),
                1,
                1,
                cls.MAX_INTERVAL_HOURS,
            ),
            "schedule_nsfw_retry_minutes": cls._parse_int(
                source.get(cls.KEY_SCHEDULE_NSFW_RETRY_MINUTES),
                10,
                1,
                cls.MAX_INTERVAL_MINUTES,
            ),
            "db_backup_retention_days": cls._parse_int(
                source.get(cls.KEY_DB_BACKUP_RETENTION_DAYS), 7, 0, cls.MAX_DAYS
            ),
        }

    @classmethod
    def get_ops_config_from_cache(cls) -> dict[str, Any]:
        """同步读取内存缓存中的定时任务调度与运维策略配置。"""
        return cls._build_ops_config(cls.cache)

    async def get_ops_config(self) -> dict[str, Any]:
        """读取数据库/缓存中的定时任务调度与运维策略配置。"""
        keys = (
            *(
                self.schedule_key(name) + suffix
                for name in self.SCHEDULE_DEFAULTS
                for suffix in ("", "_day", "_time")
            ),
            self.KEY_SCHEDULE_WATCH_TIME_LEADERBOARD_WEEKDAY,
            self.KEY_SCHEDULE_WATCH_TIME_LEADERBOARD_TIME,
            self.KEY_SCHEDULE_REQUEST_EXPIRE_HOURS,
            self.KEY_SCHEDULE_NSFW_RETRY_MINUTES,
            self.KEY_DB_BACKUP_RETENTION_DAYS,
        )
        source: dict[str, str] = {}
        for key in keys:
            val = await self.get_settings(key)
            if val is not None:
                source[key] = val
        return self._build_ops_config(source)

    @classmethod
    def _build_watch_time_config(cls, source: dict[str, str]) -> dict[str, int]:
        """从配置键值字典解析播放时长上限、Emby 心跳间隔与断线宽限参数。

        Args:
            source: 包含播放时长配置键的字典。

        Returns:
            包含整数化参数与边界保底后的配置字典。
        """
        return {
            "watch_time_daily_cap_seconds": cls._parse_int(
                source.get(cls.KEY_WATCH_TIME_DAILY_CAP_SECONDS), 43200, 0
            ),
            "watch_time_heartbeat_interval_seconds": cls._parse_int(
                source.get(cls.KEY_WATCH_TIME_HEARTBEAT_INTERVAL_SECONDS), 30, 5
            ),
            "watch_time_disconnect_grace_seconds": cls._parse_int(
                source.get(cls.KEY_WATCH_TIME_DISCONNECT_GRACE_SECONDS), 45, 5
            ),
        }

    @classmethod
    def is_watch_time_enabled_from_cache(cls) -> bool:
        """同步读取全局播放时长统计总开关状态。"""
        return cls.cache.get(cls.KEY_ENABLE_WATCH_TIME, "true") == "true"

    async def is_watch_time_enabled(self) -> bool:
        """异步读取全局播放时长统计总开关状态。"""
        return await self.get_settings(self.KEY_ENABLE_WATCH_TIME, "true") == "true"

    async def is_leaderboards_enabled(self) -> bool:
        """读取小程序榜单页开关。"""
        return await self.get_settings(self.KEY_ENABLE_LEADERBOARDS, "true") == "true"

    async def is_watch_time_leaderboard_enabled(self) -> bool:
        """读取观看时长榜是否公开；播放时长统计关闭时始终不公开。"""
        enabled = await self.get_settings(
            self.KEY_ENABLE_WATCH_TIME_LEADERBOARD, "false"
        )
        return enabled == "true" and await self.is_watch_time_enabled()

    async def get_watch_time_config(self) -> dict[str, int]:
        """读取数据库/缓存中的播放时长上限与 Emby 心跳参数配置。"""
        keys = (
            self.KEY_WATCH_TIME_DAILY_CAP_SECONDS,
            self.KEY_WATCH_TIME_HEARTBEAT_INTERVAL_SECONDS,
            self.KEY_WATCH_TIME_DISCONNECT_GRACE_SECONDS,
        )
        source: dict[str, str] = {}
        for key in keys:
            val = await self.get_settings(key)
            if val is not None:
                source[key] = val
        return self._build_watch_time_config(source)

    @classmethod
    def _build_traffic_config(cls, source: dict[str, str]) -> TrafficConfigDict:
        """从配置键值字典解析 Nginx 流量 UDP 监听与刷盘周期配置

        Args:
            source: 包含流量监听与刷盘配置键的字典。

        Returns:
            经过端口上下界保底与类型转换后的 ``TrafficConfigDict``。
        """
        raw_host = (source.get(cls.KEY_TRAFFIC_UDP_HOST) or "").strip()
        udp_host = raw_host or "0.0.0.0"
        udp_port = cls._parse_int(source.get(cls.KEY_TRAFFIC_UDP_PORT), 5140, 1)
        # UDP 端口号有效范围为 1..65535，越界时回退默认端口 5140
        if udp_port > 65535:
            udp_port = 5140
        flush_interval = cls._parse_int(
            source.get(cls.KEY_TRAFFIC_FLUSH_INTERVAL_SECONDS), 10, 1
        )
        return {
            "traffic_udp_host": udp_host,
            "traffic_udp_port": udp_port,
            "traffic_flush_interval_seconds": flush_interval,
        }

    @classmethod
    def get_traffic_config_from_cache(cls) -> TrafficConfigDict:
        """同步读取内存缓存中的流量 UDP 监听、刷盘及流量包单价参数

        Returns:
            包含当前缓存流量参数的 ``TrafficConfigDict``。
        """
        return cls._build_traffic_config(cls.cache)

    @classmethod
    def is_traffic_enabled_from_cache(cls) -> bool:
        """同步读取全局流量采集总开关状态（默认关闭以确保未配置 Nginx 时安全降级）

        Returns:
            全局流量总开关开启返回 ``True``，否则返回 ``False``。
        """
        return cls.cache.get(cls.KEY_ENABLE_TRAFFIC, "false") == "true"

    async def is_traffic_enabled(self) -> bool:
        """异步读取全局流量采集总开关状态

        Returns:
            全局流量总开关开启返回 ``True``，否则返回 ``False``。
        """
        return await self.get_settings(self.KEY_ENABLE_TRAFFIC, "false") == "true"

    async def get_traffic_config(self) -> TrafficConfigDict:
        """读取数据库/缓存中的流量 UDP 监听与刷盘周期配置

        Returns:
            经规范化与默认值兜底后的 ``TrafficConfigDict``。
        """
        keys = (
            self.KEY_TRAFFIC_UDP_HOST,
            self.KEY_TRAFFIC_UDP_PORT,
            self.KEY_TRAFFIC_FLUSH_INTERVAL_SECONDS,
        )
        source: dict[str, str] = {}
        for key in keys:
            val = await self.get_settings(key)
            if val is not None:
                source[key] = val
        return self._build_traffic_config(source)

    @staticmethod
    def parse_int_id_list(raw: str | None) -> list[int]:
        """解析逗号或空白分隔的正整数 ID 列表（忽略非法片段并保持去重顺序）。"""
        if not raw:
            return []
        normalized = raw.replace("\r\n", "\n").replace("\n", ",").replace(" ", ",")
        result: list[int] = []
        seen: set[int] = set()
        for part in normalized.split(","):
            token = part.strip()
            if not token:
                continue
            try:
                val = int(token)
            except ValueError:
                continue
            if val > 0 and val not in seen:
                seen.add(val)
                result.append(val)
        return result

    @classmethod
    def _build_chat_drop_games_config(cls, source: dict[str, str]) -> dict[str, Any]:
        """从键值映射解析聊天掉落与限时小游戏全量配置并执行边界兜底。"""
        min_messages = cls._parse_int(source.get(cls.KEY_GAME_MIN_MESSAGES), 15, 1)
        max_messages = cls._parse_int(source.get(cls.KEY_GAME_MAX_MESSAGES), 50, 1)
        if max_messages < min_messages:
            max_messages = min_messages

        prob = cls._parse_float(
            source.get(cls.KEY_GAME_TRIGGER_PROBABILITY), 0.15, 0.01
        )
        if prob > 1.0:
            prob = 1.0

        pts_min = cls._parse_int(source.get(cls.KEY_GAME_REWARD_POINTS_MIN), 5, 1)
        pts_max = cls._parse_int(source.get(cls.KEY_GAME_REWARD_POINTS_MAX), 15, 1)
        if pts_max < pts_min:
            pts_max = pts_min

        traffic_ratio = cls._parse_float(
            source.get(cls.KEY_GAME_REWARD_TRAFFIC_RATIO), 0.2, 0.05
        )
        if traffic_ratio > 5.0:
            traffic_ratio = 5.0

        difficulty = (
            (source.get(cls.KEY_GAME_SUDOKU_DIFFICULTY) or "easy").strip().lower()
        )
        if difficulty not in ("easy", "medium", "hard"):
            difficulty = "easy"

        return {
            "enable_chat_drop_games": (
                source.get(cls.KEY_ENABLE_CHAT_DROP_GAMES, "false") == "true"
            ),
            "cooldown_minutes": cls._parse_int(
                source.get(cls.KEY_GAME_COOLDOWN_MINUTES), 30, 0
            ),
            "min_active_users": cls._parse_int(
                source.get(cls.KEY_GAME_MIN_ACTIVE_USERS), 2, 1
            ),
            "min_messages": min_messages,
            "max_messages": max_messages,
            "trigger_probability": round(prob, 4),
            "daily_award_limit": cls._parse_int(
                source.get(cls.KEY_GAME_DAILY_AWARD_LIMIT), 5, 1
            ),
            "allow_admin_participate": (
                source.get(cls.KEY_GAME_ALLOW_ADMIN_PARTICIPATE, "true") == "true"
            ),
            "allowed_topic_ids": cls.parse_int_id_list(
                source.get(cls.KEY_GAME_ALLOWED_TOPIC_IDS)
            ),
            "chest_enabled": source.get(cls.KEY_GAME_CHEST_ENABLED, "true") == "true",
            "chest_weight": cls._parse_int(
                source.get(cls.KEY_GAME_CHEST_WEIGHT), 30, 0
            ),
            "chest_duration_seconds": cls._parse_int(
                source.get(cls.KEY_GAME_CHEST_DURATION_SECONDS), 60, 15
            ),
            "chest_slots": cls._parse_int(source.get(cls.KEY_GAME_CHEST_SLOTS), 5, 1),
            "quiz_enabled": source.get(cls.KEY_GAME_QUIZ_ENABLED, "true") == "true",
            "quiz_weight": cls._parse_int(source.get(cls.KEY_GAME_QUIZ_WEIGHT), 30, 0),
            "quiz_duration_seconds": cls._parse_int(
                source.get(cls.KEY_GAME_QUIZ_DURATION_SECONDS), 120, 30
            ),
            "quiz_server_ids": cls.parse_int_id_list(
                source.get(cls.KEY_GAME_QUIZ_SERVER_IDS)
            ),
            "quiz_max_attempts": cls._parse_int(
                source.get(cls.KEY_GAME_QUIZ_MAX_ATTEMPTS), 5, 1
            ),
            "bomb_enabled": source.get(cls.KEY_GAME_BOMB_ENABLED, "true") == "true",
            "bomb_weight": cls._parse_int(source.get(cls.KEY_GAME_BOMB_WEIGHT), 25, 0),
            "bomb_duration_seconds": cls._parse_int(
                source.get(cls.KEY_GAME_BOMB_DURATION_SECONDS), 120, 20
            ),
            "bomb_max_number": cls._parse_int(
                source.get(cls.KEY_GAME_BOMB_MAX_NUMBER), 100, 10
            ),
            "bomb_participation_reward": (
                source.get(cls.KEY_GAME_BOMB_PARTICIPATION_REWARD, "true") == "true"
            ),
            "sudoku_enabled": source.get(cls.KEY_GAME_SUDOKU_ENABLED, "true") == "true",
            "sudoku_weight": cls._parse_int(
                source.get(cls.KEY_GAME_SUDOKU_WEIGHT), 15, 0
            ),
            "sudoku_duration_seconds": cls._parse_int(
                source.get(cls.KEY_GAME_SUDOKU_DURATION_SECONDS), 300, 60
            ),
            "sudoku_difficulty": difficulty,
            "sudoku_max_winners": cls._parse_int(
                source.get(cls.KEY_GAME_SUDOKU_MAX_WINNERS), 3, 1
            ),
            "sudoku_min_solve_seconds": cls._parse_int(
                source.get(cls.KEY_GAME_SUDOKU_MIN_SOLVE_SECONDS), 8, 1
            ),
            "reward_points_enabled": (
                source.get(cls.KEY_GAME_REWARD_POINTS_ENABLED, "true") == "true"
            ),
            "reward_points_weight": cls._parse_int(
                source.get(cls.KEY_GAME_REWARD_POINTS_WEIGHT), 60, 0
            ),
            "reward_points_min": pts_min,
            "reward_points_max": pts_max,
            "reward_traffic_enabled": (
                source.get(cls.KEY_GAME_REWARD_TRAFFIC_ENABLED, "true") == "true"
            ),
            "reward_traffic_weight": cls._parse_int(
                source.get(cls.KEY_GAME_REWARD_TRAFFIC_WEIGHT), 20, 0
            ),
            "reward_traffic_ratio": round(traffic_ratio, 2),
            "reward_code_signup_enabled": (
                source.get(cls.KEY_GAME_REWARD_CODE_SIGNUP_ENABLED, "false") == "true"
            ),
            "reward_code_signup_weight": cls._parse_int(
                source.get(cls.KEY_GAME_REWARD_CODE_SIGNUP_WEIGHT), 5, 0
            ),
            "reward_code_renew_enabled": (
                source.get(cls.KEY_GAME_REWARD_CODE_RENEW_ENABLED, "false") == "true"
            ),
            "reward_code_renew_weight": cls._parse_int(
                source.get(cls.KEY_GAME_REWARD_CODE_RENEW_WEIGHT), 5, 0
            ),
            "reward_extend_enabled": (
                source.get(cls.KEY_GAME_REWARD_EXTEND_ENABLED, "true") == "true"
            ),
            "reward_extend_weight": cls._parse_int(
                source.get(cls.KEY_GAME_REWARD_EXTEND_WEIGHT), 10, 0
            ),
            "reward_extend_days": cls._parse_int(
                source.get(cls.KEY_GAME_REWARD_EXTEND_DAYS), 1, 1
            ),
        }

    @classmethod
    def is_chat_drop_games_enabled_from_cache(cls) -> bool:
        """同步读取聊天掉落与限时小游戏模块总开关状态。"""
        return cls.cache.get(cls.KEY_ENABLE_CHAT_DROP_GAMES, "false") == "true"

    async def is_chat_drop_games_enabled(self) -> bool:
        """异步读取聊天掉落与限时小游戏模块总开关状态。"""
        return (
            await self.get_settings(self.KEY_ENABLE_CHAT_DROP_GAMES, "false") == "true"
        )

    @classmethod
    def get_chat_drop_games_config_from_cache(cls) -> dict[str, Any]:
        """同步读取缓存中的聊天掉落与限时小游戏全量配置。"""
        return cls._build_chat_drop_games_config(cls.cache)

    async def get_chat_drop_games_config(self) -> dict[str, Any]:
        """异步读取聊天掉落与限时小游戏全量配置。"""
        keys = (
            self.KEY_ENABLE_CHAT_DROP_GAMES,
            self.KEY_GAME_COOLDOWN_MINUTES,
            self.KEY_GAME_MIN_ACTIVE_USERS,
            self.KEY_GAME_MIN_MESSAGES,
            self.KEY_GAME_MAX_MESSAGES,
            self.KEY_GAME_TRIGGER_PROBABILITY,
            self.KEY_GAME_DAILY_AWARD_LIMIT,
            self.KEY_GAME_ALLOW_ADMIN_PARTICIPATE,
            self.KEY_GAME_ALLOWED_TOPIC_IDS,
            self.KEY_GAME_CHEST_ENABLED,
            self.KEY_GAME_CHEST_WEIGHT,
            self.KEY_GAME_CHEST_DURATION_SECONDS,
            self.KEY_GAME_CHEST_SLOTS,
            self.KEY_GAME_QUIZ_ENABLED,
            self.KEY_GAME_QUIZ_WEIGHT,
            self.KEY_GAME_QUIZ_DURATION_SECONDS,
            self.KEY_GAME_QUIZ_SERVER_IDS,
            self.KEY_GAME_QUIZ_MAX_ATTEMPTS,
            self.KEY_GAME_BOMB_ENABLED,
            self.KEY_GAME_BOMB_WEIGHT,
            self.KEY_GAME_BOMB_DURATION_SECONDS,
            self.KEY_GAME_BOMB_MAX_NUMBER,
            self.KEY_GAME_BOMB_PARTICIPATION_REWARD,
            self.KEY_GAME_SUDOKU_ENABLED,
            self.KEY_GAME_SUDOKU_WEIGHT,
            self.KEY_GAME_SUDOKU_DURATION_SECONDS,
            self.KEY_GAME_SUDOKU_DIFFICULTY,
            self.KEY_GAME_SUDOKU_MAX_WINNERS,
            self.KEY_GAME_SUDOKU_MIN_SOLVE_SECONDS,
            self.KEY_GAME_REWARD_POINTS_ENABLED,
            self.KEY_GAME_REWARD_POINTS_WEIGHT,
            self.KEY_GAME_REWARD_POINTS_MIN,
            self.KEY_GAME_REWARD_POINTS_MAX,
            self.KEY_GAME_REWARD_TRAFFIC_ENABLED,
            self.KEY_GAME_REWARD_TRAFFIC_WEIGHT,
            self.KEY_GAME_REWARD_TRAFFIC_RATIO,
            self.KEY_GAME_REWARD_CODE_SIGNUP_ENABLED,
            self.KEY_GAME_REWARD_CODE_SIGNUP_WEIGHT,
            self.KEY_GAME_REWARD_CODE_RENEW_ENABLED,
            self.KEY_GAME_REWARD_CODE_RENEW_WEIGHT,
            self.KEY_GAME_REWARD_EXTEND_ENABLED,
            self.KEY_GAME_REWARD_EXTEND_WEIGHT,
            self.KEY_GAME_REWARD_EXTEND_DAYS,
        )
        source: dict[str, str] = {}
        for key in keys:
            val = await self.get_settings(key)
            if val is not None:
                source[key] = val
        return self._build_chat_drop_games_config(source)
