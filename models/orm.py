from datetime import date, datetime, timedelta
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    Float,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from core.crypto import EncryptedText, hash_token
from core.database import Base
from core.time_utils import EPOCH_UTC, UTCDateTime, local_today, to_local, utc_now


class ServerType(StrEnum):
    """服务类型枚举"""

    EMBY = "emby"
    JELLYFIN = "jellyfin"
    SONARR = "sonarr"
    RADARR = "radarr"
    QBITTORRENT = "qbittorrent"


MEDIA_SERVER_LABELS: dict[str, str] = {
    ServerType.EMBY: "Emby",
    ServerType.JELLYFIN: "Jellyfin",
}
MEDIA_SERVER_TYPES: frozenset[str] = frozenset(MEDIA_SERVER_LABELS)


class ScoreReason(StrEnum):
    """积分变动原因；退回的积分沿用扣除时的原因，变动量为正"""

    CHECKIN = "checkin"
    LUCKY_CHECKIN = "lucky_checkin"
    CHAT = "chat"
    GAME = "game"
    ADMIN = "admin"
    WARNING = "warning"
    REGISTER = "register"
    RENEW = "renew"
    GENERATE_CODE = "generate_code"
    TRAFFIC_PACK = "traffic_pack"
    REQUEST = "request"
    RENAME = "rename"
    RED_PACKET = "red_packet"
    RED_PACKET_SEND = "red_packet_send"
    LOTTERY = "lottery"
    BLIND_BOX = "blind_box"
    BLIND_BOX_PRIZE = "blind_box_prize"


class RegistrationMode(StrEnum):
    """注册模式枚举"""

    DEFAULT = "default"  # 仅邀请/积分
    OPEN = "open"  # 开放注册
    COUNT = "count"  # 限制名额
    TIME = "time"  # 限时开放
    CLOSE = "close"  # 完全关闭 (仅管理员添加)
    EXTERNAL = "external"  # 外部验证


class TelegramUser(Base):
    """Telegram用户模型"""

    __tablename__ = "telegram_users"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    is_admin: Mapped[bool] = mapped_column(server_default=text("false"), nullable=False)
    score: Mapped[int] = mapped_column(server_default=text("0"), nullable=False)
    checkin_count: Mapped[int] = mapped_column(
        server_default=text("0"), nullable=False
    )  # 累计签到
    consecutive_checkin_count: Mapped[int] = mapped_column(
        server_default=text("0"), nullable=False
    )  # 连续签到
    warning_count: Mapped[int] = mapped_column(server_default=text("0"), nullable=False)
    last_checkin: Mapped[datetime] = mapped_column(
        UTCDateTime, default=EPOCH_UTC, nullable=False
    )

    @property
    def current_consecutive_checkin_count(self) -> int:
        """获取当前有效连续签到天数（按配置业务时区的自然日判定）"""
        if not self.last_checkin:
            return 0
        today = local_today()
        if to_local(self.last_checkin).date() < (today - timedelta(days=1)):
            return 0
        return self.consecutive_checkin_count

    media_users: Mapped[list[MediaUser]] = relationship(
        back_populates="telegram_user", cascade="all, delete-orphan", lazy="selectin"
    )


