"""小游戏的奖励抽取、资格检查与发放。"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime, timedelta
from random import choice, choices, randint, random
from typing import Any

from fastapi import FastAPI
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from core.economy_policy import LuckyRewardCategory
from core.telegram_message import TelegramMessage
from core.time_utils import format_local, local_day_start_utc, utc_now
from models.orm import (
    ActiveCode,
    GameAwardClaimStatus,
    GameAwardRecord,
    GameRound,
    GameType,
)
from repositories.config_repo import ConfigRepository
from repositories.game_repo import GameRepository
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from services.games.common import (
    GAME_TYPE_LABELS,
    RewardTier,
    get_or_create_chat_drop_state,
    is_sudoku_webapp_configured,
    parse_json_dict,
)
from services.notification_service import NotificationService
from services.reward_service import (
    CommunityRewardService,
    GrantedReward,
    RewardOption,
)

# 激活码私聊发送失败后的限时补领窗口（小时）
CODE_CLAIM_TTL_HOURS = 24


class GameRewards:
    """奖励配置、参与资格与激活码补领。"""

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
        cfg = parse_json_dict(round_obj.config_snapshot_json)
        if not cfg:
            cfg = await self.config_repo.get_chat_drop_games_config()
        return cfg

    def _is_admin_blocked(self, user_id: int, cfg: dict[str, Any]) -> bool:
        """判断指定用户是否因「禁止管理员参与」配置被排除在游戏作答与领奖之外。"""
        admin_ids: set[int] = getattr(
            getattr(self.app, "state", None), "admin_ids", set()
        )
        return (not cfg.get("allow_admin_participate", True)) and (user_id in admin_ids)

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
        today_start_utc = local_day_start_utc(self.clock())
        today_count = await self.game_repo.count_user_awards_since(
            user_id, today_start_utc
        )
        if today_count >= daily_limit:
            return False, f"你今日已获奖 {today_count}/{daily_limit} 次，明天再来吧！"
        return True, ""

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
