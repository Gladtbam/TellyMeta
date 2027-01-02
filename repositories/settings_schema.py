"""全部设置项的声明：键名、默认值、允许的范围，以及怎样存成文字。

新增设置时在所属的组里加一行即可：读取、保存与首次启动时写入默认值都以这里为准。
字段名与小程序接口一致，因此接口数据可以整组保存。
"""

import math
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

# 时间类设置的上限；过大的值会使日期运算溢出，导致任务失败甚至程序无法启动
MAX_DAYS = 36500
MAX_INTERVAL_HOURS = 720
MAX_INTERVAL_MINUTES = 10080
MAX_VERIFICATION_FAILURES = 100
MAX_WELCOME_KEEP_MINUTES = 1440
# Telegram 把超过 366 天的禁言视为永久
MAX_JOIN_MUTE_MINUTES = 43200
MAX_JOIN_NOTICE_SECONDS = 300
MAX_NEWCOMER_WAIT_DAYS = 365

SUBTITLE_FORMATS = ("ass", "srt", "vtt", "sub", "sup")


@dataclass(frozen=True, slots=True)
class Setting:
    """一个设置项。

    Attributes:
        key: 数据库中的键名，发布后不能修改。
        default: 默认值，以存储时的文字表示。
        parse: 把文字转换为程序使用的值；无法识别时抛出 ``ValueError``，改用默认值。
        dump: 把程序使用的值转换为文字。
        secret: 需要加密保存时填写在日志中的名称。
    """

    key: str
    default: str
    parse: Callable[[str], Any]
    dump: Callable[[Any], str] = str
    secret: str = ""

    def read(self, saved: str | None) -> Any:
        """解析保存的文字；没有保存过或内容无效时返回默认值。"""
        if saved is not None:
            try:
                return self.parse(saved)
            except ValueError:
                pass
        return self.parse(self.default)


type SettingGroup = dict[str, Setting]


def parse_int_id_list(raw: str) -> list[int]:
    """解析逗号或空白分隔的正整数 ID，忽略无效内容并去重。"""
    numbers = (int(part) for part in raw.replace(",", " ").split() if part.isdecimal())
    return list(dict.fromkeys(number for number in numbers if number > 0))


def _switch(key: str, default: bool) -> Setting:
    return Setting(
        key,
        "true" if default else "false",
        lambda raw: raw == "true",
        lambda value: "true" if value else "false",
    )


def _text(key: str, default: str = "", *, secret: str = "") -> Setting:
    return Setting(key, default, str, secret=secret)


def _filled_text(key: str, default: str) -> Setting:
    """不允许为空的文字。"""

    def parse(raw: str) -> str:
        if not (value := raw.strip()):
            raise ValueError
        return value

    return Setting(key, default, parse)


def _choice(key: str, default: str, *others: str) -> Setting:
    def parse(raw: str) -> str:
        if (value := raw.strip().lower()) not in (default, *others):
            raise ValueError
        return value

    return Setting(key, default, parse)


def _integer(
    key: str, default: int, low: int | None = 0, high: int | None = None
) -> Setting:
    """整数；小于 ``low`` 时改用默认值，大于 ``high`` 时取 ``high``。"""

    def parse(raw: str) -> int:
        value = int(raw)
        if low is not None and value < low:
            raise ValueError
        return value if high is None else min(value, high)

    return Setting(key, str(default), parse)


def _optional_integer(key: str, default: int | None = None) -> Setting:
    """可以留空的正整数，留空表示不限。"""

    def parse(raw: str) -> int | None:
        try:
            value = int(raw)
        except ValueError:
            return None
        return value if value > 0 else None

    def dump(value: int | None) -> str:
        return str(value) if value and value > 0 else ""

    return Setting(key, dump(default), parse, dump)


def _decimal(
    key: str, default: float, low: float, high: float, digits: int = 2
) -> Setting:
    """小数；小于 ``low`` 时改用默认值，大于 ``high`` 时取 ``high``。"""

    def parse(raw: str) -> float:
        value = float(raw)
        if math.isnan(value) or value < low:
            raise ValueError
        return round(min(value, high), digits)

    return Setting(key, str(default), parse, lambda value: str(round(value, digits)))


