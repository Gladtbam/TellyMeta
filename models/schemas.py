import math
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    PositiveInt,
    field_validator,
    model_validator,
)

from core.economy_policy import (
    BYTES_PER_GIB,
    DEFAULT_TRAFFIC_PACK_COST_SCORE,
    DEFAULT_TRAFFIC_PACK_SIZE_GIB,
    DEFAULT_TRAFFIC_PACK_UNIT_BYTES,
)
from models.blind_boxes import BlindBoxConfigDto
from models.events import (
    ADMIN_DM_ALLOWED_CATEGORIES,
    GLOBAL_ROUTE_CATEGORIES,
    SERVER_ROUTE_CATEGORIES,
    NotificationRouteCategory,
    NotificationRouteScope,
    NotificationTargetType,
    get_optional_events_for_category,
)
from models.giveaways import GiveawayConfigDto
from models.orm import RegistrationMode, ScoreReason
from models.user_policy import DefaultUserPolicySpec

DefaultUserPolicyDto = DefaultUserPolicySpec
# 真人验证组件给出的令牌，Cloudflare 规定最长 2048 个字符
type HumanCheckToken = Annotated[str, Field(max_length=2048)]


def _validate_positive_pack_size_gib(value: float | None) -> float | None:
    """校验单包容量（GiB）大于 0 且换算字节数至少为 1 字节。"""
    if value is not None and (value <= 0 or round(value * BYTES_PER_GIB) < 1):
        raise ValueError("流量包单包容量（GiB）换算字节后必须大于 0")
    return value


# --- 子模型 ---


class PathMapping(BaseModel):
    """路径映射模型"""

    remote: str  # 远端/容器内路径
    local: str  # 本地/宿主机路径


class NsfwLibraryUpdateDto(BaseModel):
    """设置媒体库是否为 NSFW"""

    is_nsfw: bool


class NsfwLibraryDto(BaseModel):
    """NSFW 媒体库状态"""

    id: str
    name: str
    is_nsfw: bool


# --- Binding Models (媒体库绑定相关) ---


class ArrServerDto(BaseModel):
    """下载器实例简略信息"""

    id: int
    name: str
    type: str  # sonarr / radarr


class QualityProfileDto(BaseModel):
    """质量配置信息"""

    id: int
    name: str | None = None


class RootFolderDto(BaseModel):
    """根目录信息"""

    id: int
    path: str
    freeSpace: int | None = None


class BindingDto(BaseModel):
    """绑定详情"""

    arr_id: int
    arr_name: str
    arr_type: str
    quality_profile_id: int
    root_folder: str


class LibraryDto(BaseModel):
    """媒体库信息"""

    name: str
    id: str | None = None
    binding: BindingDto | None = None


# 激活码有效期的上限；过大的值会使日期运算溢出
MAX_CODE_EXPIRY_DAYS = 36500


class BindingUpdate(BaseModel):
    """更新绑定请求"""

    arr_id: int
    quality_profile_id: int
    root_folder: str


# --- Server Models (服务器相关) ---


class ServerDto(BaseModel):
    """用于返回给前端的服务器信息（已脱敏）"""

    id: int
    name: str
    server_type: str
    url: str
    public_url: str | None = None
    is_enabled: bool

    # 敏感字段脱敏处理
    api_key_masked: bool = True
    webhook_token: str | None = None

    # 基础配置
    notify_topic_id: int | None = None
    request_notify_topic_id: int | None = None

    # Emby/Jellyfin 特有配置
    registration_mode: str | None = None
    registration_count_limit: int = 0
    registration_time_limit: str = "0"
    registration_expiry_months: int = Field(default=1, ge=1)
    registration_external_url: str | None = None
    registration_external_parser: str | None = None
    registration_pin_announcement: bool = False
    registration_pin_notify: bool = True
    code_expiry_days: int = 30
    nsfw_enabled: bool | None = None
    allow_subtitle_upload: bool = True
    allow_request: bool = False
    request_points_mode: str = "fixed"
    request_points_fixed: int = Field(default=0, ge=0)
    request_points_ratio: float = Field(default=0.0, ge=0.0)
    rename_points_mode: str = "ratio"
    rename_points_fixed: int = Field(default=0, ge=0)
    rename_points_ratio: float = Field(default=0.2, ge=0.0)
    allow_nfo: bool = True
    enable_mkv_process: bool = True
    enable_llm_translate: bool = True
    enable_watch_time: bool = True
    enable_watch_time_renewal: bool = False
    watch_time_renewal_threshold_seconds: int = Field(default=0, ge=0)
    enable_traffic: bool = False
    enable_traffic_alert: bool = True
    enable_traffic_auto_suspend: bool = False
    traffic_quota_bytes: int = Field(default=0, ge=0)
    allow_traffic_pack: bool = False
    traffic_pack_points_mode: str = "fixed"
    traffic_pack_points_fixed: int = Field(default=50, ge=1)
    traffic_pack_points_ratio: float = Field(default=0.5, gt=0.0)
    traffic_pack_size_gib: float = Field(default=10.0, gt=0.0)
    default_user_policy: DefaultUserPolicyDto = Field(
        default_factory=DefaultUserPolicyDto
    )
    tos: str | None = None

    # 高级配置
    path_mappings: list[PathMapping] = []
    qb_username: str | None = None
    qb_torrent_limit: int = 43200
    qb_server_id: int | None = None

    class Config:
        from_attributes = True


class ServerCreate(BaseModel):
    """用于创建服务器的请求体"""

    # 与 ServerUpdate 一致地拒绝未声明字段，避免表单项被静默丢弃
    model_config = ConfigDict(extra="forbid")

    name: str
    server_type: str
    url: str
    public_url: str | None = Field(default=None, max_length=255)
    api_key: str
    is_enabled: bool = True
    registration_mode: str = RegistrationMode.DEFAULT
    registration_count_limit: int = 0
    registration_time_limit: str = "0"
    registration_external_url: str | None = None
    registration_external_parser: str | None = None
    registration_expiry_months: int = Field(default=1, ge=1)
    registration_pin_announcement: bool = False
    registration_pin_notify: bool = True
    code_expiry_days: int = Field(default=30, le=MAX_CODE_EXPIRY_DAYS)
    nsfw_enabled: bool = True
    allow_subtitle_upload: bool = True
    allow_request: bool = False
    request_points_mode: Literal["fixed", "ratio"] = "fixed"
    request_points_fixed: int = Field(default=0, ge=0)
    request_points_ratio: FiniteFloat = Field(default=0.0, ge=0.0)
    rename_points_mode: Literal["fixed", "ratio"] = "ratio"
    rename_points_fixed: int = Field(default=0, ge=0)
    rename_points_ratio: FiniteFloat = Field(default=0.2, ge=0.0)
    allow_nfo: bool = True
    enable_mkv_process: bool = True
    enable_llm_translate: bool = True
    enable_watch_time: bool = True
    enable_watch_time_renewal: bool = False
    watch_time_renewal_threshold_seconds: int = Field(default=0, ge=0)
    enable_traffic: bool = False
    enable_traffic_alert: bool = True
    enable_traffic_auto_suspend: bool = False
    traffic_quota_bytes: int = Field(default=0, ge=0)
    allow_traffic_pack: bool = False
    traffic_pack_points_mode: Literal["fixed", "ratio"] = "fixed"
    traffic_pack_points_fixed: int = Field(default=50, ge=1)
    traffic_pack_points_ratio: FiniteFloat = Field(default=0.5, gt=0.0)
    traffic_pack_size_gib: FiniteFloat = Field(default=10.0, gt=0.0)
    default_user_policy: DefaultUserPolicyDto | None = None
    tos: str | None = None
    path_mappings: list[PathMapping] = []
    qb_username: str | None = None
    qb_torrent_limit: int = 43200
    qb_server_id: int | None = None

    @field_validator("traffic_pack_size_gib")
    @classmethod
    def _check_pack_size_gib(cls, value: float) -> float:
        """校验单包容量 GiB 在换算字节后至少为 1 字节。"""
        checked = _validate_positive_pack_size_gib(value)
        assert checked is not None
        return checked