class ServerInstance(Base):
    """服务器实例配置模型"""

    __tablename__ = "server_instances"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    server_type: Mapped[str] = mapped_column(String(32), nullable=True)
    # 程序访问服务器使用的地址，可以是内网地址
    url: Mapped[str] = mapped_column(String(255), nullable=True)
    # 展示给用户的地址；为空时与 url 相同
    public_url: Mapped[str | None] = mapped_column(String(255), nullable=True)
    api_key: Mapped[str] = mapped_column(EncryptedText, nullable=True)
    webhook_token: Mapped[str] = mapped_column(EncryptedText, nullable=False)
    # 由 webhook_token 自动计算，用于校验 Webhook 请求
    webhook_token_hash: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False
    )
    is_enabled: Mapped[bool] = mapped_column(
        Boolean, server_default=text("true"), nullable=False
    )
    priority: Mapped[int] = mapped_column(
        Integer, server_default=text("0"), nullable=False
    )  # 优先级
    tos: Mapped[str | None] = mapped_column(String(4096), nullable=True)
    notify_topic_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    # Jellyfin/Emby 相关配置
    registration_mode: Mapped[str] = mapped_column(
        String(32), default=RegistrationMode.DEFAULT, server_default=text("'default'")
    )
    registration_count_limit: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0")
    )
    registration_time_limit: Mapped[str] = mapped_column(
        String(32), default="0", server_default=text("'0'")
    )
    registration_expiry_months: Mapped[int] = mapped_column(
        Integer, default=1, server_default=text("1"), nullable=False
    )  # 账号有效自然月数
    registration_external_url: Mapped[str | None] = mapped_column(
        String(1024), nullable=True
    )
    registration_external_parser: Mapped[str | None] = mapped_column(
        String(1024), nullable=True
    )
    # 开放注册期间（open/count/time）是否在主群发送公告并置顶直至注册关闭
    registration_pin_announcement: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # 置顶上述公告时是否通知所有成员（包括静音了主群的人）
    registration_pin_notify: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    # 当前生效的开放注册置顶公告所在群组 ID 与消息 ID（关闭后清空）
    registration_pin_chat_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True
    )
    registration_pin_message_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True
    )
    code_expiry_days: Mapped[int] = mapped_column(
        Integer, default=30, server_default=text("30")
    )
    nsfw_enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("false")
    )
    nsfw_library_ids: Mapped[str] = mapped_column(
        String(1024), default="", server_default=text("''")
    )
    nsfw_sub_library_ids: Mapped[str] = mapped_column(
        String(2048), default="", server_default=text("''")
    )
    allow_subtitle_upload: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true")
    )
    allow_request: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # 服务器独立求片定价模式与参数（新服默认 fixed / 0 分；0 分求片不依赖全局积分系统）
    request_points_mode: Mapped[str] = mapped_column(
        String(16), default="fixed", server_default=text("'fixed'"), nullable=False
    )
    request_points_fixed: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    request_points_ratio: Mapped[float] = mapped_column(
        Float, default=0.0, server_default=text("0.0"), nullable=False
    )
    # 修改用户名的定价，默认为续期价格的 20%
    rename_points_mode: Mapped[str] = mapped_column(
        String(16), default="ratio", server_default=text("'ratio'"), nullable=False
    )
    rename_points_fixed: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    rename_points_ratio: Mapped[float] = mapped_column(
        Float, default=0.2, server_default=text("0.2"), nullable=False
    )
    allow_nfo: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true")
    )
    # 服务器级 MKV 自动清理与 LLM 元数据翻译子开关（分别作用于 Arr 与媒体服务器，默认开启以兼容存量实例）
    enable_mkv_process: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    enable_llm_translate: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    enable_watch_time: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true")
    )
    # 服务器级时长保活续期开关（默认关闭，实现观测与保活解耦灰度上线）
    enable_watch_time_renewal: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # 时长保活续期门槛秒数（0 表示未设定门槛）
    watch_time_renewal_threshold_seconds: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    # 服务器级流量采集、超流告警、超流自动停用与月基础流量配额（字节，0 表示不限）
    enable_traffic: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    enable_traffic_alert: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    enable_traffic_auto_suspend: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    traffic_quota_bytes: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default=text("0"), nullable=False
    )
    # 服务器独立流量包开关、单价与单包容量配置（新服默认关闭，仅当开启积分与限流后生效，最低 1 积分）
    allow_traffic_pack: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    traffic_pack_points_mode: Mapped[str] = mapped_column(
        String(16), default="fixed", server_default=text("'fixed'"), nullable=False
    )
    traffic_pack_points_fixed: Mapped[int] = mapped_column(
        Integer, default=50, server_default=text("50"), nullable=False
    )
    traffic_pack_points_ratio: Mapped[float] = mapped_column(
        Float, default=0.5, server_default=text("0.5"), nullable=False
    )
    traffic_pack_size_gib: Mapped[float] = mapped_column(
        Float, default=10.0, server_default=text("10.0"), nullable=False
    )
    # 媒体服务器默认账号 UserPolicy 模板（JSON 字符串，按服务器独立配置）
    default_user_policy: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Radarr/Sonarr 路径映射: JSON 字符串: {"/remote/path": "/local/path"}
    path_mappings: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    request_notify_topic_id: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True
    )

    # qBittorrent 实例配置与 Radarr/Sonarr 绑定关系
    qb_username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    qb_torrent_limit: Mapped[int] = mapped_column(
        Integer, default=43200, server_default=text("43200")
    )
    qb_server_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("server_instances.id", ondelete="SET NULL"),
        nullable=True,
    )

    @validates("webhook_token")
    def _update_webhook_token_hash(self, _key: str, token: str) -> str:
        """令牌变更时同步更新其查找哈希。"""
        self.webhook_token_hash = hash_token(token)
        return token

    @property
    def display_url(self) -> str:
        """展示给用户、并用于消息外链的地址。"""
        return self.public_url or self.url or ""