def _within(key: str, default: Any, kind: Callable[[str], Any], low, high) -> Setting:
    """超出范围时改用默认值，而不是取最接近的值。"""

    def parse(raw: str) -> Any:
        value = kind(raw)
        if not low <= value <= high:
            raise ValueError
        return value

    return Setting(key, str(default), parse)


def _id_list(key: str) -> Setting:
    return Setting(
        key, "", parse_int_id_list, lambda ids: ",".join(str(item) for item in ids)
    )


def parse_hhmm(raw: str) -> str:
    """规范化 ``HH:MM``，无效时抛出 ``ValueError``。"""
    hour, minute = map(int, raw.strip().split(":"))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError
    return f"{hour:02d}:{minute:02d}"


def _subtitle_formats(raw: str) -> list[str]:
    saved = raw.split(",")
    if not (allowed := [name for name in SUBTITLE_FORMATS if name in saved]):
        raise ValueError
    return allowed


# 功能总开关
SWITCHES: SettingGroup = {
    "enable_points": _switch("system:enable_points", True),
    "enable_verification": _switch("system:enable_verification", True),
    "enable_cleanup_inactive_users": _switch(
        "system:enable_cleanup_inactive_users", False
    ),
    # 会记录登录设备的指纹，因此由管理员主动开启
    "enable_alt_detection": _switch("system:enable_alt_detection", False),
    "enable_mkv_process": _switch("system:enable_mkv_process", True),
    "enable_llm_translate": _switch("system:enable_llm_translate", False),
    "enable_leaderboards": _switch("leaderboard:enable", True),
    "enable_watch_time_leaderboard": _switch("leaderboard:enable_watch_time", False),
    "enable_watch_time": _switch("watch_time:enable", True),
    # 没有配置 Nginx 时统计不到流量，因此默认关闭
    "enable_traffic": _switch("traffic:enable", False),
    "enable_chat_drop_games": _switch("system:enable_chat_drop_games", False),
}

# 积分的各项用途；总开关关闭时全部停用
POINTS_SWITCHES: SettingGroup = {
    "enable_points_checkin": _switch("points:enable_checkin", True),
    "enable_points_chat": _switch("points:enable_chat", True),
    "enable_points_register": _switch("points:enable_register", True),
    "enable_points_renew": _switch("points:enable_renew", True),
    "enable_points_request": _switch("points:enable_request", True),
    "enable_points_rename": _switch("points:enable_rename", True),
    "enable_points_generate_code": _switch("points:enable_generate_code", True),
    "enable_points_traffic_pack": _switch("points:enable_traffic_pack", True),
    "enable_points_spam": _switch("points:enable_spam", True),
    "enable_points_warn": _switch("points:enable_warn", True),
}
POINTS_SWITCH_LABELS = {
    "points:enable_checkin": "签到积分",
    "points:enable_chat": "群聊发言积分",
    "points:enable_register": "积分自注册",
    "points:enable_renew": "积分续期",
    "points:enable_request": "积分求片",
    "points:enable_rename": "积分改名",
    "points:enable_generate_code": "积分生成激活码",
    "points:enable_traffic_pack": "积分兑换流量包",
    "points:enable_spam": "刷屏扣分",
    "points:enable_warn": "警告扣分",
}

MKV: SettingGroup = {"mkv_exclude_keywords": _text("system:mkv_exclude_keywords")}

LLM: SettingGroup = {
    "ai_api_key": _text("system:ai_api_key", secret="AI API Key"),
    "ai_base_url": _filled_text("system:ai_base_url", "https://api.openai.com/v1"),
    "ai_model": _filled_text("system:ai_model", "gpt-4o-mini"),
    "ai_temperature": _decimal("system:ai_temperature", 1.3, 0, 2),
    "ai_rpm": _optional_integer("system:ai_rpm", 60),
    "ai_rpd": _optional_integer("system:ai_rpd"),
    "ai_tpm": _optional_integer("system:ai_tpm"),
    "ai_concurrency": _integer("system:ai_concurrency", 1, 1),
}