class ServerUpdate(BaseModel):
    """用于更新服务器的请求体"""

    # 显式拒绝已废弃的 registration_expiry_days 等未声明字段，防止静默忽略误导调用方
    model_config = ConfigDict(extra="forbid")

    name: str | None = None
    url: str | None = None
    # 空字符串表示清空，恢复为与 url 相同
    public_url: str | None = Field(default=None, max_length=255)
    api_key: str | None = None  # 前端传 "****" 或 null 时忽略
    is_enabled: bool | None = None

    notify_topic_id: int | None = None
    request_notify_topic_id: int | None = None

    # Emby/Jellyfin
    registration_mode: str | None = None
    registration_count_limit: int | None = None
    registration_time_limit: str | None = None  # 传递时间戳字符串
    registration_expiry_months: int | None = Field(default=None, ge=1)
    registration_external_url: str | None = None
    registration_external_parser: str | None = None
    registration_pin_announcement: bool | None = None
    registration_pin_notify: bool | None = None
    code_expiry_days: int | None = Field(default=None, le=MAX_CODE_EXPIRY_DAYS)
    nsfw_enabled: bool | None = None
    allow_subtitle_upload: bool | None = None
    allow_request: bool | None = None
    request_points_mode: Literal["fixed", "ratio"] | None = None
    request_points_fixed: int | None = Field(default=None, ge=0)
    request_points_ratio: FiniteFloat | None = Field(default=None, ge=0.0)
    rename_points_mode: Literal["fixed", "ratio"] | None = None
    rename_points_fixed: int | None = Field(default=None, ge=0)
    rename_points_ratio: FiniteFloat | None = Field(default=None, ge=0.0)
    allow_nfo: bool | None = None
    enable_mkv_process: bool | None = None
    enable_llm_translate: bool | None = None
    enable_watch_time: bool | None = None
    enable_watch_time_renewal: bool | None = None
    watch_time_renewal_threshold_seconds: int | None = Field(default=None, ge=0)
    enable_traffic: bool | None = None
    enable_traffic_alert: bool | None = None
    enable_traffic_auto_suspend: bool | None = None
    traffic_quota_bytes: int | None = Field(default=None, ge=0)
    allow_traffic_pack: bool | None = None
    traffic_pack_points_mode: Literal["fixed", "ratio"] | None = None
    traffic_pack_points_fixed: int | None = Field(default=None, ge=1)
    traffic_pack_points_ratio: FiniteFloat | None = Field(default=None, gt=0.0)
    traffic_pack_size_gib: FiniteFloat | None = Field(default=None, gt=0.0)
    default_user_policy: DefaultUserPolicyDto | None = None
    tos: str | None = None

    @field_validator("traffic_pack_size_gib")
    @classmethod
    def _check_pack_size_gib(cls, value: float | None) -> float | None:
        """校验单包容量 GiB 在换算字节后至少为 1 字节。"""
        return _validate_positive_pack_size_gib(value)

    # 高级配置
    path_mappings: list[PathMapping] = []
    qb_username: str | None = None
    qb_torrent_limit: int | None = None
    qb_server_id: int | None = None


# --- System Models (系统配置相关) ---


CommandFilterMode = Literal["off", "blacklist", "whitelist"]
ChatPointsMode = Literal["count", "share"]
# 依次为 ASS/SSA、SRT、VTT、SUB/IDX 与 SUP
SubtitleFormat = Literal["ass", "srt", "vtt", "sub", "sup"]


class SystemConfigResponse(BaseModel):
    """系统开关状态响应"""

    enable_points: bool
    enable_verification: bool
    enable_cleanup_inactive_users: bool
    enable_alt_detection: bool = False
    enable_mkv_process: bool = True
    mkvtoolnix_available: bool = False
    mkv_exclude_keywords: str
    enable_llm_translate: bool = False
    ai_api_key_masked: str = ""
    ai_base_url: str = "https://api.openai.com/v1"
    ai_model: str = "gpt-4o-mini"
    ai_temperature: float = 1.3
    ai_rpm: int | None = 60
    ai_rpd: int | None = None
    ai_tpm: int | None = None
    ai_concurrency: int = 1
    tmdb_api_key_masked: str = ""
    tvdb_api_key_masked: str = ""
    enable_points_checkin: bool = True
    enable_points_chat: bool = True
    enable_points_register: bool = True
    enable_points_renew: bool = True
    enable_points_request: bool = True
    enable_points_rename: bool = True
    enable_points_generate_code: bool = True
    enable_points_traffic_pack: bool = True
    enable_points_spam: bool = True
    enable_points_warn: bool = True
    effective_points_switches: dict[str, bool] = Field(default_factory=dict)
    points_renew_mode: str = "median"
    points_renew_fixed: int = 100
    points_renew_min: int = 100
    points_renew_max: int = 1000
    points_checkin_min: int = 1
    points_checkin_max: int = 3
    points_checkin_consecutive_bonus: int = 2
    points_checkin_lucky_interval: int = 7
    points_message_mode: ChatPointsMode = "count"
    points_message_pool: int = 100
    points_message_pool_per_speaker: int = 5
    points_message_daily_cap: int = 20
    points_message_interval_seconds: int = 60
    points_spam_threshold: int = 5
    points_discount_enabled: bool = False
    points_discount_active: bool = False
    points_discount_scheduled: bool = False
    points_discount_rate: float = 0.8
    points_discount_label: str = "8折"
    points_discount_start_at: str = "0"
    points_discount_end_at: str = "0"
    points_discount_apply_register: bool = True
    points_discount_apply_renew: bool = True
    points_discount_apply_generate_code: bool = False
    points_discount_apply_request: bool = False
    points_discount_apply_rename: bool = False
    points_discount_apply_traffic_pack: bool = False
    points_discount_pin_announcement: bool = False
    points_discount_pin_notify: bool = True
    command_filter_mode: CommandFilterMode = "off"
    command_blacklist: str = ""
    command_whitelist: str = ""
    unscored_messages: str = ""
    blocked_messages: str = ""
    blocked_keywords: str = ""
    blocked_usernames: str = ""
    blocked_username_words: str = ""
    verification_timeout_minutes: int = 5
    verification_max_failures: int = 3
    newcomer_wait_days: int = 0
    # 没有启用真人验证时为空；密钥不会返回
    turnstile_site_key: str = ""
    join_welcome_enabled: bool = True
    join_welcome_text: str = ""
    welcome_message_keep_minutes: int = 5
    join_mute_minutes: int = 0
    join_notice_enabled: bool = False
    join_notice_text: str = ""
    join_notice_url: str = ""
    join_notice_seconds: int = 15
    join_notice_question: str = ""
    join_notice_answer: str = ""
    join_notice_wrong_answers: str = ""
    subtitle_formats: list[SubtitleFormat] = []
    subtitle_daily_uploads: int = 20
    subtitle_daily_mb: int = 200
    giveaways: GiveawayConfigDto
    blind_box: BlindBoxConfigDto
    account_delete_grace_days: int = 7
    account_renew_advance_days: int = 7
    request_expire_days: int = 7
    schedule_ban_expired: str = "15 0 * * *"
    schedule_delete_banned: str = "30 0 * * *"
    schedule_cleanup_inactive: str = "0 1 * * *"
    schedule_settle_scores: str = "0 23 * * *"
    schedule_watch_time_leaderboard_weekday: int = 0
    schedule_watch_time_leaderboard_time: str = "10:00"
    schedule_cleanup_cache: str = "0 3 * * *"
    schedule_backup_db: str = "0 4 * * *"
    schedule_request_expire_hours: int = 1
    schedule_nsfw_retry_minutes: int = 10
    db_backup_retention_days: int = 7
    enable_leaderboards: bool = True
    enable_watch_time_leaderboard: bool = False
    enable_watch_time: bool = True
    watch_time_daily_cap_seconds: int = 43200
    watch_time_heartbeat_interval_seconds: int = 30
    watch_time_disconnect_grace_seconds: int = 45
    enable_traffic: bool = False
    traffic_udp_host: str = "0.0.0.0"
    traffic_udp_port: int = 5140
    traffic_flush_interval_seconds: int = 10
    enable_chat_drop_games: bool = False
    chat_drop_games_status: ChatDropGamesStatusDto | None = None


