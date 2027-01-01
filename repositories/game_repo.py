"""限时小游戏单局与获奖/补领记录数据访问仓储。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.orm import (
    GameAwardClaimStatus,
    GameAwardRecord,
    GameRound,
    GameRoundStatus,
)


class GameRepository:
    """封装 ``GameRound`` 与 ``GameAwardRecord`` 的数据库读写查询。"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def get_active_round(self, chat_id: int) -> GameRound | None:
        """查询指定群组当前唯一进行中的游戏局（若无则返回 ``None``）。"""
        stmt = (
            select(GameRound)
            .where(
                GameRound.chat_id == chat_id,
                GameRound.status == GameRoundStatus.ACTIVE,
            )
            .order_by(GameRound.id.desc())
            .limit(1)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_round_by_id(self, round_id: int) -> GameRound | None:
        """按主键查询游戏局最新记录。

        强制刷新会话内已缓存的同主键对象：调用方在等待 ``round_lock`` 之前可能已加载过该局，
        直接复用缓存会把已结榜的局误判为进行中，造成重复发奖。
        """
        return await self.session.get(GameRound, round_id, populate_existing=True)

    async def list_all_active_rounds(self) -> list[GameRound]:
        """列出全部仍处于 ``active`` 状态的游戏局（供启动恢复扫描收口使用）。"""
        stmt = (
            select(GameRound)
            .where(GameRound.status == GameRoundStatus.ACTIVE)
            .order_by(GameRound.id.asc())
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def list_recent_states(self, game_type: str, limit: int) -> list[str]:
        """按从新到旧的顺序，返回某种玩法最近若干局的状态 JSON。"""
        stmt = (
            select(GameRound.state_json)
            .where(GameRound.game_type == game_type)
            .order_by(GameRound.id.desc())
            .limit(limit)
        )
        return list((await self.session.scalars(stmt)).all())

    async def create_round(
        self,
        *,
        game_type: str,
        trigger_source: str,
        chat_id: int,
        topic_id: int | None,
        state_json: str,
        config_snapshot_json: str,
        triggered_by_user_id: int | None,
        started_at: datetime,
        expires_at: datetime,
    ) -> GameRound:
        """创建并提交一条新的进行中游戏局记录。

        Args:
            game_type: 玩法类型标识（``chest`` / ``quiz`` / ``bomb`` / ``sudoku``）。
            trigger_source: 触发来源（``chat_drop`` 或 ``manual``）。
            chat_id: 主群 ID。
            topic_id: 话题群的话题 ID；普通群或默认话题为 ``None``。
            state_json: 玩法运行时状态 JSON 字符串。
            config_snapshot_json: 开局时的配置快照 JSON 字符串。
            triggered_by_user_id: 触发开局的用户或管理员 ID。
            started_at: 开局 UTC 时间。
            expires_at: 截止 UTC 时间。

        Returns:
            持久化并刷新主键后的 ``GameRound`` 实例。

        副作用：向数据库插入记录并提交事务；若同群已存在 ``active`` 局会触发部分唯一约束异常。
        """
        round_obj = GameRound(
            game_type=game_type,
            trigger_source=trigger_source,
            chat_id=chat_id,
            topic_id=topic_id,
            status=GameRoundStatus.ACTIVE,
            state_json=state_json,
            config_snapshot_json=config_snapshot_json,
            triggered_by_user_id=triggered_by_user_id,
            started_at=started_at,
            expires_at=expires_at,
        )
        self.session.add(round_obj)
        await self.session.commit()
        await self.session.refresh(round_obj)
        return round_obj

    async def save_round(self, round_obj: GameRound) -> GameRound:
        """持久化对既有游戏局记录的字段更新。"""
        self.session.add(round_obj)
        await self.session.commit()
        await self.session.refresh(round_obj)
        return round_obj

    async def count_user_awards_since(self, user_id: int, since_utc: datetime) -> int:
        """统计指定 Telegram 用户自 ``since_utc`` 以来的累计获奖次数。"""
        stmt = select(func.count(GameAwardRecord.id)).where(
            GameAwardRecord.user_id == user_id,
            GameAwardRecord.created_at >= since_utc,
        )
        result = await self.session.execute(stmt)
        return int(result.scalar_one() or 0)

    async def has_user_award_in_round(self, round_id: int, user_id: int) -> bool:
        """检查指定用户在目标游戏局内是否已获得过奖励。"""
        stmt = (
            select(GameAwardRecord.id)
            .where(
                GameAwardRecord.round_id == round_id,
                GameAwardRecord.user_id == user_id,
            )
            .limit(1)
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none() is not None

    async def list_awards_for_round(self, round_id: int) -> list[GameAwardRecord]:
        """按名次与创建时间升序返回某局的全部获奖记录。"""
        stmt = (
            select(GameAwardRecord)
            .where(GameAwardRecord.round_id == round_id)
            .order_by(GameAwardRecord.rank.asc(), GameAwardRecord.id.asc())
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def create_award(
        self,
        *,
        round_id: int,
        user_id: int,
        rank: int,
        reward_category: str,
        reward_label: str,
        reward_summary: str,
        points_delta: int = 0,
        extend_days: int = 0,
        traffic_added_bytes: int = 0,
        elapsed_seconds: float | None = None,
        server_id: int | None = None,
        media_id: str | None = None,
        active_code_id: int | None = None,
        claim_status: str = GameAwardClaimStatus.DELIVERED,
        claim_expires_at: datetime | None = None,
        created_at: datetime | None = None,
    ) -> GameAwardRecord:
        """写入并提交一条单局获奖记录（含结构化实发值、账号追溯 ID 与激活码限时补领状态）。

        Args:
            round_id: 所属游戏局 ID。
            user_id: 获奖 Telegram 用户 ID。
            rank: 局内名次（从 1 开始）。
            reward_category: 奖品大类（``points`` / ``code`` / ``extend`` / ``traffic``）。
            reward_label: 奖品档位展示名称。
            reward_summary: 脱敏奖品摘要（绝不含明文激活码）。
            points_delta: 实际发放积分数（非积分类为 0）。
            extend_days: 实际发放媒体账号延寿天数（非延寿类为 0）。
            traffic_added_bytes: 实际发放流量包字节数（非流量包类为 0）。
            elapsed_seconds: 可选解题耗时秒数（数独专用）。
            server_id: 可选关联媒体服务器 ID。
            media_id: 可选目标媒体账号 ID（便于账号删除后仍可结构化追溯）。
            active_code_id: 可选关联激活码主键 ID。
            claim_status: 交付与补领状态（``delivered`` / ``pending_claim`` / ``claimed`` / ``expired``）。
            claim_expires_at: 待补领激活码的补领截止 UTC 时间。
            created_at: 可选创建时间（用于测试注入确定性时钟）。

        Returns:
            持久化并刷新主键后的 ``GameAwardRecord`` 实例。

        副作用：写入获奖记录并提交数据库事务，计入目标用户的当日获奖次数统计。
        """
        award = GameAwardRecord(
            round_id=round_id,
            user_id=user_id,
            rank=rank,
            elapsed_seconds=elapsed_seconds,
            reward_category=reward_category,
            reward_label=reward_label,
            reward_summary=reward_summary,
            points_delta=points_delta,
            extend_days=extend_days,
            traffic_added_bytes=traffic_added_bytes,
            server_id=server_id,
            media_id=media_id,
            active_code_id=active_code_id,
            claim_status=claim_status,
            claim_expires_at=claim_expires_at,
        )
        if created_at is not None:
            award.created_at = created_at
        self.session.add(award)
        await self.session.commit()
        await self.session.refresh(award)
        return award

    async def get_award_by_id(self, award_id: int) -> GameAwardRecord | None:
        """按主键查询获奖记录。"""
        return await self.session.get(GameAwardRecord, award_id)

    async def save_award(self, award: GameAwardRecord) -> GameAwardRecord:
        """持久化获奖与补领状态更新。"""
        self.session.add(award)
        await self.session.commit()
        await self.session.refresh(award)
        return award