class MediaUser(Base):
    """Media 用户模型"""

    __tablename__ = "media_user"

    id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("telegram_users.id"), primary_key=True
    )
    server_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("server_instances.id", ondelete="CASCADE"), primary_key=True
    )
    media_id: Mapped[str] = mapped_column(
        String(64), unique=True, index=True, nullable=False
    )
    media_name: Mapped[str] = mapped_column(String(128), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    anchor_day: Mapped[int | None] = mapped_column(
        Integer, nullable=True
    )  # 锚定基准日号数（1..31）
    cycle_started_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True
    )  # 当前自然月周期起始时间
    next_reset_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True
    )  # 下一次月度重置时间
    is_banned: Mapped[bool] = mapped_column(
        Boolean, server_default=text("false"), nullable=False
    )
    delete_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    cycle_watch_time_seconds: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default=text("0"), nullable=False
    )
    total_watch_time_seconds: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default=text("0"), nullable=False
    )
    watch_time_remainder_ms: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    # 用户可控自动续期开关（默认关闭；开启后到达有效期时按服务器准许条件自动续期）
    auto_renew: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # 本周期基础流量消耗、当期临时调额、当期流量包余额与历史总流量消耗（字节），以及告警去重与超流停用隔离标记
    cycle_traffic_bytes: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default=text("0"), nullable=False
    )
    # 管理员当期临时调额字节数（支持正负加减，随当期重置或过期重锚一并清零）
    cycle_traffic_adjustment_bytes: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default=text("0"), nullable=False
    )
    traffic_pack_bytes: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default=text("0"), nullable=False
    )
    total_traffic_bytes: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default=text("0"), nullable=False
    )
    traffic_alert_80_sent: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    traffic_alert_100_sent: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # 独立于过期封禁 is_banned 与 delete_at 的超流停用标记（遵循 ADR-0002）
    is_traffic_suspended: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # 同有效期周期内是否已触发保活首次达标提醒，及宽限删号前 24h 最后提醒标记
    watch_time_milestone_notified: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    grace_delete_reminder_sent: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )

    # 绑定的媒体服务器管理员账号：不参与到期、流量、策略同步流程，解绑时绝不删除外部账号
    is_admin_bound: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # 安全锁定时间，仅用户重置密码后清除；外部媒体服务器尚未完成禁用时 pending 为 True
    security_locked_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True
    )
    security_lock_pending: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # 安全锁定时发放的一次免费改名，解锁后仍可使用，用掉后清除
    free_rename: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # 管理员单独停用，仅能由管理员恢复；不影响有效期，也不会触发删号
    is_admin_suspended: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )

    telegram_user: Mapped[TelegramUser] = relationship(back_populates="media_users")
    __table_args__ = (
        UniqueConstraint("server_id", "media_id", name="uq_server_media_id"),
    )

    @property
    def is_security_locked(self) -> bool:
        """账号是否处于安全锁定状态（须重置密码才能恢复使用）。"""
        return self.security_locked_at is not None


class ActiveCode(Base):
    """激活码模型"""

    __tablename__ = "active_codes"

    id: Mapped[int] = mapped_column(primary_key=True)
    server_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("server_instances.id", ondelete="CASCADE"), nullable=False
    )
    code: Mapped[str] = mapped_column(
        String(32), unique=True, index=True, nullable=False
    )
    type: Mapped[str] = mapped_column(String(16), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utc_now, nullable=False
    )
    used_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)

    server: Mapped[ServerInstance] = relationship()


class UsedVerification(Base):
    """已用于注册的外部验证，同一验证码在每台服务器只能使用一次"""

    __tablename__ = "used_verifications"

    server_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("server_instances.id", ondelete="CASCADE"), primary_key=True
    )
    verification_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    used_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utc_now, nullable=False
    )


class PendingVerification(Base):
    """待验证用户模型"""

    __tablename__ = "pending_verifications"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    captcha_answer: Mapped[str | None] = mapped_column(String(16), nullable=True)
    scheduler_job_id: Mapped[str] = mapped_column(String(255), nullable=False)
    # 群内验证提示、私聊验证码与 Telegram 入群提示的消息 ID，验证结束时据此清理
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    captcha_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    join_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 尚未入群的申请者：通过验证后批准其申请，未通过则拒绝
    is_join_request: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # 本 Bot 担任群组的审核 Bot 时，用于弹出验证页面并回复审批结果的查询编号
    join_query_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 打开验证页面的时间，据此计算阅读须知的时长；答错须知的题目后重新计时
    reading_started_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True
    )
    is_notice_read: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # 无法完成验证，已请管理员处理；等待期间不按原来的时限移出
    is_help_requested: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )


class BehaviorSign(Base):
    """成员疑似自动操作的迹象，每人每种一行，只用于提醒管理员"""

    __tablename__ = "behavior_signs"

    user_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    samples_json: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    alerted_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class LoginDevice(Base):
    """媒体账号登录过的设备；只保存设备号的指纹，无法还原出设备号"""

    __tablename__ = "login_devices"

    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    # 被移出群组的人没有 telegram_users 记录，仍要能认出其设备，因此不设外键
    user_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, index=True
    )


class AltAlert(Base):
    """一次大小号提醒；管理员认为不是小号后长期保留，用于不再提醒同样的人"""

    __tablename__ = "alt_alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    is_cleared: Mapped[bool] = mapped_column(
        server_default=text("false"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utc_now, nullable=False
    )


class AltAlertMember(Base):
    """大小号提醒中列出的人"""

    __tablename__ = "alt_alert_members"

    alert_id: Mapped[int] = mapped_column(
        ForeignKey("alt_alerts.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False, index=True
    )
    # 管理员是否已经知道此人被封禁；之后才被封禁的，需要再提醒一次
    is_known_banned: Mapped[bool] = mapped_column(
        server_default=text("false"), nullable=False
    )


class GroupBan(Base):
    """因大小号被移出群组的人；媒体账号只停用不删除，清理退群用户时须跳过"""

    __tablename__ = "group_bans"

    user_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utc_now, nullable=False
    )


class VerificationFailure(Base):
    """入群验证连续失败的次数，达到上限后自动封禁；通过验证或封禁后清零。"""

    __tablename__ = "verification_failures"

    user_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    count: Mapped[int] = mapped_column(Integer, nullable=False)
    last_failed_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class GroupMute(Base):
    """管理员通过 Bot 禁言的成员；成员离群后保留，重新入群时据此维持禁言。"""

    __tablename__ = "group_mutes"

    # 离群会删除 telegram_users 记录，因此不设外键
    user_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utc_now, nullable=False
    )


class BotConfiguration(Base):
    """Bot 配置模型"""

    __tablename__ = "bot_configurations"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)


class LibraryBinding(Base):
    """媒体库绑定模型 - 将 Emby/Jellyfin 媒体库绑定到 Sonarr/Radarr 实例"""

    __tablename__ = "library_bindings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    library_name: Mapped[str] = mapped_column(String(128), nullable=False)
    arr_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("server_instances.id", ondelete="CASCADE"), nullable=False
    )
    media_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("server_instances.id", ondelete="CASCADE"), nullable=False
    )
    quality_profile_id: Mapped[int] = mapped_column(Integer, nullable=False)
    root_folder: Mapped[str] = mapped_column(String(512), nullable=False)

    arr_server: Mapped[ServerInstance] = relationship(foreign_keys=[arr_id])
    media_server: Mapped[ServerInstance] = relationship(foreign_keys=[media_id])

    __table_args__ = (
        UniqueConstraint("media_id", "library_name", name="uq_media_library"),
    )


class ApiCache(Base):
    """API 响应缓存模型"""

    __tablename__ = "api_cache"

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    value: Mapped[str] = mapped_column(String, nullable=False)  # JSON data
    expires_at: Mapped[datetime] = mapped_column(
        UTCDateTime, index=True, nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utc_now)