CrontabText = Annotated[str, Field(max_length=200)]


class CrontabPreviewResponse(BaseModel):
    """crontab 表达式的预览；``next_runs`` 为 ``timezone`` 时区的当地时间"""

    expression: str
    timezone: str
    next_runs: list[str]


class OpsConfigUpdateDto(BaseModel):
    """定时任务调度与运维策略配置更新请求"""

    schedule_ban_expired: CrontabText
    schedule_delete_banned: CrontabText
    schedule_cleanup_inactive: CrontabText
    schedule_settle_scores: CrontabText
    schedule_cleanup_cache: CrontabText
    schedule_backup_db: CrontabText
    schedule_request_expire_hours: int = 1
    schedule_nsfw_retry_minutes: int = 10
    db_backup_retention_days: int = 7


class PointsConfigUpdateDto(BaseModel):
    """积分、签到与续费定价规则配置更新请求"""

    points_renew_mode: str = "median"
    points_renew_fixed: int = 100
    points_renew_min: int = 100
    points_renew_max: int = 1000
    points_checkin_min: int = 1
    points_checkin_max: int = 3
    points_checkin_consecutive_bonus: int = 2
    points_checkin_lucky_interval: int = 7
    points_message_mode: ChatPointsMode = "count"
    points_message_pool: int = 100
    points_message_pool_per_speaker: int = 5
    points_message_daily_cap: int = 20
    points_message_interval_seconds: int = 60
    points_spam_threshold: int = 5
    points_discount_enabled: bool = False
    points_discount_rate: FiniteFloat = 0.8
    points_discount_start_at: str = "0"
    points_discount_end_at: str = "0"
    points_discount_apply_register: bool = True
    points_discount_apply_renew: bool = True
    points_discount_apply_generate_code: bool = False
    points_discount_apply_request: bool = False
    points_discount_apply_rename: bool = False
    points_discount_apply_traffic_pack: bool = False
    points_discount_pin_announcement: bool = False
    points_discount_pin_notify: bool = True


class PolicyConfigUpdateDto(BaseModel):
    """验证超时与账号/求片宽限期配置更新请求"""

    verification_timeout_minutes: int = 5
    verification_max_failures: int = 3
    newcomer_wait_days: int = Field(default=0, ge=0, le=365)
    account_delete_grace_days: int = 7
    account_renew_advance_days: int = 7
    request_expire_days: int = 7


class HumanCheckConfigUpdateDto(BaseModel):
    """启用真人验证的请求；两个密钥都留空表示停用"""

    turnstile_site_key: str = ""
    turnstile_secret_key: str = ""
    # 用所填的站点密钥刚完成的一次验证，证明设置可用
    token: HumanCheckToken = ""


class JoinWelcomeConfigUpdateDto(BaseModel):
    """欢迎消息与新成员禁言的更新请求；时长以分钟计，0 分别表示一直保留与不禁言"""

    join_welcome_enabled: bool
    join_welcome_text: str
    welcome_message_keep_minutes: int
    join_mute_minutes: int


class JoinNoticeConfigUpdateDto(BaseModel):
    """入群须知更新请求；错误答案每行一条"""

    join_notice_enabled: bool
    join_notice_text: str
    join_notice_url: str
    join_notice_seconds: int
    join_notice_question: str
    join_notice_answer: str
    join_notice_wrong_answers: str


class SubtitleConfigUpdateDto(BaseModel):
    """上传字幕的设置更新请求；每人每天的上限为 0 时表示不限"""

    subtitle_formats: list[SubtitleFormat] = Field(min_length=1)
    subtitle_daily_uploads: int = Field(ge=0, le=1000)
    subtitle_daily_mb: int = Field(ge=0, le=100000)


class JoinGuardDto(BaseModel):
    """申请入群时能否直接弹出小程序；两项都满足才会弹出"""

    is_allowed: bool
    is_assigned: bool


class JoinNoticeDto(BaseModel):
    """新成员需要阅读的入群须知"""

    text: str
    url: str
    # 还需要阅读的秒数，由服务器计时
    wait_seconds: int
    question: str
    options: list[str]


class JoinCaptchaDto(BaseModel):
    """入群验证码"""

    # 图片的 data URL
    image: str
    options: list[str]


class JoinHumanCheckDto(BaseModel):
    """以真人验证代替图片验证码时，页面组件使用的站点密钥"""

    site_key: str


class JoinPageDto(BaseModel):
    """入群验证页面当前应显示的步骤"""

    # none 表示没有待完成的验证
    step: Literal["none", "notice", "captcha"]
    chat_title: str = ""
    timeout_minutes: int = 0
    is_join_request: bool = False
    # 未能进入下一步的原因
    message: str = ""
    notice: JoinNoticeDto | None = None
    captcha: JoinCaptchaDto | None = None
    human_check: JoinHumanCheckDto | None = None
    # 已请管理员处理，正在等待
    is_help_requested: bool = False


class JoinNoticeConfirmDto(BaseModel):
    """确认已读完入群须知"""

    answer: str = ""
    is_link_opened: bool = False


class JoinCaptchaAnswerDto(BaseModel):
    """入群验证码的作答"""

    answer: str


class JoinHumanCheckAnswerDto(BaseModel):
    """完成真人验证后取得的令牌"""

    token: HumanCheckToken


class JoinResultDto(BaseModel):
    """入群验证的最终结果"""

    success: bool
    message: str


class GroupFilterConfigUpdateDto(BaseModel):
    """主群指令与消息名单更新请求；指令以空白或逗号分隔，消息每行一条"""

    command_filter_mode: CommandFilterMode
    command_blacklist: str
    command_whitelist: str
    unscored_messages: str
    blocked_messages: str
    blocked_keywords: str


