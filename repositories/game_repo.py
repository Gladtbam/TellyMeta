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
        """按主键查询游戏局记录。"""
        return await self.session.get(GameRound, round_id)

    async def list_all_active_rounds(self) -> list[GameRound]:
        """列出全部仍处于 ``active`` 状态的游戏局（供启动恢复扫描收口使用）。"""
        stmt = (
            select(GameRound)
            .where(GameRound.status == GameRoundStatus.ACTIVE)
            .order_by(GameRound.id.asc())
        )
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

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
        """创建并提交一条新的进行中游戏局记录。"""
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

    async def count_user_awards_since(
        self, user_id: int, since_utc: datetime
    ) -> int:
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
        elapsed_seconds: float | None = None,
        server_id: int | None = None,
        active_code_id: int | None = None,
        claim_status: str = GameAwardClaimStatus.DELIVERED,
        claim_expires_at: datetime | None = None,
        created_at: datetime | None = None,
    ) -> GameAwardRecord:
        """写入并提交一条单局获奖记录（含可选激活码限时补领状态）。"""
        award = GameAwardRecord(
            round_id=round_id,
            user_id=user_id,
            rank=rank,
            elapsed_seconds=elapsed_seconds,
            reward_category=reward_category,
            reward_label=reward_label,
            reward_summary=reward_summary,
            points_delta=points_delta,
            server_id=server_id,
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
