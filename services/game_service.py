"""聊天掉落引擎、游戏局编排、奖励结算与限时小游戏统一服务。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from random import choice, choices, randint, random
from typing import Any, Literal

from fastapi import FastAPI
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import Button, errors

from core.config import get_settings
from core.database import async_session
from core.economy_policy import LuckyRewardCategory
from core.telegram_message import TelegramMessage
from core.time_utils import format_local, to_local, to_utc, utc_now
from models.orm import (
    ActiveCode,
    GameAwardClaimStatus,
    GameAwardRecord,
    GameRound,
    GameRoundStatus,
    GameType,
)
from repositories.config_repo import ConfigRepository
from repositories.game_repo import GameRepository
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from services.game_quiz import (
    build_title_mask_hint,
    is_quiz_answer_match,
    mask_overview,
    pick_quiz_media_candidate,
    render_quiz_image,
)
from services.game_sudoku import (
    SUDOKU_DIFFICULTY_LABELS,
    generate_unique_sudoku,
    render_sudoku_preview_image,
    validate_sudoku_submission,
)
from services.notification_service import NotificationService
from services.reward_service import (
    CommunityRewardService,
    GrantedReward,
    RewardOption,
)

# 卡片原地编辑最小节流间隔（秒），防止高频抢夺或报数触发 Telegram FloodWaitError
CARD_EDIT_THROTTLE_SECONDS = 1.5
# 激活码私聊发送失败后的限时补领窗口（小时）
CODE_CLAIM_TTL_HOURS = 24
# 游戏局单次超时与阶段任务前缀（挂载在 APScheduler 内存 JobStore）
GAME_TIMEOUT_JOB_PREFIX = "game_round_timeout_"
GAME_STAGE_JOB_PREFIX = "game_round_stage_"

GAME_TYPE_LABELS: dict[str, str] = {
    GameType.CHEST: "拼手气开宝箱",
    GameType.QUIZ: "影视片库竞猜",
    GameType.BOMB: "数字炸弹",
    GameType.SUDOKU: "数独挑战",
}

RewardTier = Literal["grand", "standard", "bronze", "participation"]


@dataclass
class TopicDropBucket:
    """单个话题（普通群以 ``None`` 为键）独立的聊天掉落内存累计状态。"""

    valid_message_count: int = 0
    active_user_ids: set[int] = field(default_factory=set)
    last_counted_user_id: int | None = None
    last_triggered_at: datetime | None = None

    def reset_counter(self) -> None:
        """清空当前话题的有效消息计数与活跃发言人集合（保留最近触发时间戳）。"""
        self.valid_message_count = 0
        self.active_user_ids.clear()
        self.last_counted_user_id = None


@dataclass
class ChatDropState:
    """驻留内存的聊天掉落分话题计数器、活跃局标记、卡片编辑节流与单群互斥锁（不写 SQLite）。"""

    last_round_ended_at: datetime | None = None
    has_active_round: bool = False
    topic_buckets: dict[int | None, TopicDropBucket] = field(default_factory=dict)
    last_card_edit_at: dict[int, float] = field(default_factory=dict)
    quiz_images: dict[int, bytes] = field(default_factory=dict)
    round_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def get_topic_bucket(self, topic_id: int | None) -> TopicDropBucket:
        """获取或初始化指定话题的独立掉落计数桶。"""
        bucket = self.topic_buckets.get(topic_id)
        if bucket is None:
            bucket = TopicDropBucket()
            self.topic_buckets[topic_id] = bucket
        return bucket

    def reset_topic_counter(self, topic_id: int | None) -> None:
        """仅清空指定话题（含 General 话题 ``None``）的掉落计数桶，绝不影响其他话题。"""
        bucket = self.topic_buckets.get(topic_id)
        if bucket is not None:
            bucket.reset_counter()

    def reset_all_drop_counters(self) -> None:
        """清空全部话题的本轮有效消息与活跃发言人集合。"""
        for bucket in self.topic_buckets.values():
            bucket.reset_counter()


def get_or_create_chat_drop_state(app: FastAPI) -> ChatDropState:
    """获取或延迟初始化挂载于 ``app.state`` 的内存热态聊天掉落追踪器。"""
    state = getattr(app.state, "chat_drop_state", None)
    if not isinstance(state, ChatDropState):
        state = ChatDropState()
        app.state.chat_drop_state = state
    return state


def extract_message_topic_id(message: Any) -> int | None:
    """从 Telethon 消息对象安全提取 Forum Topic ID（普通群或 General 话题返回 ``None``）。"""
    reply_to = getattr(message, "reply_to", None)
    if reply_to is None:
        return None
    if getattr(reply_to, "forum_topic", False):
        top_id = getattr(reply_to, "reply_to_top_id", None)
        if isinstance(top_id, int) and top_id > 0:
            return top_id
        msg_id = getattr(reply_to, "reply_to_msg_id", None)
        if isinstance(msg_id, int) and msg_id > 0:
            return msg_id
    return None


def is_sudoku_webapp_configured() -> bool:
    """判断当前部署是否配置了构造数独 Mini App 深链所需的 WebApp URL 与 Bot 用户名。"""
    settings = get_settings()
    clean_bot_name = (settings.telegram_bot_name or "").lstrip("@").strip()
    webapp_url = (settings.telegram_webapp_url or "").strip()
    return bool(clean_bot_name and webapp_url)


def build_sudoku_deep_link(round_id: int) -> str | None:
    """构造指向指定数独游戏局的 Telegram Mini App ``startapp`` 深链。"""
    if not is_sudoku_webapp_configured():
        return None
    clean_bot_name = (get_settings().telegram_bot_name or "").lstrip("@").strip()
    return f"https://t.me/{clean_bot_name}?startapp=sudoku_{round_id}"


# 各玩法超时结算时「有人获奖 / 无人获奖」对应的结束原因文案
_TIMEOUT_REASONS: dict[GameType, tuple[str, str]] = {
    GameType.CHEST: ("时间到", "无人领取已结束"),
    GameType.QUIZ: ("时间到", "时间到，无人猜中"),
    GameType.SUDOKU: ("时间到，结榜公布", "时间到，无人解出"),
}


def game_timeout_job_id(round_id: int) -> str:
    """生成指定游戏局超时自动结算任务的 APScheduler 任务 ID。"""
    return f"{GAME_TIMEOUT_JOB_PREFIX}{round_id}"


def game_stage_job_id(round_id: int, stage: int) -> str:
    """生成指定游戏局阶段线索推送任务的 APScheduler 任务 ID。"""
    return f"{GAME_STAGE_JOB_PREFIX}{round_id}_{stage}"


def remove_game_round_jobs(scheduler: Any, round_id: int) -> None:
    """移除指定游戏局关联的全部内存定时任务（超时结算与阶段线索）。"""
    if scheduler is None:
        return
    job_ids = [game_timeout_job_id(round_id)] + [
        game_stage_job_id(round_id, s) for s in (2, 3)
    ]
    for jid in job_ids:
        with contextlib.suppress(Exception):
            # 指定 memory 避免对持久化 JobStore 做同步 SQL 查询
            if scheduler.get_job(jid, jobstore="memory") is not None:
                scheduler.remove_job(jid, jobstore="memory")


def _business_day_start_utc(now: datetime) -> datetime:
    """计算指定时刻在配置业务时区下自然日 00:00:00 对应的 UTC 时间。"""
    local_midnight = to_local(now).replace(hour=0, minute=0, second=0, microsecond=0)
    return to_utc(local_midnight)


def _parse_json_dict(raw: str | None) -> dict[str, Any]:
    """安全反序列化 JSON 字典，异常或非字典时返回空字典。"""
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError, TypeError, ValueError:
        return {}


class GameService:
    """聊天掉落驱动的限时小游戏统一编排服务。

    职责边界：
    - 管理单群单局互斥、话题作用域隔离、内存掉落计数与防刷屏过滤；
    - 统一调用 ``CommunityRewardService`` 执行四类真实资产资格过滤与发放，
      并遵守 ADR-0004（独立于积分总开关）与 ADR-0005（激活码脱敏 + 限时私聊补领）；
    - 为各玩法（开宝箱、影视片库竞猜、数字炸弹、数独）提供统一的开局、卡片节流编辑、
      超时结榜与启动恢复收口能力。
    """

    def __init__(
        self,
        app: FastAPI,
        session: AsyncSession,
        *,
        clock: Callable[[], datetime] = utc_now,
        random_fn: Callable[[], float] = random,
        choices_fn: Callable[[Sequence[Any], Sequence[int]], list[Any]] = choices,
        choice_fn: Callable[[Sequence[Any]], Any] = choice,
        randint_fn: Callable[[int, int], int] = randint,
    ) -> None:
        """初始化游戏编排服务（支持注入可控时钟与随机函数以方便确定性测试）。"""
        self.app = app
        self.session = session
        self.clock = clock
        self.random_fn = random_fn
        self.choices_fn = choices_fn
        self.choice_fn = choice_fn
        self.randint_fn = randint_fn
        self.config_repo = ConfigRepository(session)
        self.game_repo = GameRepository(session)
        self.telegram_repo = TelegramRepository(session)
        self.server_repo = ServerRepository(session)
        self.reward_service = CommunityRewardService(app, session)
        self.drop_state = get_or_create_chat_drop_state(app)

    @staticmethod
    def build_reward_options(
        cfg: dict[str, Any], *, tier: RewardTier = "standard"
    ) -> list[RewardOption]:
        """根据后台奖池配置与名次档位构建四类真实资产候选列表。

        - ``grand``（主奖/第 1 名）：积分 1.5 倍、延寿天数与流量包比例适度上浮；
        - ``standard``（常规奖/开宝箱/第 2 名）：按配置原值；
        - ``bronze``（第 3 名及以后完赛奖）：积分与流量包按 0.75 倍梯度缩放，仍保留四类资产资格；
        - ``participation``（轻量参与奖）：仅保留轻量档积分或轻量流量包，防通胀。
        """
        options: list[RewardOption] = []
        pts_min = max(1, int(cfg.get("reward_points_min", 5)))
        pts_max = max(pts_min, int(cfg.get("reward_points_max", 15)))
        if (
            cfg.get("reward_points_enabled", True)
            and int(cfg.get("reward_points_weight", 0)) > 0
        ):
            if tier == "grand":
                scaled_min = max(1, round(pts_min * 1.5))
                scaled_max = max(scaled_min, round(pts_max * 1.5))
            elif tier == "bronze":
                scaled_min = max(1, round(pts_min * 0.75))
                scaled_max = max(scaled_min, round(pts_max * 0.75))
            elif tier == "participation":
                scaled_min = max(1, round(pts_min * 0.5))
                scaled_max = max(scaled_min, round(pts_max * 0.5))
            else:
                scaled_min, scaled_max = pts_min, pts_max
            options.append(
                RewardOption(
                    category=LuckyRewardCategory.POINTS,
                    weight=int(cfg["reward_points_weight"]),
                    label="积分奖励",
                    points_min=scaled_min,
                    points_max=scaled_max,
                    tag=f"points_{tier}",
                )
            )

        # 参与奖仅使用轻量积分或轻量流量包，不发放高价值激活码或长延寿
        if (
            cfg.get("reward_traffic_enabled", True)
            and int(cfg.get("reward_traffic_weight", 0)) > 0
        ):
            base_ratio = float(cfg.get("reward_traffic_ratio", 0.2))
            if tier == "grand":
                ratio = min(5.0, round(base_ratio * 1.5, 2))
            elif tier == "bronze":
                ratio = max(0.05, round(base_ratio * 0.75, 2))
            elif tier == "participation":
                ratio = max(0.05, round(base_ratio * 0.5, 2))
            else:
                ratio = base_ratio
            options.append(
                RewardOption(
                    category=LuckyRewardCategory.TRAFFIC,
                    weight=int(cfg["reward_traffic_weight"]),
                    label="当期流量包",
                    traffic_pack_ratio=ratio,
                    tag=f"traffic_{tier}",
                )
            )

        if tier != "participation":
            if (
                cfg.get("reward_extend_enabled", True)
                and int(cfg.get("reward_extend_weight", 0)) > 0
            ):
                base_days = max(1, int(cfg.get("reward_extend_days", 1)))
                days = max(1, round(base_days * 1.5)) if tier == "grand" else base_days
                options.append(
                    RewardOption(
                        category=LuckyRewardCategory.EXTEND,
                        weight=int(cfg["reward_extend_weight"]),
                        label=f"{days}天延寿",
                        extend_days=days,
                        tag=f"extend_{tier}",
                    )
                )

            if (
                cfg.get("reward_code_signup_enabled", False)
                and int(cfg.get("reward_code_signup_weight", 0)) > 0
            ):
                options.append(
                    RewardOption(
                        category=LuckyRewardCategory.CODE,
                        weight=int(cfg["reward_code_signup_weight"]),
                        label="注册码奖励",
                        code_type="signup",
                        tag="code_signup",
                    )
                )

            if (
                cfg.get("reward_code_renew_enabled", False)
                and int(cfg.get("reward_code_renew_weight", 0)) > 0
            ):
                options.append(
                    RewardOption(
                        category=LuckyRewardCategory.CODE,
                        weight=int(cfg["reward_code_renew_weight"]),
                        label="续期码奖励",
                        code_type="renew",
                        tag="code_renew",
                    )
                )
        return options

    @staticmethod
    def _list_eligible_game_candidates(
        cfg: dict[str, Any], *, webapp_ready: bool
    ) -> list[tuple[GameType, int]]:
        """按配置开关、权重与数独 WebApp 前置依赖返回当前可用玩法及权重列表。"""
        candidates: list[tuple[GameType, int]] = []
        for gtype in (GameType.CHEST, GameType.QUIZ, GameType.BOMB, GameType.SUDOKU):
            if not cfg.get(f"{gtype.value}_enabled", False):
                continue
            weight = int(cfg.get(f"{gtype.value}_weight", 0))
            if weight <= 0:
                continue
            if gtype == GameType.SUDOKU and not webapp_ready:
                continue
            candidates.append((gtype, weight))
        return candidates

    async def _resolve_round_config(self, round_obj: GameRound) -> dict[str, Any]:
        """读取游戏局开局时的配置快照，缺失时回退查询当前系统配置。"""
        cfg = _parse_json_dict(round_obj.config_snapshot_json)
        if not cfg:
            cfg = await self.config_repo.get_chat_drop_games_config()
        return cfg

    def _is_admin_blocked(self, user_id: int, cfg: dict[str, Any]) -> bool:
        """判断指定用户是否因「禁止管理员参与」配置被排除在游戏作答与领奖之外。"""
        admin_ids: set[int] = getattr(
            getattr(self.app, "state", None), "admin_ids", set()
        )
        return (not cfg.get("allow_admin_participate", True)) and (user_id in admin_ids)

    async def _deliver_code_dm(
        self,
        *,
        user_id: int,
        title: str,
        server_name: str,
        code_type: str,
        code_value: str,
        expires_at: datetime,
    ) -> tuple[bool, str | None]:
        """统一通过私聊直发激活码明文并显式跳过站内收件箱兜底（严守 ADR-0005）。"""
        code_name = "注册码" if code_type == "signup" else "续期码"
        exp_str = format_local(expires_at, "%Y-%m-%d")
        dm_text = TelegramMessage.render_markdown(t"""\
            🎁 **{title}·{code_name}！**
            服务器: {server_name}
            类型: {code_name}
            代码: `{code_value}`
            有效期至: {exp_str}
            请妥善保管！""")
        client = getattr(getattr(self.app, "state", None), "telethon_client", None)
        return await NotificationService(self.app).deliver_direct_dm(
            user_id=user_id,
            message=dm_text,
            parse_mode="markdown",
            client=client,
            skip_inbox_fallback=True,
        )

    async def get_effective_games_status(
        self, cfg: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """计算模块、各玩法与四类奖池基于 ADR-0004 和 WebApp 配置的实时有效可用状态。"""
        resolved_cfg = cfg or await self.config_repo.get_chat_drop_games_config()
        master_enabled = bool(resolved_cfg["enable_chat_drop_games"])
        points_master = await self.config_repo.is_points_enabled()
        traffic_master = await self.config_repo.is_traffic_enabled()
        webapp_ready = is_sudoku_webapp_configured()

        standard_options = self.build_reward_options(resolved_cfg, tier="standard")
        has_any_reward = await self.reward_service.has_any_system_reward_available(
            standard_options
        )
        playable_games = [
            gtype.value
            for gtype, _ in self._list_eligible_game_candidates(
                resolved_cfg, webapp_ready=webapp_ready
            )
        ]

        effective_available = bool(
            master_enabled and has_any_reward and bool(playable_games)
        )
        reason = ""
        if not master_enabled:
            reason = "聊天掉落与限时小游戏总开关未开启。"
        elif not has_any_reward:
            reason = "当前系统开关与奖池配置下没有任何可发放的奖励，模块暂不触发。"
        elif not playable_games:
            reason = "当前没有已启用且权重大于 0 的可用玩法。"

        return {
            "master_enabled": master_enabled,
            "effective_available": effective_available,
            "unavailable_reason": reason,
            "has_any_reward": has_any_reward,
            "points_master_enabled": points_master,
            "traffic_master_enabled": traffic_master,
            "sudoku_webapp_configured": webapp_ready,
            "playable_games": playable_games,
        }

    async def _send_or_edit_card(
        self,
        round_obj: GameRound,
        text: str,
        *,
        buttons: Any = None,
        clear_buttons: bool = False,
        file: Any = None,
        force: bool = False,
    ) -> int | None:
        """发送或节流原地编辑主群游戏卡片，防高频更新触发 Telegram 限流。

        Args:
            round_obj: 当前游戏局 ORM 对象（首次发送后会回写 ``message_id``）。
            text: Markdown 格式卡片正文。
            buttons: 可选内联按钮布局；``clear_buttons=True`` 时忽略。
            clear_buttons: 为 ``True`` 时显式清除原消息按钮（结榜/取消时使用）。
            file: 可选附带图片或媒体文件（如猜片剧照、数独盘面预览）。
            force: 为 ``True`` 时跳过 1.5s 节流间隔立即编辑（阶段推进/结榜必传）。

        Returns:
            主群游戏卡片的 Telegram 消息 ID；发送失败或无客户端时返回当前值或 ``None``。

        副作用：调用 Telethon 群发或编辑消息，更新 ``round_obj.message_id`` 与内存节流时间戳。
        """
        client = getattr(getattr(self.app, "state", None), "telethon_client", None)
        if client is None:
            return round_obj.message_id

        if round_obj.message_id is None:
            send_kwargs: dict[str, Any] = {
                "buttons": buttons,
                "parse_mode": "markdown",
            }
            if file is not None:
                send_kwargs["file"] = file
            if round_obj.topic_id is not None:
                send_kwargs["reply_to"] = round_obj.topic_id
            try:
                sent = await client.send_message(round_obj.chat_id, text, **send_kwargs)
                msg_id = getattr(sent, "id", None)
                if isinstance(msg_id, int):
                    round_obj.message_id = msg_id
                    self.drop_state.last_card_edit_at[round_obj.id] = time.monotonic()
                return round_obj.message_id
            except (errors.FloodWaitError, errors.RPCError) as exc:
                logger.warning("发送游戏局 {} 主群卡片失败: {}", round_obj.id, exc)
                return None

        now_mono = time.monotonic()
        last_edit = self.drop_state.last_card_edit_at.get(round_obj.id, 0.0)
        if not force and (now_mono - last_edit) < CARD_EDIT_THROTTLE_SECONDS:
            return round_obj.message_id

        edit_kwargs: dict[str, Any] = {
            "clear_buttons": clear_buttons,
            "parse_mode": "markdown",
        }
        if not clear_buttons and buttons is not None:
            edit_kwargs["buttons"] = buttons
        if file is not None:
            edit_kwargs["file"] = file
        try:
            await client.edit_message(
                round_obj.chat_id,
                round_obj.message_id,
                text,
                **edit_kwargs,
            )
            self.drop_state.last_card_edit_at[round_obj.id] = now_mono
        except errors.MessageNotModifiedError:
            pass
        except (
            errors.FloodWaitError,
            errors.MessageIdInvalidError,
            errors.MessageEditTimeExpiredError,
            errors.RPCError,
        ) as exc:
            logger.warning("原地编辑游戏局 {} 卡片失败: {}", round_obj.id, exc)
        return round_obj.message_id

    async def _grant_and_record_award(
        self,
        *,
        round_obj: GameRound,
        user_id: int,
        rank: int,
        tier: RewardTier,
        cfg: dict[str, Any],
        elapsed_seconds: float | None = None,
    ) -> tuple[GrantedReward, GameAwardRecord | None]:
        """执行单名获奖者的动态资产发放、私聊激活码投递（ADR-0005）与持久化落库。

        Args:
            round_obj: 当前结算的游戏局对象。
            user_id: 获奖 Telegram 用户 ID。
            rank: 本局获奖名次（从 1 开始）。
            tier: 奖励档位（``grand`` / ``standard`` / ``bronze`` / ``participation``）。
            cfg: 本局生效的游戏配置字典。
            elapsed_seconds: 可选解题耗时（秒，数独专用）。

        Returns:
            ``(GrantedReward, GameAwardRecord | None)``；若用户个体奖池为空则返回未发放结果且不写库。

        副作用：修改用户积分/媒体账号/激活码表，写入获奖记录；激活码私聊失败时登记 24h 待补领。
        """
        round_id = round_obj.id
        game_type = round_obj.game_type
        now = self.clock()
        options = self.build_reward_options(cfg, tier=tier)
        # 确保 Telegram 用户表存在记录以满足外键约束
        await self.telegram_repo.get_or_create(user_id)
        granted = await self.reward_service.grant_random_from_options(
            user_id,
            options,
            now=now,
            choices_fn=self.choices_fn,
            choice_fn=self.choice_fn,
            randint_fn=self.randint_fn,
            log_context_prefix=f"限时小游戏({GAME_TYPE_LABELS.get(game_type, game_type)})",
        )
        # grant_extend / grant_traffic_pack 内部 end_clean_read_tx() 会回滚只读快照并使同会话
        # ORM 对象属性过期，发奖后必须立即刷新 round_obj，防止后续属性读取触发 MissingGreenlet
        await self.session.refresh(round_obj)
        if not granted.granted or granted.category is None:
            return granted, None

        claim_status = GameAwardClaimStatus.DELIVERED
        claim_expires_at: datetime | None = None

        # 激活码严守 ADR-0005：主群绝不暴露明文，明文经私聊直发且跳过站内收件箱；失败则转为限时补领
        if (
            granted.category == LuckyRewardCategory.CODE
            and granted.code_value
            and granted.code_expires_at is not None
        ):
            game_title = GAME_TYPE_LABELS.get(game_type, "限时小游戏")
            ok, err = await self._deliver_code_dm(
                user_id=user_id,
                title=f"{game_title}",
                server_name=granted.server_name,
                code_type=granted.code_type or "signup",
                code_value=granted.code_value,
                expires_at=granted.code_expires_at,
            )
            if not ok:
                logger.warning(
                    "向用户 {} 私聊下发游戏激活码失败（转为 24h 补领）: {}",
                    user_id,
                    err,
                )
                claim_status = GameAwardClaimStatus.PENDING_CLAIM
                claim_expires_at = now + timedelta(hours=CODE_CLAIM_TTL_HOURS)

        award = await self.game_repo.create_award(
            round_id=round_id,
            user_id=user_id,
            rank=rank,
            reward_category=granted.category.value,
            reward_label=granted.label,
            reward_summary=granted.summary_text,
            points_delta=granted.points_delta,
            extend_days=granted.extend_days,
            traffic_added_bytes=granted.traffic_added_bytes,
            elapsed_seconds=elapsed_seconds,
            server_id=granted.server_id,
            media_id=granted.media_id or None,
            active_code_id=granted.code_id,
            claim_status=claim_status,
            claim_expires_at=claim_expires_at,
            created_at=now,
        )
        return granted, award

    @staticmethod
    def _format_ungranted_hint(granted: GrantedReward) -> str:
        """根据发奖失败原因区分「上游媒体服异常」与「个体账号无资格空奖池」提示文案。"""
        if granted.upstream_error:
            return "媒体服务器暂时异常，发奖未成功（不消耗今日获奖次数）。"
        return "本局暂无符合你当前账号资格的奖励（不消耗每日次数）。"

    def _build_pending_claim_buttons(
        self, awards: Sequence[GameAwardRecord]
    ) -> list[list[Any]]:
        """为本局中私聊失败的激活码获奖记录构造「补领激活码」内联按钮行。"""
        rows: list[list[Any]] = []
        for award in awards:
            if (
                award.claim_status == GameAwardClaimStatus.PENDING_CLAIM
                and award.active_code_id is not None
            ):
                rows.append(
                    [
                        Button.inline(
                            f"📩 补领激活码 (#{award.id})",
                            data=f"game:claim:{award.id}".encode(),
                        )
                    ]
                )
        return rows

    @staticmethod
    def _format_pending_claim_note(award: GameAwardRecord) -> str:
        """统一格式化私聊未送达激活码的补领提示尾巴。"""
        if award.claim_status == GameAwardClaimStatus.PENDING_CLAIM:
            return "（私聊未送达，请先私聊 Bot 发送 /start 后点下方按钮补领）"
        return ""

    def _schedule_memory_date_job(
        self,
        *,
        job_id: str,
        run_date: datetime,
        func: Callable[..., Any],
        args: list[Any],
    ) -> None:
        """向 APScheduler 内存 JobStore 登记单次定时任务（兼容不支持 jobstore 的测试替身）。"""
        scheduler = getattr(getattr(self.app, "state", None), "scheduler", None)
        if scheduler is None:
            return
        try:
            scheduler.add_job(
                func,
                "date",
                run_date=run_date,
                args=args,
                id=job_id,
                replace_existing=True,
                jobstore="memory",
                misfire_grace_time=None,
            )
        except Exception:  # pylint: disable=broad-exception-caught
            with contextlib.suppress(Exception):
                scheduler.add_job(
                    func,
                    "date",
                    run_date=run_date,
                    args=args,
                    id=job_id,
                    replace_existing=True,
                    misfire_grace_time=None,
                )

    def _schedule_timeout_job(self, round_obj: GameRound) -> None:
        """向 APScheduler 内存 JobStore 登记单局超时结算任务。"""
        self._schedule_memory_date_job(
            job_id=game_timeout_job_id(round_obj.id),
            run_date=round_obj.expires_at,
            func=run_game_round_timeout,
            args=[self.app, round_obj.id],
        )

    def _render_chest_card(
        self,
        round_obj: GameRound,
        state: dict[str, Any],
        awards: Sequence[GameAwardRecord],
        *,
        ended_reason: str | None = None,
    ) -> tuple[str, list[list[Any]] | None]:
        """渲染「拼手气开宝箱」进行中或结榜后的主群 Markdown 卡片与按钮布局。"""
        total_slots = int(state.get("total_slots", 5))
        claimed_names: dict[str, str] = state.get("winner_names", {})
        claimed_count = len(awards)
        remaining = max(0, total_slots - claimed_count)

        best_award_id: int | None = None
        if ended_reason is not None:
            points_awards = [a for a in awards if a.points_delta > 0]
            if points_awards:
                best_award_id = max(
                    points_awards, key=lambda a: (a.points_delta, -a.id)
                ).id

        lines: list[str] = []
        if ended_reason is None:
            exp_str = format_local(round_obj.expires_at, "%H:%M:%S")
            lines.append("🎁 **【限时小游戏 · 拼手气开宝箱】**")
            lines.append(
                f"宝箱已空投！限量 **{total_slots}** 份，剩余 **{remaining}** 份（截止 `{exp_str}`）。"
            )
            lines.append("点击下方按钮拼手气领取，每人限领 1 份！")
        else:
            lines.append(
                TelegramMessage.render_markdown(
                    t"🎁 **【拼手气开宝箱 · {ended_reason}】**"
                )
            )
            lines.append(f"共被领取 **{claimed_count}/{total_slots}** 份奖励：")

        if awards:
            lines.append("")
            for idx, award in enumerate(awards, start=1):
                uname = claimed_names.get(str(award.user_id)) or str(award.user_id)
                crown = " 👑手气最佳" if award.id == best_award_id else ""
                pending_note = self._format_pending_claim_note(award)
                lines.append(
                    TelegramMessage.render_markdown(
                        t"{idx}. [{uname}](tg://user?id={award.user_id}) — **{award.reward_summary}**{crown}{pending_note}"
                    )
                )
        elif ended_reason is not None:
            lines.append("本局无人领取，宝箱已自动消散。")

        buttons: list[list[Any]] = []
        if ended_reason is None and remaining > 0:
            buttons.append(
                [
                    Button.inline(
                        f"🎁 抢宝箱 ({remaining}/{total_slots})",
                        data=f"game:chest:{round_obj.id}".encode(),
                    )
                ]
            )
        buttons.extend(self._build_pending_claim_buttons(awards))
        return "\n".join(lines), (buttons or None)

    def _schedule_quiz_stage_jobs(
        self, round_obj: GameRound, duration_seconds: int
    ) -> None:
        """为影视片库竞猜登记第 2、3 阶段渐进线索定时任务（挂载在内存 JobStore）。"""
        stage2_offset = max(10, min(40, duration_seconds // 3))
        stage3_offset = max(stage2_offset + 10, min(80, (duration_seconds * 2) // 3))
        if stage3_offset >= duration_seconds:
            return
        for stage, offset in ((2, stage2_offset), (3, stage3_offset)):
            self._schedule_memory_date_job(
                job_id=game_stage_job_id(round_obj.id, stage),
                run_date=round_obj.started_at + timedelta(seconds=offset),
                func=run_game_quiz_stage,
                args=[self.app, round_obj.id, stage],
            )

    def _render_quiz_card(
        self,
        round_obj: GameRound,
        state: dict[str, Any],
        awards: Sequence[GameAwardRecord],
        *,
        ended_reason: str | None = None,
    ) -> tuple[str, list[list[Any]] | None]:
        """渲染「影视片库竞猜」各阶段进行中或结榜揭晓卡片（全部动态字段经 t-string 转义）。"""
        stage = int(state.get("stage", 1))
        media_type = str(state.get("media_type_label") or "影视")
        year = state.get("year")
        genres = [str(g) for g in (state.get("genres") or [])]
        overview = str(state.get("masked_overview") or "")
        people = [str(p) for p in (state.get("people") or [])]
        title_hint = str(state.get("title_hint") or "")
        title = str(state.get("title") or "")
        original_title = str(state.get("original_title") or "")
        max_attempts = int(state.get("max_attempts", 5))

        meta_parts = [f"类型：{media_type}"]
        if year:
            meta_parts.append(f"年份：{year}")
        if genres:
            meta_parts.append(f"题材：{' / '.join(genres)}")
        meta_line = " · ".join(meta_parts)

        lines: list[str] = []
        if ended_reason is None:
            exp_str = format_local(round_obj.expires_at, "%H:%M:%S")
            lines.append(f"🎬 **【限时小游戏 · 影视片库竞猜（线索 {stage}/3）】**")
            lines.append(TelegramMessage.render_markdown(t"{meta_line}"))
            if stage >= 2:
                if overview:
                    lines.append(
                        TelegramMessage.render_markdown(t"📝 简介：{overview}")
                    )
                if people:
                    people_text = " / ".join(people)
                    lines.append(
                        TelegramMessage.render_markdown(t"🎭 演职员：{people_text}")
                    )
            if stage >= 3 and title_hint:
                lines.append(
                    TelegramMessage.render_markdown(t"🔎 片名提示：**{title_hint}**")
                )
            lines.append("")
            lines.append(
                f"直接在群内发送片名抢答（支持中/英文原名，每人限猜 {max_attempts} 次，截止 `{exp_str}`）！"
            )
        else:
            lines.append(
                TelegramMessage.render_markdown(
                    t"🎬 **【影视片库竞猜 · {ended_reason}】**"
                )
            )
            if original_title and original_title != title:
                lines.append(
                    TelegramMessage.render_markdown(
                        t"正确答案：《**{title}**》 ({original_title})"
                    )
                )
            else:
                lines.append(
                    TelegramMessage.render_markdown(t"正确答案：《**{title}**》")
                )
            lines.append(TelegramMessage.render_markdown(t"{meta_line}"))
            winner_uid = state.get("winner_user_id")
            winner_name = state.get("winner_name") or (
                str(winner_uid) if winner_uid else ""
            )
            if winner_uid:
                if awards:
                    award = awards[0]
                    pending_note = self._format_pending_claim_note(award)
                    lines.append(
                        TelegramMessage.render_markdown(
                            t"🏆 恭喜 [{winner_name}](tg://user?id={winner_uid}) 率先猜中，获得 **{award.reward_summary}**！{pending_note}"
                        )
                    )
                else:
                    no_reward_note = str(state.get("winner_no_reward_note") or "")
                    lines.append(
                        TelegramMessage.render_markdown(
                            t"🏆 恭喜 [{winner_name}](tg://user?id={winner_uid}) 率先猜中！{no_reward_note}"
                        )
                    )
            else:
                lines.append("本局无人猜中，下次加油！")

        buttons = self._build_pending_claim_buttons(awards) if ended_reason else []
        return "\n".join(lines), (buttons or None)

    @staticmethod
    def _format_user_mentions(user_ids: Sequence[int], names: dict[str, str]) -> str:
        """将用户 ID 列表格式化为经过 Markdown 安全转义的 Telegram 提及串。"""
        return "、".join(
            TelegramMessage.render_markdown(
                t"[{names.get(str(uid)) or str(uid)}](tg://user?id={uid})"
            )
            for uid in user_ids
        )

    def _render_bomb_card(
        self,
        round_obj: GameRound,
        state: dict[str, Any],
        awards: Sequence[GameAwardRecord],
        *,
        ended_reason: str | None = None,
    ) -> tuple[str, list[list[Any]] | None]:
        """渲染「数字炸弹」进行中或结榜后的主群 Markdown 卡片（遵循 ADR-0004 积分文案裁剪）。"""
        low = int(state.get("low", 1))
        high = int(state.get("high", 100))
        bomb = int(state.get("bomb", 1))
        safe_count = int(state.get("safe_count", 0))
        recent_logs: list[str] = state.get("recent_logs") or []
        names: dict[str, str] = state.get("participant_names") or {}
        # 遵循 ADR-0004：关闭全局积分开关时，严禁在群文案中暴露「不扣分 / 不扣积分」等积分话术
        points_on = ConfigRepository.is_points_enabled_from_cache()
        no_penalty_rule = "踩雷不扣分" if points_on else "踩雷仅趣味出局"
        exploded_suffix = "（趣味出局，不扣积分）" if points_on else "（趣味出局）"

        lines: list[str] = []
        if ended_reason is None:
            exp_str = format_local(round_obj.expires_at, "%H:%M:%S")
            lines.append("💣 **【限时小游戏 · 数字炸弹】**")
            lines.append(
                f"当前安全区间：**`{low} ~ {high}`**（已安全报数 {safe_count} 次，截止 `{exp_str}`）"
            )
            lines.append(
                f"直接在群内发送纯数字缩窄区间！禁止同一人连报，{no_penalty_rule}；逼至仅剩炸弹直接「排雷绝杀」！"
            )
            if recent_logs:
                lines.append("")
                lines.append("最近动态：")
                lines.extend(recent_logs[-3:])
        else:
            lines.append(
                TelegramMessage.render_markdown(t"💣 **【数字炸弹 · {ended_reason}】**")
            )
            lines.append(f"本局炸弹数字：**`{bomb}`**（共安全报数 {safe_count} 次）")
            exploded_uid = state.get("exploded_user_id")
            if exploded_uid:
                exp_name = names.get(str(exploded_uid)) or str(exploded_uid)
                lines.append(
                    TelegramMessage.render_markdown(
                        t"💥 [{exp_name}](tg://user?id={exploded_uid}) 不幸踩中炸弹{exploded_suffix}！"
                    )
                )
            defuser_uid = state.get("defuser_user_id")
            if defuser_uid:
                def_name = names.get(str(defuser_uid)) or str(defuser_uid)
                lines.append(
                    TelegramMessage.render_markdown(
                        t"🎯 [{def_name}](tg://user?id={defuser_uid}) 精准将区间逼至唯一炸弹，达成 **排雷绝杀**！"
                    )
                )

            empty_pool_ids: list[int] = state.get("empty_pool_user_ids") or []
            upstream_error_ids: list[int] = state.get("upstream_error_user_ids") or []
            if awards:
                lines.append("")
                lines.append("🏆 获奖名单：")
                for award in awards:
                    uname = names.get(str(award.user_id)) or str(award.user_id)
                    role = "主奖" if award.rank == 1 else "参与奖"
                    pending_note = self._format_pending_claim_note(award)
                    lines.append(
                        TelegramMessage.render_markdown(
                            t"- [{role}] [{uname}](tg://user?id={award.user_id}) — **{award.reward_summary}**{pending_note}"
                        )
                    )
            elif not empty_pool_ids and not upstream_error_ids:
                lines.append("本局无获奖记录。")

            # 若有胜者或参与者因个体奖池为空未获发奖，按 US #26 明确友好提示且不扣今日次数
            if empty_pool_ids:
                mentions = self._format_user_mentions(empty_pool_ids, names)
                lines.append(
                    f"ℹ️ {mentions} 当前暂无符合账号资格的可用奖励，本次不消耗今日获奖次数。"
                )
            # 若因上游媒体服务器异常导致发奖失败，按 US #31 明确区分故障提示而非误报无资格
            if upstream_error_ids:
                err_mentions = self._format_user_mentions(upstream_error_ids, names)
                lines.append(
                    f"⚠️ {err_mentions} 因媒体服务器暂时异常未能发奖，本次不消耗今日获奖次数。"
                )

        buttons = self._build_pending_claim_buttons(awards) if ended_reason else []
        return "\n".join(lines), (buttons or None)

    def _render_sudoku_card(
        self,
        round_obj: GameRound,
        state: dict[str, Any],
        awards: Sequence[GameAwardRecord],
        *,
        ended_reason: str | None = None,
    ) -> tuple[str, list[list[Any]] | None]:
        """渲染「数独挑战」主群卡片（含 Mini App 跳转深链按钮与实时完赛榜单）。"""
        diff = str(state.get("difficulty") or "easy")
        diff_label = SUDOKU_DIFFICULTY_LABELS.get(diff, diff)
        max_winners = max(1, int(state.get("max_winners", 3)))
        names: dict[str, str] = state.get("winner_names") or {}

        lines: list[str] = []
        if ended_reason is None:
            exp_str = format_local(round_obj.expires_at, "%H:%M:%S")
            lines.append(f"🧩 **【限时小游戏 · 数独挑战（{diff_label}）】**")
            lines.append(
                f"前 **{max_winners}** 名在小程序内完成 9×9 数独并提交的成员按名次梯度获奖（截止 `{exp_str}`）！"
            )
            lines.append(f"当前已完赛：**{len(awards)}/{max_winners}**")
        else:
            lines.append(
                TelegramMessage.render_markdown(
                    t"🧩 **【数独挑战（{diff_label}）· {ended_reason}】**"
                )
            )
            lines.append(f"本局共 **{len(awards)}/{max_winners}** 人完赛获奖：")

        if awards:
            lines.append("")
            for award in awards:
                uname = names.get(str(award.user_id)) or str(award.user_id)
                sec_str = (
                    f"（用时 {award.elapsed_seconds:.1f}s）"
                    if award.elapsed_seconds is not None
                    else ""
                )
                pending_note = self._format_pending_claim_note(award)
                lines.append(
                    TelegramMessage.render_markdown(
                        t"第 {award.rank} 名：[{uname}](tg://user?id={award.user_id}){sec_str} — **{award.reward_summary}**{pending_note}"
                    )
                )
        elif ended_reason is not None:
            lines.append("本局限时内无人解出，下次继续挑战！")

        buttons: list[list[Any]] = []
        if ended_reason is None:
            deep_link = build_sudoku_deep_link(round_obj.id)
            if deep_link:
                buttons.append([Button.url("🧩 打开小程序解题", deep_link)])
        buttons.extend(self._build_pending_claim_buttons(awards))
        return "\n".join(lines), (buttons or None)

    async def _prepare_round_payload(
        self,
        game_type: GameType,
        cfg: dict[str, Any],
    ) -> tuple[dict[str, Any], int, bytes | None] | None:
        """为指定玩法准备初始状态字典、超时秒数及可选初始图片字节；返回 ``None`` 表示需回退其他玩法。"""
        if game_type == GameType.CHEST:
            return (
                {
                    "total_slots": max(1, int(cfg["chest_slots"])),
                    "winner_names": {},
                },
                max(15, int(cfg["chest_duration_seconds"])),
                None,
            )
        if game_type == GameType.QUIZ:
            media_clients: dict[int, Any] = (
                getattr(getattr(self.app, "state", None), "media_clients", None) or {}
            )
            tmdb_client = getattr(getattr(self.app, "state", None), "tmdb_client", None)
            servers = await self.server_repo.get_all_enabled()
            candidate = await pick_quiz_media_candidate(
                servers=servers,
                media_clients=media_clients,
                allowed_server_ids=cfg.get("quiz_server_ids") or [],
                tmdb_client=tmdb_client,
                choice_fn=self.choice_fn,
            )
            if candidate is None:
                return None
            state: dict[str, Any] = {
                "server_id": candidate.server_id,
                "server_name": candidate.server_name,
                "item_id": candidate.item_id,
                "title": candidate.title,
                "original_title": candidate.original_title,
                "accepted_titles": candidate.accepted_titles,
                "media_type_label": candidate.media_type_label,
                "year": candidate.year,
                "genres": candidate.genres,
                "masked_overview": mask_overview(
                    candidate.overview, candidate.accepted_titles
                ),
                "people": candidate.people,
                "title_hint": build_title_mask_hint(candidate.title),
                "stage": 1,
                "max_attempts": max(1, int(cfg.get("quiz_max_attempts", 5))),
                "attempts": {},
            }
            return (
                state,
                max(30, int(cfg["quiz_duration_seconds"])),
                candidate.image_bytes,
            )
        if game_type == GameType.BOMB:
            max_num = max(10, int(cfg.get("bomb_max_number", 100)))
            bomb_num = self.randint_fn(1, max_num)
            return (
                {
                    "low": 1,
                    "high": max_num,
                    "bomb": bomb_num,
                    "safe_count": 0,
                    "last_guesser_id": None,
                    "safe_participant_ids": [],
                    "participant_names": {},
                    "recent_logs": [],
                    "participation_reward": bool(
                        cfg.get("bomb_participation_reward", True)
                    ),
                },
                max(20, int(cfg.get("bomb_duration_seconds", 120))),
                None,
            )
        if game_type == GameType.SUDOKU:
            if not is_sudoku_webapp_configured():
                return None
            difficulty = str(cfg.get("sudoku_difficulty") or "easy")
            generated = generate_unique_sudoku(difficulty=difficulty)
            preview = render_sudoku_preview_image(generated.puzzle)
            return (
                {
                    "puzzle": generated.puzzle,
                    "solution": generated.solution,
                    "difficulty": generated.difficulty,
                    "max_winners": max(1, int(cfg.get("sudoku_max_winners", 3))),
                    "min_solve_seconds": max(
                        1, int(cfg.get("sudoku_min_solve_seconds", 8))
                    ),
                    "winner_names": {},
                    "first_viewed_at": {},
                },
                max(60, int(cfg.get("sudoku_duration_seconds", 300))),
                preview.getvalue(),
            )
        return None

    async def _send_initial_round_card(
        self,
        round_obj: GameRound,
        state: dict[str, Any],
        initial_image_bytes: bytes | None = None,
    ) -> None:
        """发送新开启游戏局的主群首张卡片并持久化消息 ID。"""
        if round_obj.game_type == GameType.CHEST:
            text, buttons = self._render_chest_card(round_obj, state, [])
            await self._send_or_edit_card(round_obj, text, buttons=buttons, force=True)
        elif round_obj.game_type == GameType.QUIZ:
            text, buttons = self._render_quiz_card(round_obj, state, [])
            file_obj = (
                await asyncio.to_thread(
                    render_quiz_image,
                    initial_image_bytes,
                    blur_radius=18.0,
                    filename="quiz_stage1.jpg",
                )
                if initial_image_bytes
                else None
            )
            await self._send_or_edit_card(
                round_obj, text, buttons=buttons, file=file_obj, force=True
            )
        elif round_obj.game_type == GameType.BOMB:
            text, buttons = self._render_bomb_card(round_obj, state, [])
            await self._send_or_edit_card(round_obj, text, buttons=buttons, force=True)
        elif round_obj.game_type == GameType.SUDOKU:
            text, buttons = self._render_sudoku_card(round_obj, state, [])
            file_obj: Any = None
            if initial_image_bytes:
                import io

                file_obj = io.BytesIO(initial_image_bytes)
                file_obj.name = "sudoku_preview.png"
            await self._send_or_edit_card(
                round_obj, text, buttons=buttons, file=file_obj, force=True
            )

    async def start_round(
        self,
        requested_type: GameType | None,
        *,
        trigger_source: Literal["chat_drop", "manual"],
        topic_id: int | None,
        triggered_by_user_id: int | None,
    ) -> tuple[bool, str, GameRound | None]:
        """原子开启一局限时小游戏（支持指定玩法或按权重随机抽取加失败自动回退）。

        Args:
            requested_type: 指定玩法类型；为 ``None`` 时按后台权重随机抽取并支持准备失败自动回退。
            trigger_source: 触发来源（``"chat_drop"`` 聊天掉落或 ``"manual"`` 管理员手动）。
            topic_id: 投放的目标 Forum Topic ID（普通群为 ``None``）。
            triggered_by_user_id: 触发本次开局的 Telegram 用户或管理员 ID。

        Returns:
            ``(success, message, round_obj)`` 三元组；开局失败时 ``round_obj`` 为 ``None``。

        副作用：在互斥锁内创建 ``GameRound``、发送主群开局卡片、登记内存定时任务并置位活跃局标记。
        """
        settings = get_settings()
        chat_id = int(settings.telegram_chat_id)
        async with self.drop_state.round_lock:
            cfg = await self.config_repo.get_chat_drop_games_config()
            if not cfg["enable_chat_drop_games"]:
                return False, "聊天掉落与限时小游戏功能未开启。", None

            existing = await self.game_repo.get_active_round(chat_id)
            if existing is not None and self.clock() >= existing.expires_at:
                # 超时任务丢失时自动补做结算，避免残留局永久阻塞新开局
                await self._settle_timeout_locked(existing)
                existing = None
            if existing is not None:
                self.drop_state.has_active_round = True
                title = GAME_TYPE_LABELS.get(existing.game_type, existing.game_type)
                return (
                    False,
                    f"当前已有进行中的游戏局（{title}），请等待结束后再开新局。",
                    None,
                )

            standard_options = self.build_reward_options(cfg, tier="standard")
            if not await self.reward_service.has_any_system_reward_available(
                standard_options
            ):
                return (
                    False,
                    "当前系统开关与奖池配置下没有任何可用奖励，无法开局。",
                    None,
                )

            webapp_ready = is_sudoku_webapp_configured()
            candidates: list[tuple[GameType, int]] = []
            if requested_type is not None:
                if requested_type == GameType.SUDOKU and not webapp_ready:
                    return (
                        False,
                        "当前站点未配置 telegram_webapp_url，数独玩法已自动禁用。",
                        None,
                    )
                if not cfg.get(f"{requested_type.value}_enabled", False):
                    return (
                        False,
                        f"玩法「{GAME_TYPE_LABELS.get(requested_type, requested_type.value)}」未启用。",
                        None,
                    )
                candidates.append((requested_type, 1))
            else:
                candidates = self._list_eligible_game_candidates(
                    cfg, webapp_ready=webapp_ready
                )

            if not candidates:
                return False, "当前没有可用的已启用玩法。", None

            chosen_type: GameType | None = None
            prepared_state: dict[str, Any] | None = None
            initial_image_bytes: bytes | None = None
            duration_seconds = 60

            # 若某个玩法准备阶段失败（如猜片无可用片源），从候选中移除并回退尝试其他已启用玩法
            remaining = list(candidates)
            while remaining:
                picked_type, _ = self.choices_fn(
                    remaining, [item[1] for item in remaining]
                )[0]
                remaining = [item for item in remaining if item[0] != picked_type]
                prepared = await self._prepare_round_payload(picked_type, cfg)
                if prepared is not None:
                    chosen_type = picked_type
                    prepared_state, duration_seconds, initial_image_bytes = prepared
                    break

            if chosen_type is None or prepared_state is None:
                return False, "所有已启用玩法均暂不可用，本次开局已跳过。", None

            now = self.clock()
            expires_at = now + timedelta(seconds=duration_seconds)
            round_obj = await self.game_repo.create_round(
                game_type=chosen_type.value,
                trigger_source=trigger_source,
                chat_id=chat_id,
                topic_id=topic_id,
                state_json=json.dumps(prepared_state, ensure_ascii=False),
                config_snapshot_json=json.dumps(cfg, ensure_ascii=False),
                triggered_by_user_id=triggered_by_user_id,
                started_at=now,
                expires_at=expires_at,
            )
            self.drop_state.has_active_round = True
            if initial_image_bytes is not None and chosen_type == GameType.QUIZ:
                self.drop_state.quiz_images[round_obj.id] = initial_image_bytes
            # 先登记超时任务再发卡片，保证发送阶段出错时本局仍会按时收口
            self._schedule_timeout_job(round_obj)
            try:
                await self._send_initial_round_card(
                    round_obj, prepared_state, initial_image_bytes=initial_image_bytes
                )
            except Exception as exc:  # pylint: disable=broad-exception-caught
                logger.exception("发送游戏局 {} 开局卡片失败，已取消本局", round_obj.id)
                await self._abort_unsent_round_locked(round_obj)
                return False, f"开局卡片发送失败，本局已取消：{exc}", None
            await self.game_repo.save_round(round_obj)
            if chosen_type == GameType.QUIZ:
                self._schedule_quiz_stage_jobs(round_obj, duration_seconds)
            bucket = self.drop_state.get_topic_bucket(topic_id)
            bucket.last_triggered_at = now
            # 仅重置当前开局所在话题（含 General 话题 None），绝不误清其他话题已累计进度
            bucket.reset_counter()
            title = GAME_TYPE_LABELS.get(chosen_type, chosen_type.value)
            return True, f"已开启限时小游戏：**{title}**！", round_obj

    async def handle_group_message(
        self,
        *,
        user_id: int,
        username: str,
        text: str,
        topic_id: int | None,
        is_ignored_keyword: bool,
        is_flood_spam: bool = False,
    ) -> str | None:
        """处理主群文本消息：有进行中局时路由同话题作答，无局时按话题隔离更新内存掉落计数。

        热路径优化：当内存标记无活跃局时直接从配置缓存读取开关与阈值，常规群消息零数据库查询。

        Args:
            user_id: 发言 Telegram 用户 ID。
            username: 发言者展示名称。
            text: 已去除首尾空白的消息正文。
            topic_id: Forum Topic ID（普通群为 ``None``）。
            is_ignored_keyword: 是否命中群聊水贴过滤词表。
            is_flood_spam: 是否已被 ``ScoreService`` 防刷屏检测判定为连续刷屏消息。

        Returns:
            若需向发言者回复 10 秒自毁的短纠错提示，返回提示文本；否则返回 ``None``。
        """
        if self.drop_state.has_active_round:
            chat_id = int(get_settings().telegram_chat_id)
            active_round = await self.game_repo.get_active_round(chat_id)
            if active_round is not None:
                # 话题群严格按 topic_id 隔离，避免其他业务话题发言误触进行中游戏局
                if active_round.topic_id != topic_id:
                    return None
                return await self._handle_active_round_message(
                    active_round,
                    user_id=user_id,
                    username=username,
                    text=text,
                )
            self.drop_state.has_active_round = False

        # 热路径直接读取缓存配置，模块关闭或常规聊天累计阶段绝不查库
        cfg = ConfigRepository.get_chat_drop_games_config_from_cache()
        if not cfg["enable_chat_drop_games"]:
            return None

        allowed_topics: list[int] = cfg["allowed_topic_ids"]
        if allowed_topics and (topic_id is None or topic_id not in allowed_topics):
            return None

        bucket = self.drop_state.get_topic_bucket(topic_id)
        # 水贴关键词、防刷屏触发消息、长度 < 2 的单字水贴或同一人在当前话题连续有效发言不计入进度
        if (
            is_ignored_keyword
            or is_flood_spam
            or len(text.strip()) < 2
            or bucket.last_counted_user_id == user_id
        ):
            return None

        now = self.clock()
        cooldown_minutes = int(cfg["cooldown_minutes"])
        if (
            self.drop_state.last_round_ended_at is not None
            and cooldown_minutes > 0
            and (now - self.drop_state.last_round_ended_at)
            < timedelta(minutes=cooldown_minutes)
        ):
            return None

        bucket.valid_message_count += 1
        bucket.active_user_ids.add(user_id)
        bucket.last_counted_user_id = user_id

        if len(bucket.active_user_ids) < int(cfg["min_active_users"]):
            return None
        if bucket.valid_message_count < int(cfg["min_messages"]):
            return None

        hit_guarantee = bucket.valid_message_count >= int(cfg["max_messages"])
        hit_prob = self.random_fn() < float(cfg["trigger_probability"])
        if not (hit_guarantee or hit_prob):
            return None

        # 触发聊天掉落：若因暂无可用奖励或并发冲突未成功，清空本话题计数静默跳过
        ok, _, _ = await self.start_round(
            None,
            trigger_source="chat_drop",
            topic_id=topic_id,
            triggered_by_user_id=user_id,
        )
        if not ok:
            bucket.reset_counter()
        return None

    async def _handle_active_round_message(
        self,
        round_obj: GameRound,
        *,
        user_id: int,
        username: str,
        text: str,
    ) -> str | None:
        """将同话题群消息分发给当前进行中游戏局的玩法处理器。"""
        if round_obj.game_type == GameType.QUIZ:
            return await self._handle_quiz_guess(
                round_obj.id, user_id=user_id, username=username, text=text
            )
        if round_obj.game_type == GameType.BOMB:
            return await self._handle_bomb_guess(
                round_obj.id, user_id=user_id, username=username, text=text
            )
        return None

    async def _grant_bomb_winners(
        self,
        *,
        round_obj: GameRound,
        state: dict[str, Any],
        cfg: dict[str, Any],
        winner_user_id: int | None,
        winner_tier: RewardTier,
        include_participation: bool,
        excluded_user_ids: set[int],
    ) -> None:
        """为数字炸弹主奖得主与可选安全参与者依次按资格与每日上限发奖，并记录空奖池提示名单。

        Args:
            round_obj: 当前结算的数字炸弹游戏局对象。
            state: 游戏局内存状态字典（含安全参与者列表与名称快照）。
            cfg: 本局生效的游戏配置字典。
            winner_user_id: 主奖得主 Telegram 用户 ID（可能为 ``None``）。
            winner_tier: 主奖奖励档位。
            include_participation: 是否向其余安全参与者发放轻量参与奖。
            excluded_user_ids: 需排除发奖的用户 ID 集合（例如踩雷者）。

        副作用：发放奖励并写入获奖记录；若有符合资格但个体奖池为空的用户，写回
        ``state["empty_pool_user_ids"]`` 供结榜卡片展示友好提示且不消耗每日获奖次数。
        """
        empty_pool_user_ids: list[int] = []
        upstream_error_user_ids: list[int] = []
        if winner_user_id is not None:
            ok_elig, _ = await self._check_user_award_eligibility(
                round_obj=round_obj, user_id=winner_user_id, cfg=cfg
            )
            if ok_elig:
                granted, award = await self._grant_and_record_award(
                    round_obj=round_obj,
                    user_id=winner_user_id,
                    rank=1,
                    tier=winner_tier,
                    cfg=cfg,
                )
                if not granted.granted or award is None:
                    if granted.upstream_error:
                        upstream_error_user_ids.append(winner_user_id)
                    else:
                        empty_pool_user_ids.append(winner_user_id)

        if include_participation:
            rank = 2
            for uid in state.get("safe_participant_ids") or []:
                if uid == winner_user_id or uid in excluded_user_ids:
                    continue
                ok_elig, _ = await self._check_user_award_eligibility(
                    round_obj=round_obj, user_id=uid, cfg=cfg
                )
                if not ok_elig:
                    continue
                granted, award = await self._grant_and_record_award(
                    round_obj=round_obj,
                    user_id=uid,
                    rank=rank,
                    tier="participation",
                    cfg=cfg,
                )
                if not granted.granted or award is None:
                    target_list = (
                        upstream_error_user_ids
                        if granted.upstream_error
                        else empty_pool_user_ids
                    )
                    if uid not in target_list:
                        target_list.append(uid)
                elif granted.granted and award is not None:
                    rank += 1

        if empty_pool_user_ids or upstream_error_user_ids:
            if empty_pool_user_ids:
                state["empty_pool_user_ids"] = empty_pool_user_ids
            if upstream_error_user_ids:
                state["upstream_error_user_ids"] = upstream_error_user_ids
            round_obj.state_json = json.dumps(state, ensure_ascii=False)
            await self.game_repo.save_round(round_obj)

    async def _handle_bomb_guess(
        self,
        round_id: int,
        *,
        user_id: int,
        username: str,
        text: str,
    ) -> str | None:
        """处理「数字炸弹」同话题纯整数报数：范围校验、禁连报、踩雷不扣分与排雷绝杀。

        Args:
            round_id: 当前进行中的数字炸弹游戏局 ID。
            user_id: 报数的 Telegram 用户 ID。
            username: 报数者展示名称。
            text: 消息正文（非 ASCII 纯数字直接忽略）。

        Returns:
            若命中范围越界、连报或管理员禁参规则则返回 10 秒短提示文案；否则返回 ``None``。

        副作用：更新安全区间并节流编辑主群卡片；踩雷或排雷绝杀时发放奖励并结榜。
        """
        stripped = text.strip()
        if not stripped.isascii() or not stripped.isdigit():
            return None
        guess = int(stripped)

        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if (
                round_obj is None
                or round_obj.game_type != GameType.BOMB
                or round_obj.status != GameRoundStatus.ACTIVE
            ):
                return None

            if self.clock() >= round_obj.expires_at:
                await self._settle_bomb_timeout_locked(round_obj)
                return None

            cfg = await self._resolve_round_config(round_obj)
            # 若已禁止管理员参与，前置拦截避免管理员误缩区间、引爆或排雷导致主奖落空
            if self._is_admin_blocked(user_id, cfg):
                return "管理员当前已设为不参与小游戏。"

            state = _parse_json_dict(round_obj.state_json)
            low = int(state.get("low", 1))
            high = int(state.get("high", 100))
            bomb = int(state.get("bomb", 1))

            if guess < low or guess > high:
                return f"当前安全区间是 `{low} ~ {high}`，请发送区间内的整数！"

            last_guesser_id = state.get("last_guesser_id")
            if last_guesser_id == user_id:
                return "不能连续两次报数，请等其他群友报数后再出手！"

            names: dict[str, str] = state.setdefault("participant_names", {})
            names[str(user_id)] = username or str(user_id)

            # 情况 1：踩中炸弹 -> 趣味爆炸不扣分，前一位安全报数者获主奖
            if guess == bomb:
                state["exploded_user_id"] = user_id
                round_obj.state_json = json.dumps(state, ensure_ascii=False)
                await self.game_repo.save_round(round_obj)
                await self._grant_bomb_winners(
                    round_obj=round_obj,
                    state=state,
                    cfg=cfg,
                    winner_user_id=last_guesser_id,
                    winner_tier="grand",
                    include_participation=bool(state.get("participation_reward", True)),
                    excluded_user_ids={user_id},
                )
                await self._finalize_round_locked(
                    round_obj,
                    status=GameRoundStatus.SETTLED,
                    ended_reason="炸弹引爆",
                )
                return None

            # 情况 2：安全报数 -> 收缩区间并记录参与者
            if guess < bomb:
                low = guess + 1
            else:
                high = guess - 1
            state["low"] = low
            state["high"] = high
            state["safe_count"] = int(state.get("safe_count", 0)) + 1
            state["last_guesser_id"] = user_id
            safe_ids: list[int] = state.setdefault("safe_participant_ids", [])
            if user_id not in safe_ids:
                safe_ids.append(user_id)
            recent_logs: list[str] = state.setdefault("recent_logs", [])
            guesser_display = names[str(user_id)]
            recent_logs.append(
                TelegramMessage.render_markdown(
                    t"• {guesser_display} 报数 `{guess}` → 新区间 `{low} ~ {high}`"
                )
            )
            if len(recent_logs) > 5:
                del recent_logs[:-5]

            # 情况 3：逼窄至仅剩炸弹本身 -> 立刻触发「排雷绝杀」收口发主奖，彻底消除死锁
            if low == high == bomb:
                state["defuser_user_id"] = user_id
                round_obj.state_json = json.dumps(state, ensure_ascii=False)
                await self.game_repo.save_round(round_obj)
                await self._grant_bomb_winners(
                    round_obj=round_obj,
                    state=state,
                    cfg=cfg,
                    winner_user_id=user_id,
                    winner_tier="grand",
                    include_participation=bool(state.get("participation_reward", True)),
                    excluded_user_ids=set(),
                )
                await self._finalize_round_locked(
                    round_obj,
                    status=GameRoundStatus.SETTLED,
                    ended_reason="排雷绝杀",
                )
                return None

            round_obj.state_json = json.dumps(state, ensure_ascii=False)
            await self.game_repo.save_round(round_obj)
            card_text, buttons = self._render_bomb_card(round_obj, state, [])
            await self._send_or_edit_card(
                round_obj, card_text, buttons=buttons, force=False
            )
            return None

    async def _settle_bomb_timeout_locked(self, round_obj: GameRound) -> None:
        """在持锁状态下结算数字炸弹超时：安全报数 >= 2 给最后安全者发奖，否则流局。"""
        state = _parse_json_dict(round_obj.state_json)
        safe_count = int(state.get("safe_count", 0))
        last_guesser_id = state.get("last_guesser_id")
        cfg = await self._resolve_round_config(round_obj)

        if safe_count >= 2 and isinstance(last_guesser_id, int):
            await self._grant_bomb_winners(
                round_obj=round_obj,
                state=state,
                cfg=cfg,
                winner_user_id=last_guesser_id,
                winner_tier="standard",
                include_participation=False,
                excluded_user_ids=set(),
            )
            await self._finalize_round_locked(
                round_obj,
                status=GameRoundStatus.SETTLED,
                ended_reason="时间到，最后安全者胜出",
            )
        else:
            await self._finalize_round_locked(
                round_obj,
                status=GameRoundStatus.EXPIRED,
                ended_reason="时间到，本局流局",
            )

    async def _handle_quiz_guess(
        self,
        round_id: int,
        *,
        user_id: int,
        username: str,
        text: str,
    ) -> str | None:
        """处理「影视片库竞猜」同话题文字抢答：限猜次数，首位命中立即结榜并揭示清晰原图。

        Args:
            round_id: 当前进行中的影视片库竞猜游戏局 ID。
            user_id: 抢答的 Telegram 用户 ID。
            username: 抢答者展示名称。
            text: 群聊抢答文本。

        Returns:
            若用户达到本局最大猜测次数则返回 10 秒短提示文案；否则返回 ``None``。

        副作用：累加用户猜测次数并写库；首位命中时发放主奖、揭示清晰原图并强制结榜。
        """
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if (
                round_obj is None
                or round_obj.game_type != GameType.QUIZ
                or round_obj.status != GameRoundStatus.ACTIVE
            ):
                return None

            if self.clock() >= round_obj.expires_at:
                await self._settle_timeout_locked(round_obj)
                return None

            cfg = await self._resolve_round_config(round_obj)
            # 若禁止管理员参与，静默忽略管理员群聊消息，避免管理员正常发言误触猜片或空奖终结
            if self._is_admin_blocked(user_id, cfg):
                return None

            state = _parse_json_dict(round_obj.state_json)
            max_attempts = max(1, int(state.get("max_attempts", 5)))
            attempts: dict[str, int] = state.setdefault("attempts", {})
            user_key = str(user_id)
            used = int(attempts.get(user_key, 0))
            if used >= max_attempts:
                return f"你本局的猜测次数（{max_attempts}/{max_attempts}）已用完，把机会留给其他群友吧！"

            attempts[user_key] = used + 1
            accepted_titles: list[str] = state.get("accepted_titles") or []
            if not is_quiz_answer_match(text, accepted_titles):
                round_obj.state_json = json.dumps(state, ensure_ascii=False)
                await self.game_repo.save_round(round_obj)
                return None

            # 首位猜中者立即锁定胜局并结算发奖
            state["winner_user_id"] = user_id
            state["winner_name"] = username or str(user_id)
            ok_elig, reason = await self._check_user_award_eligibility(
                round_obj=round_obj, user_id=user_id, cfg=cfg
            )
            if ok_elig:
                granted, award = await self._grant_and_record_award(
                    round_obj=round_obj,
                    user_id=user_id,
                    rank=1,
                    tier="grand",
                    cfg=cfg,
                )
                if not granted.granted or award is None:
                    state["winner_no_reward_note"] = (
                        f"（{self._format_ungranted_hint(granted).rstrip('。')}）"
                    )
            else:
                state["winner_no_reward_note"] = f"（{reason}）"

            round_obj.state_json = json.dumps(state, ensure_ascii=False)
            await self.game_repo.save_round(round_obj)
            await self._finalize_round_locked(
                round_obj, status=GameRoundStatus.SETTLED, ended_reason="已有胜者"
            )
            return None

    async def advance_quiz_stage(self, round_id: int, target_stage: int) -> None:
        """推进「影视片库竞猜」阶段线索（第 2 阶段中度模糊图+简介/演职员，第 3 阶段字数首字提示）。"""
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if (
                round_obj is None
                or round_obj.game_type != GameType.QUIZ
                or round_obj.status != GameRoundStatus.ACTIVE
            ):
                return
            state = _parse_json_dict(round_obj.state_json)
            current_stage = int(state.get("stage", 1))
            if target_stage <= current_stage:
                return
            state["stage"] = target_stage
            round_obj.state_json = json.dumps(state, ensure_ascii=False)
            await self.game_repo.save_round(round_obj)

            text, buttons = self._render_quiz_card(round_obj, state, [])
            raw_img = self.drop_state.quiz_images.get(round_obj.id)
            file_obj = (
                await asyncio.to_thread(
                    render_quiz_image,
                    raw_img,
                    blur_radius=7.0,
                    filename=f"quiz_stage{target_stage}.jpg",
                )
                if raw_img and target_stage == 2
                else None
            )
            await self._send_or_edit_card(
                round_obj, text, buttons=buttons, file=file_obj, force=True
            )

    async def _check_user_award_eligibility(
        self,
        *,
        round_obj: GameRound,
        user_id: int,
        cfg: dict[str, Any],
    ) -> tuple[bool, str]:
        """校验管理员参与开关、本局防重与按业务时区自然日统计的单人每日获奖上限。"""
        if self._is_admin_blocked(user_id, cfg):
            return False, "管理员当前已设为不参与小游戏领奖。"

        if await self.game_repo.has_user_award_in_round(round_obj.id, user_id):
            return False, "你已经领取过本局奖励啦！"

        daily_limit = max(1, int(cfg.get("daily_award_limit", 5)))
        today_start_utc = _business_day_start_utc(self.clock())
        today_count = await self.game_repo.count_user_awards_since(
            user_id, today_start_utc
        )
        if today_count >= daily_limit:
            return False, f"你今日已获奖 {today_count}/{daily_limit} 次，明天再来吧！"
        return True, ""

    async def handle_chest_claim(
        self,
        round_id: int,
        user_id: int,
        username: str,
    ) -> tuple[bool, str]:
        """处理「拼手气开宝箱」内联按钮点击：先检上限不占名额，领完自动结榜标出手气最佳。

        Args:
            round_id: 目标宝箱游戏局 ID。
            user_id: 点击抢夺的 Telegram 用户 ID。
            username: 用于榜单展示的用户名称。

        Returns:
            ``(accepted, toast_message)`` 二元组；拒绝时返回弹窗提示且绝不消耗宝箱名额。

        副作用：发放奖励并落库，节流原地更新主群卡片；名额抢光时立即结榜并移除超时任务。
        """
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if (
                round_obj is None
                or round_obj.game_type != GameType.CHEST
                or round_obj.status != GameRoundStatus.ACTIVE
            ):
                return False, "这个宝箱已经结束或失效啦！"

            now = self.clock()
            if now >= round_obj.expires_at:
                await self._settle_timeout_locked(round_obj)
                return False, "手慢了一步，宝箱已截止！"

            cfg = await self._resolve_round_config(round_obj)

            state = _parse_json_dict(round_obj.state_json)
            total_slots = max(1, int(state.get("total_slots", 5)))
            awards = await self.game_repo.list_awards_for_round(round_obj.id)
            if len(awards) >= total_slots:
                await self._finalize_round_locked(
                    round_obj,
                    status=GameRoundStatus.SETTLED,
                    ended_reason="已抢光",
                )
                return False, "手慢了一步，宝箱已经被抢光啦！"

            ok_elig, reason = await self._check_user_award_eligibility(
                round_obj=round_obj, user_id=user_id, cfg=cfg
            )
            if not ok_elig:
                return False, reason

            granted, award = await self._grant_and_record_award(
                round_obj=round_obj,
                user_id=user_id,
                rank=len(awards) + 1,
                tier="standard",
                cfg=cfg,
            )
            if not granted.granted or award is None:
                return False, self._format_ungranted_hint(granted)

            winner_names: dict[str, str] = state.setdefault("winner_names", {})
            winner_names[str(user_id)] = username or str(user_id)
            round_obj.state_json = json.dumps(state, ensure_ascii=False)
            await self.game_repo.save_round(round_obj)

            updated_awards = await self.game_repo.list_awards_for_round(round_obj.id)
            if len(updated_awards) >= total_slots:
                await self._finalize_round_locked(
                    round_obj,
                    status=GameRoundStatus.SETTLED,
                    ended_reason="已抢光",
                )
            else:
                text, buttons = self._render_chest_card(
                    round_obj, state, updated_awards
                )
                # 若本次产生待私聊补领的激活码，跳过 1.5s 编辑节流确保补领按钮立即挂载到主群卡片
                await self._send_or_edit_card(
                    round_obj,
                    text,
                    buttons=buttons,
                    force=(award.claim_status == GameAwardClaimStatus.PENDING_CLAIM),
                )

            if award.claim_status == GameAwardClaimStatus.PENDING_CLAIM:
                return (
                    True,
                    f"🎉 获得 {granted.summary_text}！但私聊未送达，请先私聊 Bot 发送 /start 后点击下方补领按钮。",
                )
            return True, f"🎉 恭喜获得：{granted.summary_text}！"

    async def handle_pending_code_claim(
        self, award_id: int, clicker_user_id: int
    ) -> tuple[bool, str]:
        """处理私聊失败激活码的限时本人一次性补领回调（严守 ADR-0005 不落站内收件箱）。

        Args:
            award_id: 待补领的 ``GameAwardRecord`` 主键 ID。
            clicker_user_id: 点击补领内联按钮的 Telegram 用户 ID（必须与中奖本人一致）。

        Returns:
            ``(claimed, toast_message)`` 二元组；拒绝或私聊仍不可达时返回明确提示。

        副作用：向中奖本人私聊直发明文激活码，成功或超期时持久化更新 ``claim_status``。
        """
        async with self.drop_state.round_lock:
            award = await self.game_repo.get_award_by_id(award_id)
            if award is None or award.active_code_id is None:
                return False, "未找到对应的补领记录。"
            if award.user_id != clicker_user_id:
                return False, "只有中奖本人才能补领该激活码！"
            if award.claim_status == GameAwardClaimStatus.CLAIMED:
                return False, "你已经补领过该激活码，请查看与 Bot 的私聊记录。"
            if award.claim_status != GameAwardClaimStatus.PENDING_CLAIM:
                return False, "该奖励无需补领或已失效。"

            now = self.clock()
            if award.claim_expires_at is not None and now > award.claim_expires_at:
                award.claim_status = GameAwardClaimStatus.EXPIRED
                await self.game_repo.save_award(award)
                return False, "该激活码补领时间已过，已失效。"

            code = await self.session.get(ActiveCode, award.active_code_id)
            if code is None:
                return False, "激活码记录已不存在，请联系管理员处理。"
            srv = await self.server_repo.get_by_id(code.server_id, fresh=True)
            server_name = str(srv.name) if srv is not None else "媒体服务器"
            ok, _ = await self._deliver_code_dm(
                user_id=clicker_user_id,
                title="限时小游戏·补领成功",
                server_name=server_name,
                code_type=code.type,
                code_value=code.code,
                expires_at=code.expires_at,
            )
            if not ok:
                return (
                    False,
                    "私聊仍无法送达，请先点击 Bot 头像发送 /start 后再次点击补领。",
                )

            award.claim_status = GameAwardClaimStatus.CLAIMED
            await self.game_repo.save_award(award)
            return True, "✅ 激活码已通过私聊补发给您，请查收！"

    async def _finalize_round_locked(
        self,
        round_obj: GameRound,
        *,
        status: GameRoundStatus,
        ended_reason: str,
    ) -> None:
        """在持有互斥锁的前提下完成单局收口、取消定时器、清除活跃标记并强制更新主群结榜卡。

        Args:
            round_obj: 待收口的游戏局 ORM 对象。
            status: 终态枚举（``SETTLED`` / ``EXPIRED`` / ``CANCELLED``）。
            ended_reason: 展示在结榜卡片标题中的结束原因文案。

        副作用：持久化游戏局终态与结束时间、移除 APScheduler 内存任务、清空活跃局标记与图片缓存，
        并强制原地更新主群卡片（含可选补领按钮或清除按钮）。
        """
        now = self.clock()
        round_obj.status = status.value
        round_obj.ended_at = now
        await self.game_repo.save_round(round_obj)

        raw_quiz_img = self._clear_round_runtime(round_obj.id)
        self.drop_state.last_round_ended_at = now

        state = _parse_json_dict(round_obj.state_json)
        awards = await self.game_repo.list_awards_for_round(round_obj.id)
        text: str | None = None
        buttons: list[list[Any]] | None = None
        file_obj: Any = None
        if round_obj.game_type == GameType.CHEST:
            text, buttons = self._render_chest_card(
                round_obj, state, awards, ended_reason=ended_reason
            )
        elif round_obj.game_type == GameType.QUIZ:
            text, buttons = self._render_quiz_card(
                round_obj, state, awards, ended_reason=ended_reason
            )
            if raw_quiz_img:
                file_obj = await asyncio.to_thread(
                    render_quiz_image,
                    raw_quiz_img,
                    blur_radius=0.0,
                    filename="quiz_reveal.jpg",
                )
        elif round_obj.game_type == GameType.BOMB:
            text, buttons = self._render_bomb_card(
                round_obj, state, awards, ended_reason=ended_reason
            )
        elif round_obj.game_type == GameType.SUDOKU:
            text, buttons = self._render_sudoku_card(
                round_obj, state, awards, ended_reason=ended_reason
            )

        if text is not None:
            await self._send_or_edit_card(
                round_obj,
                text,
                buttons=buttons,
                clear_buttons=(buttons is None),
                file=file_obj,
                force=True,
            )

    async def _abort_unsent_round_locked(self, round_obj: GameRound) -> None:
        """取消主群卡片未能发出的游戏局，仅清理状态与定时任务，不再尝试编辑卡片。"""
        round_obj.status = GameRoundStatus.CANCELLED.value
        round_obj.ended_at = self.clock()
        await self.game_repo.save_round(round_obj)
        self._clear_round_runtime(round_obj.id)

    def _clear_round_runtime(self, round_id: int) -> bytes | None:
        """移除游戏局的定时任务与内存标记，返回其缓存的竞猜原图（如有）。"""
        scheduler = getattr(getattr(self.app, "state", None), "scheduler", None)
        remove_game_round_jobs(scheduler, round_id)
        self.drop_state.has_active_round = False
        self.drop_state.last_card_edit_at.pop(round_id, None)
        return self.drop_state.quiz_images.pop(round_id, None)

    async def cancel_active_round(self, cancelled_by_user_id: int) -> tuple[bool, str]:
        """管理员强制中止当前进行中的游戏局并清理按钮与定时任务。

        Args:
            cancelled_by_user_id: 发起 ``/drop cancel`` 的管理员 Telegram 用户 ID。

        Returns:
            ``(cancelled, message)`` 二元组；当前无进行中局时返回 ``(False, 提示文案)``。

        副作用：将活跃游戏局置为 ``cancelled`` 终态、移除定时任务并强制回写主群卡片清除按钮。
        """
        chat_id = int(get_settings().telegram_chat_id)
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_active_round(chat_id)
            if round_obj is None:
                return False, "当前没有进行中的游戏局。"
            title = GAME_TYPE_LABELS.get(round_obj.game_type, round_obj.game_type)
            await self._finalize_round_locked(
                round_obj,
                status=GameRoundStatus.CANCELLED,
                ended_reason="已被管理员取消",
            )
            logger.info(
                "管理员 {} 强制取消游戏局 id={}, type={}",
                cancelled_by_user_id,
                round_obj.id,
                round_obj.game_type,
            )
            return True, f"已中止当前游戏局（{title}）。"

    async def settle_or_expire_round(self, round_id: int) -> None:
        """单局超时回调：若仍处于进行中状态则按玩法规则自动结算或流局。"""
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if round_obj is None or round_obj.status != GameRoundStatus.ACTIVE:
                return
            await self._settle_timeout_locked(round_obj)

    async def _settle_timeout_locked(self, round_obj: GameRound) -> None:
        """在持锁状态下按玩法规则结算已到截止时间的游戏局。"""
        if round_obj.game_type == GameType.BOMB:
            await self._settle_bomb_timeout_locked(round_obj)
            return
        awards = await self.game_repo.list_awards_for_round(round_obj.id)
        settled_reason, expired_reason = _TIMEOUT_REASONS[GameType(round_obj.game_type)]
        await self._finalize_round_locked(
            round_obj,
            status=GameRoundStatus.SETTLED if awards else GameRoundStatus.EXPIRED,
            ended_reason=settled_reason if awards else expired_reason,
        )

    async def _expire_sudoku_if_past_deadline_locked(
        self, round_obj: GameRound, now: datetime
    ) -> bool:
        """在持锁状态下检查数独局是否已过截止时间，若超时则立即结榜并返回 ``True``。"""
        if round_obj.status != GameRoundStatus.ACTIVE or now < round_obj.expires_at:
            return False
        await self._settle_timeout_locked(round_obj)
        return True

    async def get_current_sudoku_round_view(
        self, user_id: int
    ) -> dict[str, Any] | None:
        """获取当前主群正在进行的数独游戏局 Mini App 视图（无进行中数独局时返回 ``None``）。

        Args:
            user_id: 打开 Mini App 的 Telegram 用户 ID。

        Returns:
            脱敏数独视图字典（绝不含 ``solution``）；无进行中数独局时返回 ``None``。

        副作用：委托 ``get_sudoku_round_view``，可能触发超时结榜并首次落库记录 ``first_viewed_at``。
        """
        chat_id = int(get_settings().telegram_chat_id)
        active = await self.game_repo.get_active_round(chat_id)
        if active is None or active.game_type != GameType.SUDOKU:
            return None
        return await self.get_sudoku_round_view(active.id, user_id)

    async def get_sudoku_round_view(
        self, round_id: int, user_id: int
    ) -> dict[str, Any] | None:
        """获取指定数独游戏局面向 Mini App 的脱敏视图（严格不暴露 ``solution``）。

        Args:
            round_id: 目标数独游戏局 ID。
            user_id: 打开题面的 Telegram 用户 ID。

        Returns:
            包含盘面、倒计时、获奖榜单与个人领奖状态的脱敏字典；未找到或非数独局时返回 ``None``。

        副作用：若游戏局已过截止时间会立即触发超时结榜并编辑主群卡片；若用户首次打开进行中局，
        会向 ``state_json`` 写入并持久化 ``first_viewed_at[user_id]`` 作为防秒解计时起点。
        """
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if round_obj is None or round_obj.game_type != GameType.SUDOKU:
                return None
            now = self.clock()
            state = _parse_json_dict(round_obj.state_json)
            if (
                not await self._expire_sudoku_if_past_deadline_locked(round_obj, now)
                and round_obj.status == GameRoundStatus.ACTIVE
            ):
                first_viewed: dict[str, str] = state.setdefault("first_viewed_at", {})
                if str(user_id) not in first_viewed:
                    first_viewed[str(user_id)] = now.isoformat()
                    round_obj.state_json = json.dumps(state, ensure_ascii=False)
                    await self.game_repo.save_round(round_obj)

            awards = await self.game_repo.list_awards_for_round(round_obj.id)
            names: dict[str, str] = state.get("winner_names") or {}
            remaining_seconds = max(
                0, int((round_obj.expires_at - now).total_seconds())
            )
            if round_obj.status != GameRoundStatus.ACTIVE:
                remaining_seconds = 0

            winners = [
                {
                    "rank": a.rank,
                    "user_id": a.user_id,
                    "user_name": names.get(str(a.user_id)) or str(a.user_id),
                    "elapsed_seconds": a.elapsed_seconds,
                    "reward_summary": a.reward_summary,
                }
                for a in awards
            ]
            my_award = next((a for a in awards if a.user_id == user_id), None)
            diff = str(state.get("difficulty") or "easy")
            return {
                "round_id": round_obj.id,
                "status": round_obj.status,
                "difficulty": diff,
                "difficulty_label": SUDOKU_DIFFICULTY_LABELS.get(diff, diff),
                "puzzle": str(state.get("puzzle") or ""),
                "remaining_seconds": remaining_seconds,
                "max_winners": max(1, int(state.get("max_winners", 3))),
                "already_won": my_award is not None,
                "my_reward_summary": my_award.reward_summary if my_award else None,
                "my_pending_claim": (
                    my_award.claim_status == GameAwardClaimStatus.PENDING_CLAIM
                    if my_award
                    else False
                ),
                "winners": winners,
            }

    async def submit_sudoku_solution(
        self,
        *,
        round_id: int,
        user_id: int,
        username: str,
        grid: str,
    ) -> tuple[bool, str, dict[str, Any] | None]:
        """校验 Mini App 提交的 81 格数独终盘并按前 N 名梯度发奖。

        Args:
            round_id: 目标数独游戏局 ID。
            user_id: 提交解答的 Telegram 用户 ID。
            username: 用于主群与榜单展示的用户名称。
            grid: 81 位长度的数字字符串（``1``..``9``）。

        Returns:
            ``(success, message, result_dict | None)``；失败时 ``result_dict`` 为 ``None``。

        副作用：按第 1/2/3 名梯度发放奖励、记录耗时与名次、节流更新主群榜单并在满员时封盘。
        """
        async with self.drop_state.round_lock:
            round_obj = await self.game_repo.get_round_by_id(round_id)
            if round_obj is None or round_obj.game_type != GameType.SUDOKU:
                return False, "未找到对应的数独挑战局。", None
            if round_obj.status != GameRoundStatus.ACTIVE:
                return False, "该数独挑战局已结束。", None

            now = self.clock()
            if await self._expire_sudoku_if_past_deadline_locked(round_obj, now):
                return False, "很遗憾，该数独挑战局已超时截止。", None

            state = _parse_json_dict(round_obj.state_json)
            puzzle = str(state.get("puzzle") or "")
            valid, err_msg = validate_sudoku_submission(puzzle, grid)
            if not valid:
                return False, err_msg, None

            max_winners = max(1, int(state.get("max_winners", 3)))
            awards = await self.game_repo.list_awards_for_round(round_obj.id)
            if len(awards) >= max_winners:
                await self._finalize_round_locked(
                    round_obj,
                    status=GameRoundStatus.SETTLED,
                    ended_reason="名额已满",
                )
                return False, "手慢了一步，本局数独获奖名额已满！", None

            cfg = await self._resolve_round_config(round_obj)

            ok_elig, reason = await self._check_user_award_eligibility(
                round_obj=round_obj, user_id=user_id, cfg=cfg
            )
            if not ok_elig:
                return False, reason, None

            # 防脚本秒解：基于首次进入题面时间（未拉题则回退开局时间）校验最低合理耗时
            min_solve = max(1, int(state.get("min_solve_seconds", 8)))
            first_viewed_map: dict[str, str] = state.get("first_viewed_at") or {}
            ref_start = round_obj.started_at
            raw_viewed = first_viewed_map.get(str(user_id))
            if raw_viewed:
                with contextlib.suppress(ValueError):
                    ref_start = to_utc(datetime.fromisoformat(raw_viewed))
            elapsed = max(0.0, (now - ref_start).total_seconds())
            if elapsed < float(min_solve):
                return (
                    False,
                    f"解题耗时异常（低于 {min_solve} 秒），本次提交已被风控拦截。",
                    None,
                )

            rank = len(awards) + 1
            # 第 1 名高档、第 2 名标准档、第 3 名及以后次级档，形成真实名次梯度
            if rank == 1:
                tier: RewardTier = "grand"
            elif rank == 2:
                tier = "standard"
            else:
                tier = "bronze"
            granted, award = await self._grant_and_record_award(
                round_obj=round_obj,
                user_id=user_id,
                rank=rank,
                tier=tier,
                cfg=cfg,
                elapsed_seconds=round(elapsed, 1),
            )
            if not granted.granted or award is None:
                return False, self._format_ungranted_hint(granted), None

            winner_names: dict[str, str] = state.setdefault("winner_names", {})
            winner_names[str(user_id)] = username or str(user_id)
            round_obj.state_json = json.dumps(state, ensure_ascii=False)
            await self.game_repo.save_round(round_obj)

            updated_awards = await self.game_repo.list_awards_for_round(round_obj.id)
            if len(updated_awards) >= max_winners:
                await self._finalize_round_locked(
                    round_obj,
                    status=GameRoundStatus.SETTLED,
                    ended_reason="名额已满",
                )
            else:
                text, buttons = self._render_sudoku_card(
                    round_obj, state, updated_awards
                )
                # 若本次产生待私聊补领的激活码，跳过 1.5s 编辑节流确保补领按钮立即挂载到主群卡片
                await self._send_or_edit_card(
                    round_obj,
                    text,
                    buttons=buttons,
                    force=(award.claim_status == GameAwardClaimStatus.PENDING_CLAIM),
                )

            pending_claim = award.claim_status == GameAwardClaimStatus.PENDING_CLAIM
            msg = (
                f"🎉 恭喜第 {rank} 名通关！获得 {granted.summary_text}，但私聊未送达，请先向 Bot 发送 /start 后在主群卡片点击补领按钮。"
                if pending_claim
                else f"🎉 恭喜第 {rank} 名通关（用时 {elapsed:.1f} 秒）！获得：{granted.summary_text}！"
            )
            return (
                True,
                msg,
                {
                    "rank": rank,
                    "elapsed_seconds": round(elapsed, 1),
                    "reward_summary": granted.summary_text,
                    "pending_claim": pending_claim,
                },
            )

    async def recover_active_rounds(self) -> int:
        """启动恢复扫描：将重启前遗留的进行中游戏局统一安全收口并回写群卡片。"""
        now = self.clock()
        recovered = 0
        async with self.drop_state.round_lock:
            active_rounds = await self.game_repo.list_all_active_rounds()
            for round_obj in active_rounds:
                is_past_expiry = now >= round_obj.expires_at
                target_status = (
                    GameRoundStatus.EXPIRED
                    if is_past_expiry
                    else GameRoundStatus.CANCELLED
                )
                ended_reason = (
                    "已超时结束" if is_past_expiry else "服务重启，本局已自动结束"
                )
                await self._finalize_round_locked(
                    round_obj,
                    status=target_status,
                    ended_reason=ended_reason,
                )
                recovered += 1
        return recovered


async def run_game_round_timeout(app: FastAPI, round_id: int) -> None:
    """APScheduler 定时回调入口：在独立数据库会话中触发单局超时收口。"""
    session_factory = (
        getattr(getattr(app, "state", None), "session_factory", None) or async_session
    )
    async with session_factory() as session:
        await GameService(app, session).settle_or_expire_round(round_id)


async def run_game_quiz_stage(app: FastAPI, round_id: int, stage: int) -> None:
    """APScheduler 定时回调入口：推进影视片库竞猜的阶段线索。"""
    session_factory = (
        getattr(getattr(app, "state", None), "session_factory", None) or async_session
    )
    async with session_factory() as session:
        await GameService(app, session).advance_quiz_stage(round_id, stage)


async def recover_active_game_rounds(
    app: FastAPI, *, session_factory: Any = None
) -> int:
    """应用启动生命周期钩子：安全收口遗留进行中的限时小游戏局。"""
    resolved_factory = (
        session_factory
        or getattr(getattr(app, "state", None), "session_factory", None)
        or async_session
    )
    async with resolved_factory() as session:
        count = await GameService(app, session).recover_active_rounds()
        if count > 0:
            logger.info("启动恢复已安全收口 {} 个遗留进行中的限时小游戏局。", count)
        return count