class UsernameConfigUpdateDto(BaseModel):
    """媒体账号禁用用户名更新请求；以空白、逗号或顿号分隔"""

    blocked_usernames: str
    blocked_username_words: str


class WatchTimeConfigUpdateDto(BaseModel):
    """播放时长统计与 Emby 心跳参数更新请求"""

    daily_cap_seconds: int = 43200
    heartbeat_interval_seconds: int = 30
    disconnect_grace_seconds: int = 45


class LeaderboardConfigUpdateDto(BaseModel):
    """观看时长榜发布时间更新请求；星期从 0（周一）到 6（周日）"""

    schedule_watch_time_leaderboard_weekday: int = Field(ge=0, le=6)
    schedule_watch_time_leaderboard_time: str


class TrafficConfigUpdateDto(BaseModel):
    """Nginx 流量 UDP 监听与内存聚合刷盘参数更新请求"""

    udp_host: str = "0.0.0.0"
    udp_port: int = 5140
    flush_interval_seconds: int = 10


class MkvConfigUpdateDto(BaseModel):
    """MKV 排除关键词配置更新请求"""

    mkv_exclude_keywords: str


class LlmConfigUpdateDto(BaseModel):
    """LLM 翻译参数配置更新请求"""

    ai_api_key: str = ""
    ai_base_url: str = "https://api.openai.com/v1"
    ai_model: str = "gpt-4o-mini"
    ai_temperature: FiniteFloat = 1.3
    ai_rpm: int | None = 60
    ai_rpd: int | None = None
    ai_tpm: int | None = None
    ai_concurrency: int = 1


class MetadataConfigUpdateDto(BaseModel):
    """TMDB / TVDB 元数据 API Key 更新请求"""

    tmdb_api_key: str = ""
    tvdb_api_key: str = ""


class ToggleResponse(BaseModel):
    """通用的开关操作响应"""

    success: bool
    key: str | None = None  # 前端请求的 key
    db_key: str | None = None  # 数据库真实的 key
    new_state: bool | None = None
    message: str | None = None
    dm_delivered: bool | None = None
    one_time_result: str | None = None
    needs_media_name: bool = False  # 兑换的是注册码，需要先填写用户名


# --- Admin & Topic Models (管理员与话题) ---


class AdminDto(BaseModel):
    """管理员信息"""

    id: int
    name: str
    username: str | None = None
    is_bot_admin: bool
    is_creator: bool = False
    is_group_admin: bool = True


# --- Request Models (求片相关) ---


class RequestLibraryDto(BaseModel):
    """可求片的媒体库"""

    name: str
    type: str  # sonarr / radarr


class OpenRequestDto(BaseModel):
    """搜索结果中已有人求且尚未入库的求片"""

    id: int
    is_approved: bool
    # 申请人与跟随者的总人数
    wanted_count: int
    is_own: bool
    is_following: bool


class MyRequestDto(BaseModel):
    """本人提交或跟随的求片"""

    id: int
    library_name: str
    media_type: str
    media_id: int
    title: str
    reserved_cost: int
    is_free: bool
    cost_label: str
    status: str
    fail_reason: str | None
    # 点了“我也想看”，而不是申请人
    is_follower: bool
    wanted_count: int
    created_at: datetime
    completed_at: datetime | None


class MyRequestsResponse(BaseModel):
    """我的求片列表"""

    items: list[MyRequestDto]


class MediaItemDto(BaseModel):
    """搜索结果单项"""

    media_id: int
    title: str
    year: int | str
    poster: str | None = None
    overview: str | None = None
    status: str = "new"  # new, existing, processing
    request: OpenRequestDto | None = None


class RequestSubmitDto(BaseModel):
    """提交求片请求"""

    library_name: str
    media_id: int


# --- Member Service Models (成员服务) ---


class ScoreRecordDto(BaseModel):
    """一条积分明细"""

    id: int
    delta: int
    balance: int
    reason: ScoreReason
    detail: str
    created_at: datetime


class ScoreRecordsResponse(BaseModel):
    """按时间倒序的积分明细"""

    items: list[ScoreRecordDto]
    has_more: bool


type MediaIssueKind = Literal[
    "subtitle", "av_sync", "video", "audio", "missing", "other"
]
type MediaIssueStatus = Literal["open", "resolved", "declined"]


class MediaIssueCreateDto(BaseModel):
    """提交片源报错"""

    model_config = ConfigDict(str_strip_whitespace=True)

    server_id: int
    kind: MediaIssueKind
    title: str = Field(min_length=1, max_length=200)
    detail: str = Field(default="", max_length=500)


class MediaIssueHandleDto(BaseModel):
    """管理员处理片源报错"""

    model_config = ConfigDict(str_strip_whitespace=True)

    status: Literal["resolved", "declined"]
    reply: str = Field(default="", max_length=300)


class MediaIssueDto(BaseModel):
    """片源报错"""

    id: int
    server_name: str
    kind: MediaIssueKind
    title: str
    detail: str
    status: MediaIssueStatus
    reply: str
    created_at: datetime
    handled_at: datetime | None


class AdminMediaIssueDto(MediaIssueDto):
    """管理员视角的片源报错"""

    user_id: int
    user_name: str
    handler_name: str | None


class AnnouncementDto(BaseModel):
    """当前公告"""

    text: str
    published_at: datetime
    # 到时自动隐藏；为空则一直显示到管理员结束公告
    ends_at: datetime | None


class AnnouncementPublishDto(BaseModel):
    """发布公告"""

    model_config = ConfigDict(str_strip_whitespace=True)

    text: str = Field(min_length=1, max_length=500)
    ends_at: AwareDatetime | None = None
    notify_group: bool = False


class ServerStatusDto(BaseModel):
    """媒体服务器在线状态"""

    id: int
    name: str
    is_online: bool


class ServiceStatusDto(BaseModel):
    """成员可见的服务状态"""

    servers: list[ServerStatusDto]
    announcement: AnnouncementDto | None


class MediaDeviceDto(BaseModel):
    """登录了某个媒体账号的设备"""

    session_id: str
    device_name: str
    client: str
    ip: str
    last_active_at: datetime | None
    now_playing: str | None
    is_paused: bool


type AccountState = Literal[
    "active", "admin_suspended", "expired", "traffic_suspended", "security_locked"
]


class UserLookupAccountDto(BaseModel):
    """用户查询结果中的媒体账号"""

    server_id: int
    server_name: str
    server_type: str
    media_name: str
    state: AccountState


class UserLookupItemDto(BaseModel):
    """用户查询结果中的一位用户"""

    user_id: int
    name: str
    accounts: list[UserLookupAccountDto]


class UserLookupResponse(BaseModel):
    """一页用户查询结果"""

    items: list[UserLookupItemDto]
    has_more: bool


class OverviewServerDto(ServerStatusDto):
    """运营概览中的媒体服务器"""

    server_type: str
    account_count: int
    cycle_traffic_bytes: int


class ExpiringAccountDto(BaseModel):
    """即将到期的账号"""

    user_id: int
    media_name: str
    server_name: str
    expires_at: datetime
    auto_renew: bool