METADATA: SettingGroup = {
    "tmdb_api_key": _text("system:tmdb_api_key", secret="TMDB API Key"),
    "tvdb_api_key": _text("system:tvdb_api_key", secret="TVDB API Key"),
}

POINTS: SettingGroup = {
    "points_renew_mode": _choice("points:renew_mode", "median", "fixed"),
    "points_renew_fixed": _integer("points:renew_fixed", 100),
    "points_renew_min": _integer("points:renew_min", 100),
    "points_renew_max": _integer("points:renew_max", 1000),
    # 签到区间可以为负数，抽到时扣分
    "points_checkin_min": _integer("points:checkin_min", 1, None),
    "points_checkin_max": _integer("points:checkin_max", 3, None),
    "points_checkin_consecutive_bonus": _integer("points:checkin_consecutive_bonus", 2),
    "points_checkin_lucky_interval": _integer("points:checkin_lucky_interval", 7),
    # count：每条 1 分；share：限定每次发放的总量，按发言占比分
    "points_message_mode": _choice("points:message_mode", "count", "share"),
    "points_message_pool": _integer("points:message_pool", 100, 1),
    "points_message_pool_per_speaker": _integer("points:message_pool_per_speaker", 5),
    "points_message_daily_cap": _integer("points:message_daily_cap", 20),
    "points_message_interval_seconds": _integer(
        "points:message_interval_seconds", 60, 0, 86400
    ),
    "points_spam_threshold": _integer("points:spam_threshold", 5),
    "points_discount_enabled": _switch("points:discount_enabled", False),
    "points_discount_rate": _within(
        "points:discount_rate", 0.8, lambda raw: round(float(raw), 2), 0.01, 0.99
    ),
    "points_discount_start_at": _filled_text("points:discount_start_at", "0"),
    "points_discount_end_at": _filled_text("points:discount_end_at", "0"),
    "points_discount_apply_register": _switch("points:discount_apply_register", True),
    "points_discount_apply_renew": _switch("points:discount_apply_renew", True),
    "points_discount_apply_generate_code": _switch(
        "points:discount_apply_generate_code", False
    ),
    "points_discount_apply_request": _switch("points:discount_apply_request", False),
    "points_discount_apply_rename": _switch("points:discount_apply_rename", False),
    "points_discount_apply_traffic_pack": _switch(
        "points:discount_apply_traffic_pack", False
    ),
    "points_discount_pin_announcement": _switch(
        "points:discount_pin_announcement", False
    ),
    "points_discount_pin_notify": _switch("points:discount_pin_notify", True),
}

# 当前置顶在主群的折扣公告，0 表示没有
DISCOUNT_PIN: SettingGroup = {
    "chat_id": _integer("points:discount_pin_chat_id", 0, None),
    "message_id": _integer("points:discount_pin_message_id", 0),
}

# 主群消息过滤；名单每行一条
GROUP_FILTER: SettingGroup = {
    "command_filter_mode": _choice(
        "moderation:command_filter_mode", "off", "blacklist", "whitelist"
    ),
    "command_blacklist": _text("moderation:command_blacklist"),
    "command_whitelist": _text("moderation:command_whitelist"),
    # 整条消息只有这些字时不计发言积分 / 算违规；出现在消息中就算违规
    "unscored_messages": _text(
        "moderation:unscored_messages", "冒泡\n冒个泡\n好\n签到\n观看度"
    ),
    "blocked_messages": _text("moderation:blocked_messages"),
    "blocked_keywords": _text("moderation:blocked_keywords"),
}

# 不能用作媒体账号用户名的名称；每行一条
USERNAMES: SettingGroup = {
    # 忽略前后的数字与符号后，整个用户名就是它
    "blocked_usernames": _text(
        "account:blocked_usernames",
        "admin\nadministrator\nsysadmin\nsuperuser\nroot\nsystem\nowner\n"
        "moderator\nstaff\nofficial\nsupport\nservice\nbot\nemby\njellyfin\n"
        "系统\n群主\n服主\n站长\n机器人",
    ),
    # 出现在用户名的任何位置
    "blocked_username_words": _text(
        "account:blocked_username_words", "管理员\n管理員\n官方\n客服"
    ),
}