class MediaRequest(Base):
    """求片申请与积分预留追踪模型"""

    __tablename__ = "media_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("telegram_users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    media_server_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("server_instances.id", ondelete="CASCADE"),
        nullable=False,
    )
    arr_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("server_instances.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    library_name: Mapped[str] = mapped_column(String(128), nullable=False)
    media_type: Mapped[str] = mapped_column(String(16), nullable=False)
    media_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    # 审核卡片上的年份与简介，供人数变化时重新渲染卡片；升级前的记录为空
    media_year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    overview: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 提交时锁定的预留积分，后续动态改价不追补或改扣
    reserved_cost: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # 请求状态：pending / approved / rejected / canceled / expired / failed
    status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="pending", index=True
    )
    # 积分状态：reserved / settled / released
    cost_status: Mapped[str] = mapped_column(
        String(32), nullable=False, default="reserved"
    )
    # 首张审核卡片的消息 ID；仅供没有 review_cards_json 的旧记录定位卡片
    topic_message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    # 全部审核卡片的 [会话 ID, 消息 ID] JSON 列表，用于逐张更新状态
    review_cards_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    approver_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    fail_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, default=utc_now
    )
    expires_at: Mapped[datetime] = mapped_column(
        UTCDateTime, nullable=False, index=True
    )
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    # 媒体库真实入库并完成 REQUEST_COMPLETED 通知的时间（用于多集剧集入库防重复触发）
    completed_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    __table_args__ = (
        # 同一 Arr 实例对同一媒体同时仅允许一条待审核求片
        Index(
            "uq_pending_arr_media",
            "arr_id",
            "media_type",
            "media_id",
            unique=True,
            sqlite_where=text("status = 'pending'"),
            postgresql_where=text("status = 'pending'"),
        ),
        # 编号写在审批卡片的按钮中：记录删除后不能重用，否则旧卡片会处理到新的申请
        {"sqlite_autoincrement": True},
    )


class MediaRequestFollower(Base):
    """跟随他人求片的成员：入库或关闭时一并通知，不预留积分"""

    __tablename__ = "media_request_followers"

    request_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("media_requests.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("telegram_users.id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utc_now, nullable=False
    )


class ScoreRecord(Base):
    """积分明细，与余额变动在同一事务内写入"""

    __tablename__ = "score_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("telegram_users.id", ondelete="CASCADE"),
        nullable=False,
    )
    delta: Mapped[int] = mapped_column(Integer, nullable=False)
    # 变动后的余额
    balance: Mapped[int] = mapped_column(Integer, nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    detail: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utc_now, nullable=False, index=True
    )

    __table_args__ = (Index("ix_score_records_user_id_id", "user_id", "id"),)


class MediaIssue(Base):
    """成员提交的片源报错"""

    __tablename__ = "media_issues"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("telegram_users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    server_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("server_instances.id", ondelete="CASCADE"),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str] = mapped_column(String(200), nullable=False)
    detail: Mapped[str] = mapped_column(String(500), default="", nullable=False)
    # 处理状态：open / resolved / declined
    status: Mapped[str] = mapped_column(
        String(16), default="open", nullable=False, index=True
    )
    reply: Mapped[str] = mapped_column(String(300), default="", nullable=False)
    handler_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    # 全部管理员卡片的 [会话 ID, 消息 ID] JSON 列表
    cards_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utc_now, nullable=False
    )
    handled_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    # 编号写在管理员卡片的按钮中：记录删除后不能重用，否则旧卡片会处理到新的报错
    __table_args__ = {"sqlite_autoincrement": True}  # noqa: RUF012


class TrashSync(Base):
    """Sonarr / Radarr 的 TRaSH Guides 同步选择与写入记录"""

    __tablename__ = "trash_syncs"

    server_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("server_instances.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,
    )
    # TrashSyncSettings 的 JSON
    settings_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    # 由本程序写入的格式与评分（ManagedState 的 JSON），用于识别改名与归零
    managed_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    # 最近一次写入时的指南版本与时间
    revision: Mapped[str | None] = mapped_column(String(64), nullable=True)
    applied_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    # 已通知过的指南版本，同一版本只通知一次
    notified_revision: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 首次同步前的配置，用于恢复
    backup_json: Mapped[str | None] = mapped_column(Text, nullable=True)


class MediaWatchDaily(Base):
    """媒体账号按自然日有效播放时长累计表（用于单日上限控制）"""

    __tablename__ = "media_watch_daily"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    server_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    watch_date: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    watch_seconds: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)

    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "server_id"],
            ["media_user.id", "media_user.server_id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "user_id",
            "server_id",
            "watch_date",
            name="uq_media_watch_daily_account_date",
        ),
    )


class MediaWatchInterval(Base):
    """媒体账号已计入的有效播放时间线区间（合并去重用）"""

    __tablename__ = "media_watch_intervals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    server_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    start_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    end_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False, index=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "server_id"],
            ["media_user.id", "media_user.server_id"],
            ondelete="CASCADE",
        ),
    )