class PendingRequestDto(BaseModel):
    """待审核的求片"""

    id: int
    title: str
    library_name: str
    wanted_count: int
    created_at: datetime


class AccountCountsDto(BaseModel):
    """按状态统计的媒体账号；同一账号只计入一种状态"""

    total: int
    active: int
    expired: int
    traffic_suspended: int
    security_locked: int
    admin_suspended: int


class OverviewDto(BaseModel):
    """管理员运营概览"""

    accounts: AccountCountsDto
    expiring_count: int
    expiring: list[ExpiringAccountDto]
    pending_request_count: int
    pending_requests: list[PendingRequestDto]
    open_issue_count: int
    servers: list[OverviewServerDto]


# --- User Models (用户相关) ---


class MediaAdminAccountDto(BaseModel):
    """媒体服务器上的管理员账号及其 Telegram 绑定情况"""

    media_id: str
    media_name: str
    owner_id: int | None = None
    is_admin_bound: bool = False


class MediaAdminBindDto(BaseModel):
    """绑定媒体服务器管理员账号请求体"""

    media_id: str = Field(min_length=1, max_length=128)


class SecurityLockStatusDto(BaseModel):
    """媒体账号安全锁定概况"""

    total: int
    locked: int
    pending: int


# 长度上限只用于拒绝异常内容，具体规则由业务校验并说明原因
type MediaNameInput = Annotated[str, Field(max_length=200)]


class MediaNameUpdateDto(BaseModel):
    """修改媒体账号用户名的请求体"""

    media_name: MediaNameInput


class SignupDto(BaseModel):
    """注册媒体账号的请求体"""

    media_name: MediaNameInput = ""
    verification_input: Annotated[str, Field(max_length=2000)] = ""
    human_check_token: HumanCheckToken = ""


class RedeemCodeDto(BaseModel):
    """使用激活码的请求体；兑换注册码时须附带用户名"""

    code: Annotated[str, Field(min_length=1, max_length=64)]
    media_name: MediaNameInput = ""


class AutoRenewToggleDto(BaseModel):
    """媒体账号自动续期开关切换请求体"""

    enabled: bool | None = None


# 账号在媒体服务器上被停用的原因：多次输错密码被锁定，或在服务器后台手动停用
type ServerBlock = Literal["login_locked", "disabled"]


class ServerBlockDto(BaseModel):
    """在媒体服务器上被停用的账号"""

    server_id: int
    reason: ServerBlock


class MediaAccountDto(BaseModel):
    """媒体账户信息"""

    server_id: int
    media_name: str
    server_name: str
    server_type: str
    server_url: str
    status_text: str
    expires_at: datetime
    is_banned: bool
    is_security_locked: bool = False
    is_admin_suspended: bool = False
    # 本地状态正常但在媒体服务器上被停用的原因，仅管理员查看用户卡片时检查
    server_block: ServerBlock | None = None
    is_admin_bound: bool = False
    allow_subtitle_upload: bool = True
    allow_request: bool = True
    request_open: bool = False
    request_points_mode: str = "fixed"
    request_points_cost: int = 0
    base_request_points_cost: int = 0
    rename_open: bool = True
    rename_points_cost: int = 0
    base_rename_points_cost: int = 0
    free_rename: bool = False  # 本次改名使用安全锁定后的免费机会
    tos: str | None = None
    allow_nfo: bool = True
    enable_watch_time: bool = True
    cycle_watch_time_seconds: int = 0
    total_watch_time_seconds: int = 0
    anchor_day: int | None = None
    next_reset_at: datetime | None = None
    auto_renew: bool = False
    auto_renew_open: bool = False
    enable_watch_time_renewal: bool = False
    watch_time_renewal_threshold_seconds: int = 0
    watch_time_renewal_open: bool = False
    watch_time_renewal_eligible: bool = False
    watch_time_renewal_status_text: str = "当前服务器未开放保活续期"
    watch_time_progress_percent: float | None = None
    enable_traffic: bool = False
    traffic_limited: bool = False
    cycle_traffic_bytes: int = 0
    traffic_pack_bytes: int = 0
    total_traffic_bytes: int = 0
    server_traffic_quota_bytes: int = 0
    cycle_traffic_adjustment_bytes: int = 0
    traffic_quota_bytes: int = 0
    traffic_remaining_bytes: int | None = None
    traffic_total_remaining_bytes: int | None = None
    is_traffic_suspended: bool = False
    enable_traffic_auto_suspend: bool = False
    allow_traffic_pack: bool = False
    traffic_pack_open: bool = False
    traffic_pack_points_mode: str = "fixed"
    traffic_pack_cost_score: int = DEFAULT_TRAFFIC_PACK_COST_SCORE
    base_traffic_pack_cost_score: int = DEFAULT_TRAFFIC_PACK_COST_SCORE
    traffic_pack_size_gib: float = DEFAULT_TRAFFIC_PACK_SIZE_GIB
    traffic_pack_unit_bytes: int = DEFAULT_TRAFFIC_PACK_UNIT_BYTES
    can_points_renew: bool = True
    can_generate_code: bool = True


class AvailableServerDto(BaseModel):
    """可注册的服务器信息（用户尚未注册的）"""

    server_id: int
    server_name: str
    server_type: str
    server_url: str
    registration_mode: str
    can_register: bool = False
    reason: str = ""
    status_label: str = ""
    tos: str | None = None
    has_external_verification: bool = False
    # 注册前需要完成真人验证时，页面组件使用的站点密钥
    human_check_site_key: str = ""
    requires_points: bool = False
    points_cost: int = 0
    base_points_cost: int = 0


class PointsDiscountInfoDto(BaseModel):
    """前端展示用的全局积分限时折扣摘要"""

    active: bool = False
    scheduled: bool = False
    rate: float = 1.0
    label: str = ""
    start_at: str | None = None
    end_at: str | None = None
    apply_register: bool = True
    apply_renew: bool = True
    apply_generate_code: bool = False
    apply_request: bool = False
    apply_rename: bool = False
    apply_traffic_pack: bool = False


LeaderboardBoard = Literal["points", "watch_time", "checkin", "games"]
# 总计、本周、本月、当前连续
LeaderboardPeriod = Literal["total", "week", "month", "streak"]


class LeaderboardEntryDto(BaseModel):
    """榜单条目；数值的单位由榜单决定（积分、秒、天或次）"""

    rank: int
    name: str
    value: int
    is_me: bool = False


class LeaderboardDto(BaseModel):
    """小程序榜单"""

    entries: list[LeaderboardEntryDto]
    my_rank: int | None = None  # 未上榜时为空
    my_value: int = 0
    participant_count: int
    start_date: date | None = None  # 本周或本月的第一天


class UserInfoDto(BaseModel):
    """用户信息聚合"""

    id: int
    username: str | None = None
    full_name: str | None = None
    score: int
    checkin_count: int
    consecutive_checkin_count: int = 0
    warning_count: int
    renew_score: int
    base_renew_score: int = 0
    register_score: int = 0
    generate_code_score: int = 0
    points_discount: PointsDiscountInfoDto = Field(
        default_factory=PointsDiscountInfoDto
    )
    is_admin: bool = False
    is_group_member: bool = False
    cycle_watch_time_seconds: int = 0
    total_watch_time_seconds: int = 0
    enable_points: bool = True
    enable_points_checkin: bool = True
    enable_points_chat: bool = True
    enable_points_register: bool = True
    enable_points_renew: bool = True
    enable_points_request: bool = True
    enable_points_rename: bool = True
    enable_points_generate_code: bool = True
    enable_points_traffic_pack: bool = True
    enable_points_spam: bool = True
    enable_points_warn: bool = True
    enable_watch_time: bool = True
    enable_traffic: bool = False
    unread_notification_count: int = 0
    has_unread_mandatory_notification: bool = False
    media_accounts: list[MediaAccountDto]
    available_servers: list[AvailableServerDto] = []
    leaderboards: list[LeaderboardBoard] = []
    show_red_packets: bool = False
    show_lotteries: bool = False
    show_blind_boxes: bool = False


