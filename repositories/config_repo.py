from collections.abc import Mapping
from typing import Any, ClassVar

from loguru import logger
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.crontab import CrontabError, normalize_crontab
from core.crypto import decrypt_secret, encrypt_secret
from core.economy_policy import PointsDiscountSnapshot, evaluate_points_discount
from models.blind_boxes import DEFAULT_BLIND_BOX_CONFIG, BlindBoxConfigDto
from models.giveaways import GiveawayConfigDto
from models.orm import BotConfiguration
from repositories import settings_schema as schema
from repositories.settings_schema import SettingGroup


class ConfigRepository:
    """程序设置的读写。

    全部设置在启动时载入 ``cache``，之后只从内存读取；保存时先写数据库再更新内存。
    各项设置的键名、默认值与范围见 ``settings_schema``。
    """

    cache: ClassVar[dict[str, str]] = {}

    # 不在设置页中显示的内部状态
    KEY_SECRET_PURGE_PENDING = "system:secret_purge_pending"
    KEY_PENDING_NSFW_REVOKES = "system:pending_nsfw_revokes"
    # 已通知管理员无法识别的 TRaSH Guides 版本，恢复后清空
    KEY_TRASH_GUIDES_UNSUPPORTED = "system:trash_guides_unsupported"
    # 当前公告（JSON），空字符串表示没有公告
    KEY_ANNOUNCEMENT = "community:announcement"
    # 已提示过管理员、无法核实是否在群内的用户（JSON）
    KEY_UNVERIFIED_MEMBERS = "system:unverified_members"
    # 停机前尚未结算的发言条数（JSON）
    KEY_MESSAGE_COUNTS = "community:message_counts"
    # 停机前发到群里的重启通知，启动后删除（JSON，元素为会话 ID 与消息 ID）
    KEY_RESTART_NOTICES = "community:restart_notices"
    # 盲盒的全部设置，JSON 格式
    KEY_BLIND_BOX = "blind_box:config"

    KEY_ENABLE_POINTS = schema.SWITCHES["enable_points"].key
    KEY_ENABLE_VERIFICATION = schema.SWITCHES["enable_verification"].key
    KEY_ENABLE_CLEANUP_INACTIVE_USERS = schema.SWITCHES[
        "enable_cleanup_inactive_users"
    ].key
    KEY_ENABLE_ALT_DETECTION = schema.SWITCHES["enable_alt_detection"].key
    KEY_ENABLE_MKV_PROCESS = schema.SWITCHES["enable_mkv_process"].key
    KEY_ENABLE_LLM_TRANSLATE = schema.SWITCHES["enable_llm_translate"].key
    KEY_ENABLE_LEADERBOARDS = schema.SWITCHES["enable_leaderboards"].key
    KEY_ENABLE_WATCH_TIME_LEADERBOARD = schema.SWITCHES[
        "enable_watch_time_leaderboard"
    ].key
    KEY_ENABLE_WATCH_TIME = schema.SWITCHES["enable_watch_time"].key
    KEY_ENABLE_TRAFFIC = schema.SWITCHES["enable_traffic"].key
    KEY_ENABLE_CHAT_DROP_GAMES = schema.SWITCHES["enable_chat_drop_games"].key

    KEY_ENABLE_POINTS_CHECKIN = schema.POINTS_SWITCHES["enable_points_checkin"].key
    KEY_ENABLE_POINTS_CHAT = schema.POINTS_SWITCHES["enable_points_chat"].key
    KEY_ENABLE_POINTS_REGISTER = schema.POINTS_SWITCHES["enable_points_register"].key
    KEY_ENABLE_POINTS_RENEW = schema.POINTS_SWITCHES["enable_points_renew"].key
    KEY_ENABLE_POINTS_REQUEST = schema.POINTS_SWITCHES["enable_points_request"].key
    KEY_ENABLE_POINTS_RENAME = schema.POINTS_SWITCHES["enable_points_rename"].key
    KEY_ENABLE_POINTS_GENERATE_CODE = schema.POINTS_SWITCHES[
        "enable_points_generate_code"
    ].key
    KEY_ENABLE_POINTS_TRAFFIC_PACK = schema.POINTS_SWITCHES[
        "enable_points_traffic_pack"
    ].key
    KEY_ENABLE_POINTS_SPAM = schema.POINTS_SWITCHES["enable_points_spam"].key
    KEY_ENABLE_POINTS_WARN = schema.POINTS_SWITCHES["enable_points_warn"].key

    # 加密保存的键名及其在日志中的名称；内存中始终为明文
    SECRET_KEYS: ClassVar[dict[str, str]] = {
        setting.key: setting.secret
        for group in schema.STORED_GROUPS
        for setting in group.values()
        if setting.secret
    }
    _SWITCHES: ClassVar[dict[str, schema.Setting]] = {
        setting.key: setting
        for group in (schema.SWITCHES, schema.POINTS_SWITCHES)
        for setting in group.values()
    }

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    @classmethod
    async def load_all_to_cache(cls, session: AsyncSession) -> None:
        """把全部设置载入内存，并写入还没有保存过的默认值。"""
        rows = (await session.execute(select(BotConfiguration))).scalars().all()
        cls.cache.clear()
        for row in rows:
            is_secret = row.key in cls.SECRET_KEYS
            cls.cache[row.key] = decrypt_secret(row.value) if is_secret else row.value

        missing = {
            setting.key: setting.default
            for group in schema.STORED_GROUPS
            for setting in group.values()
            if setting.key not in cls.cache
        }
        if missing:
            session.add_all(
                BotConfiguration(key=key, value=value) for key, value in missing.items()
            )
            await session.commit()
            cls.cache.update(missing)

    async def save_settings(self, values: Mapping[str, str]) -> None:
        """在同一个事务里保存多个键，要么全部生效，要么都不生效。"""
        for key, value in values.items():
            stored = encrypt_secret(value) if key in self.SECRET_KEYS else value
            row = await self.session.get(BotConfiguration, key)
            if row:
                row.value = stored
            else:
                self.session.add(BotConfiguration(key=key, value=stored))
        await self.session.commit()
        # 落库成功后再更新内存，避免提交失败时两边不一致
        self.cache.update(values)

    async def set_settings(self, key: str, value: str) -> None:
        """保存一个键。"""
        await self.save_settings({key: value})

    async def save_group(self, group: SettingGroup, values: Mapping[str, Any]) -> None:
        """保存一组设置中的若干项，字段名见 ``settings_schema``。"""
        await self.save_settings(
            {group[name].key: group[name].dump(value) for name, value in values.items()}
        )

    @classmethod
    def read_group(cls, group: SettingGroup) -> dict[str, Any]:
        """读取一组设置，没有保存过或内容无效的项使用默认值。"""
        return {
            name: setting.read(cls.cache.get(setting.key))
            for name, setting in group.items()
        }

    @classmethod
    def get_state(cls, key: str) -> str:
        """读取一项内部状态，没有保存过时返回空字符串。"""
        return cls.cache.get(key, "")

    # ---- 开关 ----

    @classmethod
    def is_on(cls, key: str) -> bool:
        """读取一个开关，不考虑积分总开关的影响。"""
        return cls._SWITCHES[key].read(cls.cache.get(key))

    async def set_switch(self, key: str, enabled: bool) -> None:
        """打开或关闭一个开关。"""
        await self.set_settings(key, self._SWITCHES[key].dump(enabled))

    @classmethod
    def is_points_enabled(cls) -> bool:
        return cls.is_on(cls.KEY_ENABLE_POINTS)

    @classmethod
    def check_points_feature(cls, key: str) -> tuple[bool, str]:
        """判断积分的某项用途是否可用，不可用时附带原因。"""
        label = schema.POINTS_SWITCH_LABELS[key]
        if not cls.is_points_enabled():
            return False, f"全局积分总开关已关闭，{label}功能暂不可用。"
        if not cls.is_on(key):
            return False, f"{label}功能已关闭。"
        return True, ""

    @classmethod
    def is_points_feature_enabled(cls, key: str) -> bool:
        return cls.check_points_feature(key)[0]

    @classmethod
    def get_effective_points_switches(cls) -> dict[str, bool]:
        """返回各项积分用途实际是否可用。"""
        return {
            name: cls.is_points_feature_enabled(setting.key)
            for name, setting in schema.POINTS_SWITCHES.items()
        }

    @classmethod
    def is_watch_time_enabled(cls) -> bool:
        return cls.is_on(cls.KEY_ENABLE_WATCH_TIME)

    @classmethod
    def is_leaderboards_enabled(cls) -> bool:
        return cls.is_on(cls.KEY_ENABLE_LEADERBOARDS)

    @classmethod
    def is_watch_time_leaderboard_enabled(cls) -> bool:
        """观看时长榜是否公开；播放时长统计关闭时始终不公开。"""
        return (
            cls.is_on(cls.KEY_ENABLE_WATCH_TIME_LEADERBOARD)
            and cls.is_watch_time_enabled()
        )

    @classmethod
    def is_traffic_enabled(cls) -> bool:
        return cls.is_on(cls.KEY_ENABLE_TRAFFIC)

    @classmethod
    def is_chat_drop_games_enabled(cls) -> bool:
        return cls.is_on(cls.KEY_ENABLE_CHAT_DROP_GAMES)

    # ---- 各组设置 ----

    @classmethod
    def get_llm_config(cls) -> dict[str, Any]:
        enabled = cls.is_on(cls.KEY_ENABLE_LLM_TRANSLATE)
        return {"enable_llm_translate": enabled, **cls.read_group(schema.LLM)}

    @classmethod
    def get_metadata_config(cls) -> dict[str, str]:
        return cls.read_group(schema.METADATA)

    @classmethod
    def get_mkv_exclude_keywords(cls) -> list[str]:
        """返回不处理的 MKV 文件名关键词。"""
        saved = cls.read_group(schema.MKV)["mkv_exclude_keywords"]
        return cls.parse_exclude_keywords(saved)

    @staticmethod
    def parse_exclude_keywords(raw: str) -> list[str]:
        """解析以逗号或换行分隔的关键词。"""
        lines = raw.replace(",", "\n").splitlines()
        return [word for line in lines if (word := line.strip())]

    @classmethod
    def get_points_config(cls) -> dict[str, Any]:
        """读取积分、签到、定价与折扣的设置，包括各项用途的开关。"""
        config = cls.read_group(schema.POINTS_SWITCHES) | cls.read_group(schema.POINTS)
        for name in ("points_renew", "points_checkin"):
            _raise_maximum(config, f"{name}_min", f"{name}_max")
        return config

    @classmethod
    def get_points_discount_snapshot(cls) -> PointsDiscountSnapshot:
        """计算限时折扣当前是否生效。"""
        return evaluate_points_discount(
            cls.get_points_config(), points_enabled=cls.is_points_enabled()
        )

    @classmethod
    def get_points_discount_pin_message(cls) -> tuple[int | None, int | None]:
        """返回已置顶的折扣公告 ``(chat_id, message_id)``。"""
        pin = cls.read_group(schema.DISCOUNT_PIN)
        return pin["chat_id"] or None, pin["message_id"] or None

    async def update_points_discount_pin_message(
        self, *, chat_id: int | None, message_id: int | None
    ) -> None:
        """记录或清空已置顶的折扣公告。"""
        await self.save_group(
            schema.DISCOUNT_PIN,
            {"chat_id": chat_id or 0, "message_id": message_id or 0},
        )

    @classmethod
    def get_policy_config(cls) -> dict[str, int]:
        return cls.read_group(schema.POLICY)

    @classmethod
    def get_group_filter_config(cls) -> dict[str, str]:
        return cls.read_group(schema.GROUP_FILTER)

    @classmethod
    def get_username_config(cls) -> dict[str, str]:
        return cls.read_group(schema.USERNAMES)

    @classmethod
    def get_join_welcome_config(cls) -> dict[str, Any]:
        return cls.read_group(schema.JOIN_WELCOME)

    @classmethod
    def get_riddles_config(cls) -> dict[str, Any]:
        """读取脑筋急转弯的题库设置。"""
        return cls.read_group(schema.RIDDLES)

    @classmethod
    def get_join_notice_config(cls) -> dict[str, Any]:
        return cls.read_group(schema.JOIN_NOTICE)

    @classmethod
    def get_human_check_config(cls) -> dict[str, str]:
        return cls.read_group(schema.HUMAN_CHECK)

    @classmethod
    def get_subtitle_config(cls) -> dict[str, Any]:
        return cls.read_group(schema.SUBTITLES)

    @classmethod
    def get_giveaway_config(cls) -> GiveawayConfigDto:
        # 保存时已校验；旧值即使超出现在的范围也照常读取，避免整页打不开
        return GiveawayConfigDto.model_construct(**cls.read_group(schema.GIVEAWAYS))

    @classmethod
    def get_blind_box_config(cls) -> BlindBoxConfigDto:
        """读取盲盒的设置；没有设置过时返回默认值。"""
        try:
            return BlindBoxConfigDto.model_validate_json(
                cls.cache.get(cls.KEY_BLIND_BOX, "")
            )
        except ValidationError:
            return DEFAULT_BLIND_BOX_CONFIG

    @classmethod
    def _read_schedule(cls, name: str) -> str:
        """读取任务的 crontab 表达式；尚未保存时沿用旧版本分开保存的日期与时间。"""
        key = schema.schedule_key(name)
        default = schema.SCHEDULES[name]
        expression = cls.cache.get(key)
        try:
            if expression is None:
                if not (saved_time := cls.cache.get(f"{key}_time")):
                    return default
                hour, minute = map(int, schema.parse_hhmm(saved_time).split(":"))
                day = "".join((cls.cache.get(f"{key}_day") or "*").split())
                day = day.lower().replace("last", "L")
                expression = f"{minute} {hour} {day} * *"
            return normalize_crontab(expression)
        except ValueError, CrontabError:
            # 旧版本可以保存「1st mon」这类 crontab 没有的写法
            logger.warning("任务 {} 的执行时间无法识别，改用默认的 {}", name, default)
            return default

    @classmethod
    def get_ops_config(cls) -> dict[str, Any]:
        """读取定时任务的执行时间与备份保留天数。"""
        schedules = {name: cls._read_schedule(name) for name in schema.SCHEDULES}
        return schedules | cls.read_group(schema.OPS)

    @classmethod
    def get_watch_time_config(cls) -> dict[str, int]:
        return cls.read_group(schema.WATCH_TIME)

    @classmethod
    def get_traffic_config(cls) -> dict[str, Any]:
        return cls.read_group(schema.TRAFFIC)

    @classmethod
    def get_chat_drop_games_config(cls) -> dict[str, Any]:
        """读取聊天掉落小游戏的全部设置。"""
        enabled = cls.is_chat_drop_games_enabled()
        config = {"enable_chat_drop_games": enabled, **cls.read_group(schema.GAMES)}
        _raise_maximum(config, "min_messages", "max_messages")
        _raise_maximum(config, "reward_points_min", "reward_points_max")
        return config


def _raise_maximum(config: dict[str, Any], low: str, high: str) -> None:
    """最大值小于最小值时取最小值，避免随机抽取时出错。"""
    config[high] = max(config[low], config[high])