class MediaPlaybackSession(Base):
    """媒体播放会话快照表（支撑暂停剔除、Seek 识别、防刷幂等与重启恢复）"""

    __tablename__ = "media_playback_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    server_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    session_key: Mapped[str] = mapped_column(String(128), nullable=False)
    play_session_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    item_id: Mapped[str] = mapped_column(String(128), nullable=False)
    is_active: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False, index=True
    )
    is_paused: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    last_position_ticks: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    last_event_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    last_effective_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    __table_args__ = (
        ForeignKeyConstraint(
            ["user_id", "server_id"],
            ["media_user.id", "media_user.server_id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint(
            "server_id",
            "session_key",
            name="uq_media_playback_session_server_key",
        ),
    )


class NotificationRoute(Base):
    """分层通知路由配置模型（支持全局默认规则与按服务器实例覆盖）"""

    __tablename__ = "notification_routes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scope_type: Mapped[str] = mapped_column(String(16), nullable=False)
    server_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("server_instances.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    target_type: Mapped[str] = mapped_column(
        String(32),
        default="disabled",
        server_default=text("'disabled'"),
        nullable=False,
    )
    target_chat_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    target_topic_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    escalate_admin_dm: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    # 可选高频或删除类事件白名单 JSON 列表（如 ["sonarr_grab", "media_library_deleted"]）
    enabled_events_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 管理员私聊的指定接收人 ID JSON 列表；为空表示发给全部管理员
    admin_ids_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utc_now, onupdate=utc_now, nullable=False
    )

    __table_args__ = (
        # SQLite/PostgreSQL 下 NULL 值在普通唯一约束中不冲突，拆分为两个部分唯一索引以防重复路由
        Index(
            "uq_notification_route_global_cat",
            "scope_type",
            "category",
            unique=True,
            sqlite_where=text("server_id IS NULL"),
            postgresql_where=text("server_id IS NULL"),
        ),
        Index(
            "uq_notification_route_server_cat",
            "scope_type",
            "server_id",
            "category",
            unique=True,
            sqlite_where=text("server_id IS NOT NULL"),
            postgresql_where=text("server_id IS NOT NULL"),
        ),
    )


class NotificationInboxItem(Base):
    """用户私聊投递失败兜底站内收件箱模型（仅存脱敏摘要，保留 30 天）"""

    __tablename__ = "notification_inbox_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("telegram_users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    server_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("server_instances.id", ondelete="SET NULL"),
        nullable=True,
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    category: Mapped[str] = mapped_column(String(32), nullable=False)
    severity: Mapped[str] = mapped_column(
        String(16), default="info", server_default=text("'info'"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    body_text: Mapped[str] = mapped_column(Text, nullable=False)
    action_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    is_mandatory: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    is_read: Mapped[bool] = mapped_column(
        Boolean,
        default=False,
        server_default=text("false"),
        nullable=False,
        index=True,
    )
    delivery_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utc_now, nullable=False, index=True
    )
    read_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


class OpsAlertLog(Base):
    """系统运维告警记录模型（支撑同源冷却去重与 30 天审计查询）"""

    __tablename__ = "ops_alert_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_key: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    server_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("server_instances.id", ondelete="SET NULL"),
        nullable=True,
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(
        String(16), default="warning", server_default=text("'warning'"), nullable=False
    )
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    body_text: Mapped[str] = mapped_column(Text, nullable=False)
    delivered_targets_json: Mapped[str] = mapped_column(
        Text, default="[]", server_default=text("'[]'"), nullable=False
    )
    delivery_status: Mapped[str] = mapped_column(
        String(32), default="sent", server_default=text("'sent'"), nullable=False
    )
    error_message: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utc_now, nullable=False, index=True
    )


class UserNotificationPreference(Base):
    """Telegram 用户可选通知偏好配置模型（必达通知不受本表开关限制）"""

    __tablename__ = "user_notification_preferences"

    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("telegram_users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    allow_watch_time_milestone: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    allow_pre_expiry_reminder: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    allow_traffic_80_alert: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    allow_cycle_reset: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default=text("false"), nullable=False
    )
    allow_self_action_receipt: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default=text("true"), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utc_now, onupdate=utc_now, nullable=False
    )


class GameType(StrEnum):
    """限时小游戏玩法类型枚举"""

    CHEST = "chest"
    QUIZ = "quiz"
    BOMB = "bomb"
    SUDOKU = "sudoku"
    BOSS = "boss"
    RIDDLE = "riddle"
    ORDER = "order"
    MEMORY = "memory"


class GameRoundStatus(StrEnum):
    """游戏局生命周期状态枚举"""

    ACTIVE = "active"
    SETTLED = "settled"
    EXPIRED = "expired"
    CANCELLED = "cancelled"