class TrafficPackRedeemDto(BaseModel):
    """Mini App 积分兑换流量包请求体"""

    quantity: int = Field(default=1, ge=1, le=100)


class TrafficPackRedeemResponse(BaseModel):
    """Mini App 积分兑换流量包响应"""

    success: bool
    message: str
    added_bytes: int = 0
    cost_score: int = 0
    remaining_score: int | None = None
    traffic_pack_bytes: int = 0
    is_traffic_suspended: bool = False
    unsuspended: bool = False


class ChangeScoreDto(BaseModel):
    """修改积分请求"""

    score_change: int


class AdminTrafficAdjustDto(BaseModel):
    """管理员单账号当期流量临时调额与当期已用清零请求"""

    delta_gib: float = 0.0
    reset_cycle_usage: bool = False

    @field_validator("delta_gib")
    @classmethod
    def _validate_delta_finite(cls, value: float) -> float:
        """校验调额增减量必须为有限数值。"""
        if not math.isfinite(value):
            raise ValueError("调额 GiB 数值必须为有限实数")
        return value

    @model_validator(mode="after")
    def _validate_non_noop(self) -> AdminTrafficAdjustDto:
        """防止既不清零当期已用流量、折算字节增减又为 0 的空提交。"""
        if not self.reset_cycle_usage and round(self.delta_gib * BYTES_PER_GIB) == 0:
            raise ValueError("请指定非零的临时调额 GiB 或勾选清零当期已用流量")
        return self


class AdminAccountStatusDto(BaseModel):
    """管理员停用、恢复或解锁媒体账号的请求"""

    action: Literal["suspend", "restore", "unlock"]
    reason: str = Field(default="", max_length=200)
    # 仅恢复已过期的账号时使用
    extend_days: int | None = Field(default=None, ge=1, le=3650)


class AdminActionResponse(BaseModel):
    """管理员操作响应"""

    success: bool
    message: str
    effective_quota_bytes: int | None = None
    cycle_traffic_bytes: int | None = None
    cycle_traffic_adjustment_bytes: int | None = None
    traffic_remaining_bytes: int | None = None
    traffic_total_remaining_bytes: int | None = None
    is_traffic_suspended: bool | None = None
    unsuspended: bool = False


class DefaultUserPolicySyncResponse(BaseModel):
    """管理员将单服默认 UserPolicy 同步至存量媒体账号的响应"""

    success: bool
    message: str
    total_count: int = 0
    synced_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0


# --- Notification Routing, Inbox, Preferences & Ops Logs ---


def _validate_route_target_params(
    *,
    scope_type: NotificationRouteScope,
    server_id: int | None,
    category: NotificationRouteCategory,
    target_type: NotificationTargetType,
    target_chat_id: int | None,
    target_topic_id: int | None,
) -> tuple[int | None, int | None]:
    """统一校验纯 Telegram 通知路由目标参数合法性并返回规范化后的 (chat_id, topic_id)。"""
    if scope_type == NotificationRouteScope.GLOBAL:
        if server_id is not None:
            raise ValueError("全局路由规则不允许指定 server_id")
        if category not in GLOBAL_ROUTE_CATEGORIES:
            raise ValueError(
                f"类别 {category.value} 不设全局总开关，请在对应服务器「通知」页签独立配置"
            )
    if scope_type == NotificationRouteScope.SERVER:
        if server_id is None or server_id <= 0:
            raise ValueError("单服通知路由规则必须提供有效的 server_id")
        if category not in SERVER_ROUTE_CATEGORIES:
            raise ValueError(f"类别 {category.value} 仅支持全局路由配置")

    if target_type == NotificationTargetType.DISABLED:
        return None, None
    if target_type == NotificationTargetType.MAIN_CHAT:
        return None, None
    if target_type == NotificationTargetType.FORUM_TOPIC:
        if target_topic_id is None or target_topic_id <= 0:
            raise ValueError("话题路由 (forum_topic) 必须提供正整数 target_topic_id")
        if target_chat_id is not None and target_chat_id >= 0:
            raise ValueError(
                "指定话题所在群组时，target_chat_id 必须为负数群组 ID（留空表示使用主群）"
            )
        return target_chat_id, int(target_topic_id)
    if target_type == NotificationTargetType.CHAT_OR_CHANNEL:
        if target_chat_id is None or target_chat_id >= 0:
            raise ValueError(
                "独立群组/频道路由 (chat_or_channel) 必须提供负数 target_chat_id (< 0)"
            )
        return int(target_chat_id), None
    if target_type == NotificationTargetType.ADMIN_DM_GROUP:
        if category not in ADMIN_DM_ALLOWED_CATEGORIES:
            raise ValueError(
                "admin_dm_group 仅适用于求片审核、运维告警、账号审计与群组治理审计路由类别"
            )
        return None, None
    raise ValueError(f"不支持的目标类型: {target_type}")


def _normalize_route_admin_ids(
    target_type: NotificationTargetType, escalate_admin_dm: bool, admin_ids: list[int]
) -> list[int]:
    """去重并排序指定的管理员；路由不涉及管理员私聊时清空。"""
    if target_type != NotificationTargetType.ADMIN_DM_GROUP and not escalate_admin_dm:
        return []
    return sorted(set(admin_ids))


class OptionalEventOptionDto(BaseModel):
    """路由类别下默认关闭的可选事件描述"""

    event: str
    label: str
    severity: str
    server_types: list[str] = Field(default_factory=list)


class RouteCategoryLabelOverrideDto(BaseModel):
    """按服务器类型定制的路由类别展示标题与说明"""

    label: str
    description: str


class RouteCategoryMetaDto(BaseModel):
    """通知路由类别元数据描述"""

    category: str
    label: str
    description: str
    allowed_target_types: list[str]
    supports_escalate_admin_dm: bool = False
    inherits_global: bool = False
    optional_events: list[OptionalEventOptionDto] = Field(default_factory=list)
    server_type_labels: dict[str, RouteCategoryLabelOverrideDto] = Field(
        default_factory=dict
    )


class NotificationRouteDto(BaseModel):
    """单条通知路由规则 DTO"""

    id: int | None = None
    scope_type: Literal["global", "server"]
    server_id: int | None = None
    category: str
    target_type: str
    target_chat_id: int | None = None
    target_topic_id: int | None = None
    escalate_admin_dm: bool = False
    # 管理员私聊的指定接收人；为空表示全部管理员
    admin_ids: list[int] = Field(default_factory=list)
    enabled_events: list[str] = Field(default_factory=list)
    updated_at: datetime | None = None