POLICY: SettingGroup = {
    "verification_timeout_minutes": _integer(
        "policy:verification_timeout_minutes", 5, 1, MAX_INTERVAL_MINUTES
    ),
    "verification_max_failures": _integer(
        "policy:verification_max_failures", 3, 0, MAX_VERIFICATION_FAILURES
    ),
    # 入群满几天后才能领取群内的奖励，0 表示不限
    "newcomer_wait_days": _integer(
        "policy:newcomer_wait_days", 0, 0, MAX_NEWCOMER_WAIT_DAYS
    ),
    "account_delete_grace_days": _integer(
        "policy:account_delete_grace_days", 7, 0, MAX_DAYS
    ),
    "account_renew_advance_days": _integer(
        "policy:account_renew_advance_days", 7, 0, MAX_DAYS
    ),
    "request_expire_days": _integer("policy:request_expire_days", 7, 1, MAX_DAYS),
}

# 新成员入群后的欢迎消息，以及暂时不能发言的时长（0 表示不禁言）
JOIN_WELCOME: SettingGroup = {
    "join_welcome_enabled": _switch("join_welcome:enabled", True),
    "join_welcome_text": _text(
        "join_welcome:text",
        "🎉 欢迎新成员 {昵称} 加入本群！\n\n新成员 {禁言时长}后可以发言。",
    ),
    "welcome_message_keep_minutes": _integer(
        "policy:welcome_message_keep_minutes", 5, 0, MAX_WELCOME_KEEP_MINUTES
    ),
    "join_mute_minutes": _integer(
        "join_welcome:mute_minutes", 0, 0, MAX_JOIN_MUTE_MINUTES
    ),
}

# Cloudflare Turnstile 的两个密钥，都填写后代替图片验证码
HUMAN_CHECK: SettingGroup = {
    "turnstile_site_key": _text("human_check:turnstile_site_key"),
    "turnstile_secret_key": _text(
        "human_check:turnstile_secret_key", secret="Turnstile 密钥"
    ),
}

# 新成员通过入群验证前必须阅读的须知；错误答案每行一条
JOIN_NOTICE: SettingGroup = {
    "join_notice_enabled": _switch("join_notice:enabled", False),
    "join_notice_text": _text("join_notice:text"),
    "join_notice_url": _text("join_notice:url"),
    "join_notice_seconds": _integer(
        "join_notice:min_seconds", 15, 0, MAX_JOIN_NOTICE_SECONDS
    ),
    "join_notice_question": _text("join_notice:question"),
    "join_notice_answer": _text("join_notice:answer"),
    "join_notice_wrong_answers": _text("join_notice:wrong_answers"),
}

# 允许上传的字幕格式，以及每人每天的上限（0 表示不限）
SUBTITLES: SettingGroup = {
    "subtitle_formats": Setting(
        "subtitle:formats", ",".join(SUBTITLE_FORMATS), _subtitle_formats, ",".join
    ),
    "subtitle_daily_uploads": _integer("subtitle:daily_uploads", 20),
    "subtitle_daily_mb": _integer("subtitle:daily_mb", 200),
}

# 红包与抽奖；成员发红包等于开放积分转让，因此默认关闭
GIVEAWAYS: SettingGroup = {
    "red_packet_members_can_send": _switch(
        "giveaway:members_can_send_red_packets", False
    ),
    "red_packet_daily_points": _integer("giveaway:red_packet_daily_points", 100),
    "red_packet_min_shares": _integer("giveaway:red_packet_min_shares", 3),
    "red_packet_expire_hours": _integer("giveaway:red_packet_expire_hours", 24),
    "giveaway_topic_id": _integer("giveaway:topic_id", 0),
}