class GameAwardClaimStatus(StrEnum):
    """游戏奖励交付与激活码补领状态枚举"""

    DELIVERED = "delivered"
    PENDING_CLAIM = "pending_claim"
    CLAIMED = "claimed"
    EXPIRED = "expired"


class GameRound(Base):
    """限时小游戏单局持久化记录（支撑互斥并发控制、状态保存与重启收口）"""

    __tablename__ = "game_rounds"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    game_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    trigger_source: Mapped[str] = mapped_column(
        String(16),
        default="chat_drop",
        server_default=text("'chat_drop'"),
        nullable=False,
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    topic_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    status: Mapped[str] = mapped_column(
        String(16),
        default=GameRoundStatus.ACTIVE,
        server_default=text("'active'"),
        nullable=False,
        index=True,
    )
    state_json: Mapped[str] = mapped_column(
        Text, default="{}", server_default=text("'{}'"), nullable=False
    )
    config_snapshot_json: Mapped[str] = mapped_column(
        Text, default="{}", server_default=text("'{}'"), nullable=False
    )
    triggered_by_user_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    started_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utc_now, nullable=False, index=True
    )
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    __table_args__ = (
        # 数据库级部分唯一索引：保证同一主群任意时刻最多存在 1 个 active 游戏局
        Index(
            "uq_game_rounds_active_chat",
            "chat_id",
            unique=True,
            sqlite_where=text("status = 'active'"),
            postgresql_where=text("status = 'active'"),
        ),
    )


class GameAwardRecord(Base):
    """限时小游戏获奖与激活码限时补领记录（支撑每日上限统计与 ADR-0005 安全补领）"""

    __tablename__ = "game_award_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    round_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("game_rounds.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # 成员离群后保留，否则重新入群就能清零当天的获奖次数
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    rank: Mapped[int] = mapped_column(
        Integer, default=1, server_default=text("1"), nullable=False
    )
    elapsed_seconds: Mapped[float | None] = mapped_column(Float, nullable=True)
    reward_category: Mapped[str] = mapped_column(String(16), nullable=False)
    reward_label: Mapped[str] = mapped_column(
        String(64), default="", server_default=text("''"), nullable=False
    )
    reward_summary: Mapped[str] = mapped_column(String(256), nullable=False)
    points_delta: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    extend_days: Mapped[int] = mapped_column(
        Integer, default=0, server_default=text("0"), nullable=False
    )
    traffic_added_bytes: Mapped[int] = mapped_column(
        BigInteger, default=0, server_default=text("0"), nullable=False
    )
    server_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("server_instances.id", ondelete="SET NULL"),
        nullable=True,
    )
    media_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    active_code_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("active_codes.id", ondelete="SET NULL"),
        nullable=True,
    )
    claim_status: Mapped[str] = mapped_column(
        String(16),
        default=GameAwardClaimStatus.DELIVERED,
        server_default=text("'delivered'"),
        nullable=False,
        index=True,
    )
    claim_expires_at: Mapped[datetime | None] = mapped_column(
        UTCDateTime, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utc_now, nullable=False, index=True
    )


class SubtitleUpload(Base):
    """用户上传到媒体库的字幕；内容未被他人改动时，上传者可以替换"""

    __tablename__ = "subtitle_uploads"

    # 路径可能超出数据库索引的长度上限，因此以其哈希作为主键
    path_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    path: Mapped[str] = mapped_column(Text, nullable=False)
    user_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("telegram_users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    uploaded_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class GiveawayStatus(StrEnum):
    """红包与抽奖的状态"""

    ACTIVE = "active"
    DRAWING = "drawing"  # 抽奖：已停止参加，正在抽取
    FINISHED = "finished"
    EXPIRED = "expired"  # 红包：到期时没有抢完
    CANCELLED = "cancelled"


class GiveawayAudience(StrEnum):
    """谁可以抢红包或参加抽奖"""

    ALL = "all"  # 所有群成员
    MEDIA = "media"  # 有可用媒体账号的群成员


class PrizeKind(StrEnum):
    """抽奖的奖品类型"""

    POINTS = "points"
    SIGNUP_CODE = "signup_code"
    RENEW_CODE = "renew_code"
    EXTEND = "extend"
    TRAFFIC = "traffic"
    CUSTOM = "custom"


class PrizeStatus(StrEnum):
    """奖品的发放状态"""

    PENDING = "pending"
    DELIVERING = "delivering"
    DELIVERED = "delivered"
    MANUAL = "manual"  # 等待管理员自行发放
    FAILED = "failed"


class BoxPrizeKind(StrEnum):
    """盲盒的内容；与抽奖相同的奖品使用同样的值"""

    POINTS = "points"
    SIGNUP_CODE = "signup_code"
    RENEW_CODE = "renew_code"
    EXTEND = "extend"
    TRAFFIC = "traffic"
    EMPTY = "empty"
    PENALTY = "penalty"


class BoxStatus(StrEnum):
    """盲盒的状态"""

    WAITING = "waiting"  # 已在群里发出，还没打开
    DELIVERING = "delivering"
    OPENED = "opened"
    FAILED = "failed"  # 发放中断，等待管理员核对
    REFUNDED = "refunded"  # 没能发放，已退回积分


class _GroupGiveaway:
    """红包与抽奖共有的字段：参加资格、状态与群里的卡片"""

    audience: Mapped[str] = mapped_column(String(16), nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), default=GiveawayStatus.ACTIVE, nullable=False, index=True
    )
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    topic_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utc_now, nullable=False
    )
    ended_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