class NotificationRouteUpsertDto(BaseModel):
    """新增或更新全局/单服通知路由规则请求体"""

    model_config = ConfigDict(extra="forbid")

    scope_type: NotificationRouteScope
    server_id: int | None = None
    category: NotificationRouteCategory
    target_type: NotificationTargetType
    target_chat_id: int | None = None
    target_topic_id: int | None = None
    escalate_admin_dm: bool = False
    admin_ids: list[PositiveInt] = Field(default_factory=list, max_length=100)
    enabled_events: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_route(self) -> NotificationRouteUpsertDto:
        """校验目标组合、可选事件白名单及高危抄送作用域约束。"""
        chat_id, topic_id = _validate_route_target_params(
            scope_type=self.scope_type,
            server_id=self.server_id,
            category=self.category,
            target_type=self.target_type,
            target_chat_id=self.target_chat_id,
            target_topic_id=self.target_topic_id,
        )
        self.target_chat_id = chat_id
        self.target_topic_id = topic_id

        allowed_events = {
            ev.value for ev in get_optional_events_for_category(self.category)
        }
        cleaned_events: list[str] = []
        seen: set[str] = set()
        for raw_event in self.enabled_events:
            ev_name = str(raw_event).strip()
            if not ev_name:
                continue
            if ev_name not in allowed_events:
                raise ValueError(
                    f"类别 {self.category.value} 不支持可选事件: {ev_name}"
                )
            if ev_name not in seen:
                seen.add(ev_name)
                cleaned_events.append(ev_name)
        self.enabled_events = sorted(cleaned_events)

        if self.category != NotificationRouteCategory.OPS_ALERT:
            self.escalate_admin_dm = False
        self.admin_ids = _normalize_route_admin_ids(
            self.target_type, self.escalate_admin_dm, self.admin_ids
        )
        return self


class ServerCategoryRouteStateDto(BaseModel):
    """单台服务器在指定类别下的有效解析态与来源详情"""

    category: str
    source: Literal["server_override", "global", "legacy_topic", "default_disabled"]
    is_override: bool
    effective: NotificationRouteDto
    override: NotificationRouteDto | None = None
    legacy_topic_id: int | None = None


class ServerRouteOverviewDto(BaseModel):
    """单台服务器的通知路由总览"""

    server_id: int
    server_name: str
    server_type: str
    notify_topic_id: int | None = None
    request_notify_topic_id: int | None = None
    categories: dict[str, ServerCategoryRouteStateDto]


class RouteAdminDto(BaseModel):
    """可指定为管理员私聊接收人的管理员"""

    id: int
    name: str


class NotificationRoutesResponse(BaseModel):
    """管理后台通知路由矩阵全量响应"""

    global_routes: list[NotificationRouteDto]
    server_routes: list[NotificationRouteDto]
    servers: list[ServerRouteOverviewDto]
    categories: list[RouteCategoryMetaDto]
    server_categories: list[RouteCategoryMetaDto] = Field(default_factory=list)
    optional_events: dict[str, list[OptionalEventOptionDto]]
    admins: list[RouteAdminDto]
    telegram_chat_id_configured: bool
    telegram_chat_id: int | None = None


class NotificationRouteMutationResponse(BaseModel):
    """通知路由保存响应"""

    success: bool
    message: str
    route: NotificationRouteDto


class NotificationRouteDeleteResponse(BaseModel):
    """删除单服覆盖路由响应"""

    success: bool
    deleted: bool
    message: str


class NotificationRouteTestRequest(BaseModel):
    """触发 SYSTEM_TEST 通路实测请求体（支持测试已保存或候选路由参数）"""

    model_config = ConfigDict(extra="forbid")

    category: NotificationRouteCategory
    server_id: int | None = None
    target_type: NotificationTargetType | None = None
    target_chat_id: int | None = None
    target_topic_id: int | None = None
    escalate_admin_dm: bool = False
    admin_ids: list[PositiveInt] = Field(default_factory=list, max_length=100)
    message: str = Field(
        default="这是一条系统通知通路测试消息。",
        max_length=500,
    )

    @model_validator(mode="after")
    def _validate_candidate_target(self) -> NotificationRouteTestRequest:
        """校验测试路由的作用域约束，并在传入候选目标参数时复用路由目标规则严格校验。"""
        if self.server_id is not None and self.server_id <= 0:
            raise ValueError("server_id 必须为正整数")
        if self.server_id is None and self.category not in GLOBAL_ROUTE_CATEGORIES:
            raise ValueError(
                f"类别 {self.category.value} 不设全局总开关，测试时请指定 server_id"
            )
        if self.server_id is not None and self.category not in SERVER_ROUTE_CATEGORIES:
            raise ValueError(f"类别 {self.category.value} 仅支持全局路由测试")
        if self.target_type is not None:
            scope_type = (
                NotificationRouteScope.SERVER
                if self.server_id is not None
                else NotificationRouteScope.GLOBAL
            )
            chat_id, topic_id = _validate_route_target_params(
                scope_type=scope_type,
                server_id=self.server_id,
                category=self.category,
                target_type=self.target_type,
                target_chat_id=self.target_chat_id,
                target_topic_id=self.target_topic_id,
            )
            self.target_chat_id = chat_id
            self.target_topic_id = topic_id
        if self.category != NotificationRouteCategory.OPS_ALERT:
            self.escalate_admin_dm = False
        self.admin_ids = (
            _normalize_route_admin_ids(
                self.target_type, self.escalate_admin_dm, self.admin_ids
            )
            if self.target_type is not None
            else []
        )
        return self


class NotificationRouteTestResponse(BaseModel):
    """SYSTEM_TEST 通路实测响应"""

    success: bool
    message: str
    delivered_targets: list[str] = Field(default_factory=list)
    error: str | None = None


class OpsAlertLogDto(BaseModel):
    """近 30 天系统运维告警日志条目 DTO"""

    id: int
    source_key: str
    server_id: int | None = None
    server_name: str | None = None
    event_type: str
    severity: str
    title: str
    body_text: str
    delivered_targets: list[str] = Field(default_factory=list)
    delivery_status: str
    error_message: str | None = None
    created_at: datetime


class OpsAlertLogsPageResponse(BaseModel):
    """分页运维告警日志响应"""

    items: list[OpsAlertLogDto]
    total: int
    limit: int
    offset: int


class NotificationInboxItemDto(BaseModel):
    """Mini App 站内兜底收件箱单条通知 DTO"""

    id: int
    server_id: int | None = None
    server_name: str | None = None
    event_type: str
    category: str
    severity: str
    title: str
    body_text: str
    action_url: str | None = None
    is_mandatory: bool = False
    is_read: bool = False
    delivery_error: str | None = None
    created_at: datetime
    read_at: datetime | None = None


class UserNotificationPreferencesDto(BaseModel):
    """用户 5 项可选提醒偏好开关视图"""

    allow_watch_time_milestone: bool = True
    allow_pre_expiry_reminder: bool = True
    allow_traffic_80_alert: bool = True
    allow_cycle_reset: bool = False
    allow_self_action_receipt: bool = True


class UserNotificationPreferencesUpdateDto(BaseModel):
    """更新用户可选提醒偏好开关请求体（严禁未知字段或篡改必达开关）"""

    model_config = ConfigDict(extra="forbid")

    allow_watch_time_milestone: bool | None = None
    allow_pre_expiry_reminder: bool | None = None
    allow_traffic_80_alert: bool | None = None
    allow_cycle_reset: bool | None = None
    allow_self_action_receipt: bool | None = None