# 定时任务；其中的 crontab 表达式另见 ``SCHEDULES``
OPS: SettingGroup = {
    "schedule_watch_time_leaderboard_weekday": _integer(
        "ops:schedule_watch_time_leaderboard_weekday", 0, 0, 6
    ),
    "schedule_watch_time_leaderboard_time": Setting(
        "ops:schedule_watch_time_leaderboard_time", "10:00", parse_hhmm
    ),
    "schedule_request_expire_hours": _integer(
        "ops:schedule_request_expire_hours", 1, 1, MAX_INTERVAL_HOURS
    ),
    "schedule_nsfw_retry_minutes": _integer(
        "ops:schedule_nsfw_retry_minutes", 10, 1, MAX_INTERVAL_MINUTES
    ),
    "db_backup_retention_days": _integer(
        "ops:db_backup_retention_days", 7, 0, MAX_DAYS
    ),
}

WATCH_TIME: SettingGroup = {
    "watch_time_daily_cap_seconds": _integer("watch_time:daily_cap_seconds", 43200),
    "watch_time_heartbeat_interval_seconds": _integer(
        "watch_time:heartbeat_interval_seconds", 30, 5
    ),
    "watch_time_disconnect_grace_seconds": _integer(
        "watch_time:disconnect_grace_seconds", 45, 5
    ),
}

TRAFFIC: SettingGroup = {
    "traffic_udp_host": _filled_text("traffic:udp_host", "0.0.0.0"),
    "traffic_udp_port": _within("traffic:udp_port", 5140, int, 1, 65535),
    "traffic_flush_interval_seconds": _integer("traffic:flush_interval_seconds", 10, 1),
}

GAMES: SettingGroup = {
    "cooldown_minutes": _integer("game:cooldown_minutes", 30),
    "min_active_users": _integer("game:min_active_users", 2, 1),
    "min_messages": _integer("game:min_messages", 15, 1),
    "max_messages": _integer("game:max_messages", 50, 1),
    "trigger_probability": _decimal("game:trigger_probability", 0.15, 0.01, 1, 4),
    "daily_award_limit": _integer("game:daily_award_limit", 5, 1),
    "allow_admin_participate": _switch("game:allow_admin_participate", True),
    "allowed_topic_ids": _id_list("game:allowed_topic_ids"),
    "card_follow_messages": _integer("game:card_follow_messages", 10, 0, 200),
    "chest_enabled": _switch("game:chest_enabled", True),
    "chest_weight": _integer("game:chest_weight", 30),
    "chest_duration_seconds": _integer("game:chest_duration_seconds", 60, 15),
    "chest_slots": _integer("game:chest_slots", 5, 1),
    "quiz_enabled": _switch("game:quiz_enabled", True),
    "quiz_weight": _integer("game:quiz_weight", 30),
    "quiz_duration_seconds": _integer("game:quiz_duration_seconds", 120, 30),
    "quiz_server_ids": _id_list("game:quiz_server_ids"),
    "quiz_max_attempts": _integer("game:quiz_max_attempts", 5, 1),
    "bomb_enabled": _switch("game:bomb_enabled", True),
    "bomb_weight": _integer("game:bomb_weight", 25),
    "bomb_duration_seconds": _integer("game:bomb_duration_seconds", 120, 20),
    "bomb_max_number": _integer("game:bomb_max_number", 100, 10),
    "bomb_participation_reward": _switch("game:bomb_participation_reward", True),
    "sudoku_enabled": _switch("game:sudoku_enabled", True),
    "sudoku_weight": _integer("game:sudoku_weight", 15),
    "sudoku_duration_seconds": _integer("game:sudoku_duration_seconds", 300, 60),
    "sudoku_difficulty": _choice("game:sudoku_difficulty", "easy", "medium", "hard"),
    "sudoku_max_winners": _integer("game:sudoku_max_winners", 3, 1),
    "sudoku_min_solve_seconds": _integer("game:sudoku_min_solve_seconds", 8, 1),
    "boss_enabled": _switch("game:boss_enabled", True),
    "boss_weight": _integer("game:boss_weight", 25),
    "boss_duration_seconds": _integer("game:boss_duration_seconds", 180, 30),
    "boss_players": _integer("game:boss_players", 3, 1),
    "boss_max_attacks": _integer("game:boss_max_attacks", 10, 1),
    "boss_attack_interval_seconds": _integer("game:boss_attack_interval_seconds", 3, 1),
    "riddle_enabled": _switch("game:riddle_enabled", True),
    "riddle_weight": _integer("game:riddle_weight", 25),
    "riddle_duration_seconds": _integer("game:riddle_duration_seconds", 120, 30),
    "riddle_max_attempts": _integer("game:riddle_max_attempts", 5, 1),
    "order_enabled": _switch("game:order_enabled", True),
    "order_weight": _integer("game:order_weight", 15),
    "order_duration_seconds": _integer("game:order_duration_seconds", 180, 60),
    "order_count": _integer("game:order_count", 4, 3, 6),
    "order_max_attempts": _integer("game:order_max_attempts", 2, 1),
    "order_max_winners": _integer("game:order_max_winners", 3, 1),
    "order_min_solve_seconds": _integer("game:order_min_solve_seconds", 5, 1),
    "memory_enabled": _switch("game:memory_enabled", True),
    "memory_weight": _integer("game:memory_weight", 15),
    "memory_duration_seconds": _integer("game:memory_duration_seconds", 240, 60),
    "memory_pairs": _integer("game:memory_pairs", 8, 4, 12),
    "memory_max_winners": _integer("game:memory_max_winners", 3, 1),
    "reward_points_enabled": _switch("game:reward_points_enabled", True),
    "reward_points_weight": _integer("game:reward_points_weight", 60),
    "reward_points_min": _integer("game:reward_points_min", 5, 1),
    "reward_points_max": _integer("game:reward_points_max", 15, 1),
    "reward_traffic_enabled": _switch("game:reward_traffic_enabled", True),
    "reward_traffic_weight": _integer("game:reward_traffic_weight", 20),
    "reward_traffic_ratio": _decimal("game:reward_traffic_ratio", 0.2, 0.05, 5),
    "reward_code_signup_enabled": _switch("game:reward_code_signup_enabled", False),
    "reward_code_signup_weight": _integer("game:reward_code_signup_weight", 5),
    "reward_code_renew_enabled": _switch("game:reward_code_renew_enabled", False),
    "reward_code_renew_weight": _integer("game:reward_code_renew_weight", 5),
    "reward_extend_enabled": _switch("game:reward_extend_enabled", True),
    "reward_extend_weight": _integer("game:reward_extend_weight", 10),
    "reward_extend_days": _integer("game:reward_extend_days", 1, 1),
}