# 离群会删除 telegram_users 记录，因此下列各表的用户 ID 都不设外键：
# 退群再加入不能重复抢同一个红包，已经发出的红包也不会随发送者一起消失
class RedPacket(_GroupGiveaway, Base):
    """群红包；每一份的积分在发出时就已分好"""

    __tablename__ = "red_packets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    sender_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    sender_name: Mapped[str] = mapped_column(String(64), nullable=False)
    # 由系统出积分；否则从发送者的余额扣除，没抢完的退回
    is_system: Mapped[bool] = mapped_column(Boolean, nullable=False)
    is_random: Mapped[bool] = mapped_column(Boolean, nullable=False)
    note: Mapped[str] = mapped_column(String(64), nullable=False)
    total_points: Mapped[int] = mapped_column(Integer, nullable=False)
    shares: Mapped[int] = mapped_column(Integer, nullable=False)
    amounts_json: Mapped[str] = mapped_column(Text, nullable=False)
    claimed_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    claimed_points: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class RedPacketClaim(Base):
    """抢到的红包；主键保证每人每个红包只能抢一次"""

    __tablename__ = "red_packet_claims"

    packet_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("red_packets.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    points: Mapped[int] = mapped_column(Integer, nullable=False)
    claimed_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class Lottery(_GroupGiveaway, Base):
    """群抽奖"""

    __tablename__ = "lotteries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    creator_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    title: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    draw_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    # 满多少人立即开奖；0 表示只按时间开奖
    max_entrants: Mapped[int] = mapped_column(Integer, nullable=False)
    entrant_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


class LotteryPrize(Base):
    """抽奖的一种奖品"""

    __tablename__ = "lottery_prizes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    lottery_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("lotteries.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    label: Mapped[str] = mapped_column(String(128), nullable=False)
    # 积分数、延长的天数，或相对单份流量包的百分比
    amount: Mapped[int] = mapped_column(Integer, nullable=False)
    server_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("server_instances.id", ondelete="SET NULL"), nullable=True
    )
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)


class LotteryEntry(Base):
    """参加抽奖的成员"""

    __tablename__ = "lottery_entries"

    lottery_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("lotteries.id", ondelete="CASCADE"), primary_key=True
    )
    user_id: Mapped[int] = mapped_column(
        BigInteger, primary_key=True, autoincrement=False
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    joined_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)


class LotteryWinner(Base):
    """中奖记录与奖品的发放状态；每人每次抽奖最多中一份"""

    __tablename__ = "lottery_winners"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    lottery_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("lotteries.id", ondelete="CASCADE"), nullable=False
    )
    prize_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("lottery_prizes.id", ondelete="CASCADE"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    detail: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    active_code_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("active_codes.id", ondelete="SET NULL"), nullable=True
    )
    won_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=utc_now, nullable=False
    )

    __table_args__ = (UniqueConstraint("lottery_id", "user_id"),)


class BlindBox(Base):
    """成员请求的盲盒与开出的内容；没有打开的到期后删除"""

    __tablename__ = "blind_boxes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    price: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, index=True)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 群里的卡片；清理后为空
    message_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, nullable=False)
    opened_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)
    # 以下内容在打开时写入
    kind: Mapped[str | None] = mapped_column(String(16), nullable=True)
    label: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    amount: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    detail: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    active_code_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("active_codes.id", ondelete="SET NULL"), nullable=True
    )