class UserNotificationPreferencesResponse(BaseModel):
    """读写用户通知偏好响应"""

    success: bool = True
    allow_watch_time_milestone: bool
    allow_pre_expiry_reminder: bool
    allow_traffic_80_alert: bool
    allow_cycle_reset: bool
    allow_self_action_receipt: bool
    mandatory_notice_locked: bool = True


class MiniAppNotificationsResponse(BaseModel):
    """Mini App 通知中心聚合响应（近 30 天兜底收件箱、偏好与管理员运维日志）"""

    items: list[NotificationInboxItemDto]
    unread_count: int
    has_unread_mandatory: bool
    preferences: UserNotificationPreferencesDto
    is_admin: bool = False


class NotificationMarkReadDto(BaseModel):
    """Mini App 标记站内收件箱已读请求体"""

    model_config = ConfigDict(extra="forbid")

    item_id: int | None = None
    mark_all: bool = False

    @model_validator(mode="after")
    def _validate_target(self) -> NotificationMarkReadDto:
        """必须指定正整数 item_id 或 mark_all=True，防止无意义空请求。"""
        if self.mark_all:
            return self
        if self.item_id is None or self.item_id <= 0:
            raise ValueError("请指定有效的 item_id 或设置 mark_all=true")
        return self


class NotificationMarkReadResponse(BaseModel):
    """标记站内收件箱已读响应"""

    success: bool
    marked_count: int
    unread_count: int
    has_unread_mandatory: bool


class ChatDropGamesStatusDto(BaseModel):
    """聊天掉落与限时小游戏实时有效可用态（综合 ADR-0004 与 WebApp 依赖）"""

    master_enabled: bool = False
    effective_available: bool = False
    unavailable_reason: str = ""
    has_any_reward: bool = False
    points_master_enabled: bool = True
    traffic_master_enabled: bool = False
    webapp_configured: bool = False
    playable_games: list[str] = Field(default_factory=list)


class ChatDropGamesConfigUpdateDto(BaseModel):
    """后台更新聊天掉落与限时小游戏全量配置请求体"""

    cooldown_minutes: int = Field(default=30, ge=0, le=1440)
    min_active_users: int = Field(default=2, ge=1, le=100)
    min_messages: int = Field(default=15, ge=1, le=5000)
    max_messages: int = Field(default=50, ge=1, le=5000)
    trigger_probability: float = Field(default=0.15, ge=0.01, le=1.0)
    daily_award_limit: int = Field(default=5, ge=1, le=100)
    allow_admin_participate: bool = True
    allowed_topic_ids: list[int] = Field(default_factory=list)
    card_follow_messages: int = Field(default=10, ge=0, le=200)

    chest_enabled: bool = True
    chest_weight: int = Field(default=30, ge=0, le=1000)
    chest_duration_seconds: int = Field(default=60, ge=15, le=1800)
    chest_slots: int = Field(default=5, ge=1, le=100)

    quiz_enabled: bool = True
    quiz_weight: int = Field(default=30, ge=0, le=1000)
    quiz_duration_seconds: int = Field(default=120, ge=30, le=1800)
    quiz_server_ids: list[int] = Field(default_factory=list)
    quiz_max_attempts: int = Field(default=5, ge=1, le=50)

    bomb_enabled: bool = True
    bomb_weight: int = Field(default=25, ge=0, le=1000)
    bomb_duration_seconds: int = Field(default=120, ge=20, le=1800)
    bomb_max_number: int = Field(default=100, ge=10, le=10000)
    bomb_participation_reward: bool = True

    sudoku_enabled: bool = True
    sudoku_weight: int = Field(default=15, ge=0, le=1000)
    sudoku_duration_seconds: int = Field(default=300, ge=60, le=3600)
    sudoku_difficulty: Literal["easy", "medium", "hard"] = "easy"
    sudoku_max_winners: int = Field(default=3, ge=1, le=20)
    sudoku_min_solve_seconds: int = Field(default=8, ge=1, le=300)

    boss_enabled: bool = True
    boss_weight: int = Field(default=25, ge=0, le=1000)
    boss_duration_seconds: int = Field(default=180, ge=30, le=1800)
    boss_players: int = Field(default=3, ge=1, le=100)
    boss_max_attacks: int = Field(default=10, ge=1, le=100)
    boss_attack_interval_seconds: int = Field(default=3, ge=1, le=60)

    riddle_enabled: bool = True
    riddle_weight: int = Field(default=25, ge=0, le=1000)
    riddle_duration_seconds: int = Field(default=120, ge=30, le=1800)
    riddle_max_attempts: int = Field(default=5, ge=1, le=50)

    order_enabled: bool = True
    order_weight: int = Field(default=15, ge=0, le=1000)
    order_duration_seconds: int = Field(default=180, ge=60, le=3600)
    order_count: int = Field(default=4, ge=3, le=6)
    order_max_attempts: int = Field(default=2, ge=1, le=10)
    order_max_winners: int = Field(default=3, ge=1, le=20)
    order_min_solve_seconds: int = Field(default=5, ge=1, le=60)

    memory_enabled: bool = True
    memory_weight: int = Field(default=15, ge=0, le=1000)
    memory_duration_seconds: int = Field(default=240, ge=60, le=3600)
    memory_pairs: int = Field(default=8, ge=4, le=12)
    memory_max_winners: int = Field(default=3, ge=1, le=20)

    reward_points_enabled: bool = True
    reward_points_weight: int = Field(default=60, ge=0, le=1000)
    reward_points_min: int = Field(default=5, ge=1, le=100000)
    reward_points_max: int = Field(default=15, ge=1, le=100000)

    reward_traffic_enabled: bool = True
    reward_traffic_weight: int = Field(default=20, ge=0, le=1000)
    reward_traffic_ratio: float = Field(default=0.2, ge=0.05, le=5.0)

    reward_code_signup_enabled: bool = False
    reward_code_signup_weight: int = Field(default=5, ge=0, le=1000)
    reward_code_renew_enabled: bool = False
    reward_code_renew_weight: int = Field(default=5, ge=0, le=1000)

    reward_extend_enabled: bool = True
    reward_extend_weight: int = Field(default=10, ge=0, le=1000)
    reward_extend_days: int = Field(default=1, ge=1, le=365)

    @model_validator(mode="after")
    def _validate_ranges(self) -> ChatDropGamesConfigUpdateDto:
        """校验消息区间、积分区间及话题/服务器 ID 正整数合法性。"""
        if self.max_messages < self.min_messages:
            raise ValueError("保底触发消息上限不能小于最小触发消息数")
        if self.reward_points_max < self.reward_points_min:
            raise ValueError("积分奖励最大值不能小于最小值")
        if any(tid <= 0 for tid in self.allowed_topic_ids):
            raise ValueError("允许话题 ID 必须为正整数")
        if any(sid <= 0 for sid in self.quiz_server_ids):
            raise ValueError("抽题服务器 ID 必须为正整数")
        return self


class ChatDropGamesConfigResponse(ChatDropGamesConfigUpdateDto):
    """后台查询聊天掉落与限时小游戏配置及有效态响应"""

    enable_chat_drop_games: bool = False
    status: ChatDropGamesStatusDto