# 脑筋急转弯的题库。自己添加的每行一题：题目|答案|其他答案；停用的自带题每行一个题目。
# 与 GAMES 分开保存：开局时 GAMES 的全部内容会随每一局存档
RIDDLES: SettingGroup = {
    "riddle_use_builtin": _switch("riddle:use_builtin", True),
    "riddle_custom": _text("riddle:custom"),
    "riddle_disabled": _text("riddle:disabled"),
}

# 首次启动时写入数据库的设置
STORED_GROUPS = (
    SWITCHES,
    POINTS_SWITCHES,
    MKV,
    LLM,
    METADATA,
    POINTS,
    DISCOUNT_PIN,
    GROUP_FILTER,
    USERNAMES,
    POLICY,
    JOIN_WELCOME,
    JOIN_NOTICE,
    HUMAN_CHECK,
    SUBTITLES,
    GIVEAWAYS,
    OPS,
    WATCH_TIME,
    TRAFFIC,
    GAMES,
    RIDDLES,
)

# 每个任务一条 crontab 表达式；默认值不写入数据库，以便沿用旧版本分开保存的日期与时间
SCHEDULES = {
    "schedule_ban_expired": "15 0 * * *",
    "schedule_delete_banned": "30 0 * * *",
    "schedule_cleanup_inactive": "0 1 * * *",
    "schedule_settle_scores": "0 23 * * *",
    "schedule_cleanup_cache": "0 3 * * *",
    "schedule_backup_db": "0 4 * * *",
}


def schedule_key(name: str) -> str:
    """返回任务执行时间的键名。"""
    return f"ops:{name}"
