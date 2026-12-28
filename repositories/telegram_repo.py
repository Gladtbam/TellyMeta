from collections.abc import Sequence
from datetime import datetime
from statistics import median

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from core.economy_policy import PointsDiscountScope, evaluate_points_discount
from core.time_utils import utc_now
from models.orm import ScoreReason, TelegramUser
from repositories.config_repo import ConfigRepository
from repositories.score_repo import ScoreRepository


class TelegramRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.scores = ScoreRepository(session)

    async def get_by_id(self, user_id: int) -> TelegramUser | None:
        """通过ID获取Telegram用户
        Args:
            user_id (int): Telegram用户ID
        Returns:
            TelegramUser | None: 如果找到用户则返回用户对象，否则返回None
        """
        return await self.session.get(TelegramUser, user_id)

    async def __create_by_id(self, user_id: int) -> TelegramUser:
        """创建Telegram用户
        Args:
            user_id (int): Telegram用户ID
        Returns:
            tuple[TelegramUser, bool]: 返回用户对象和一个布尔值，表示是否创建了新用户
        """
        new_user = TelegramUser(id=user_id)
        self.session.add(new_user)
        return new_user

    async def get_or_create(self, user_id: int) -> TelegramUser:
        """获取或创建Telegram用户"""
        user = None

        user = await self.get_by_id(user_id)
        if user is None:
            user = await self.__create_by_id(user_id)
            await self.session.commit()
            await self.session.refresh(user)
        return user

    async def delete_by_id(self, user_id: int) -> TelegramUser | None:
        """删除Telegram用户
        Args:
            user (TelegramUser): 需要删除的用户对象
        """
        user = await self.get_by_id(user_id)
        if user is None:
            return None
        await self.session.delete(user)
        await self.session.commit()
        return user

    async def get_admins(self) -> Sequence[int]:
        """查找所有管理员用户
        Returns:
            Sequence[int]: 管理员用户列表
        """
        stmt = select(TelegramUser.id).where(TelegramUser.is_admin.is_(True))
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def toggle_admin(self, user_id: int, is_admin: bool) -> TelegramUser:
        """设置用户的管理员状态，状态相同时不做改动
        Args:
            user_id (int): Telegram用户ID
            is_admin (bool): 是否设置为管理员
        Returns:
            TelegramUser: 更新后的用户对象
        """
        user = await self.get_or_create(user_id)
        user.is_admin = is_admin
        await self.session.commit()
        await self.session.refresh(user)
        return user

    async def claim_checkin(
        self, user_id: int, *, day_start: datetime, is_consecutive: bool
    ) -> bool:
        """原子占用当日签到资格并累计签到天数，奖励由调用方在占用成功后发放。

        Args:
            user_id: Telegram 用户 ID（记录须已存在）。
            day_start: 业务时区当日零点对应的 UTC 时间。
            is_consecutive: 昨日是否已签到。

        Returns:
            占用成功返回 ``True``；当日已签到（含并发的另一次签到）返回 ``False``。
        """
        claimed = await self.session.scalar(
            update(TelegramUser)
            .where(TelegramUser.id == user_id, TelegramUser.last_checkin < day_start)
            .values(
                last_checkin=utc_now(),
                checkin_count=TelegramUser.checkin_count + 1,
                consecutive_checkin_count=(
                    func.coalesce(TelegramUser.consecutive_checkin_count, 0) + 1
                    if is_consecutive
                    else 1
                ),
            )
            .returning(TelegramUser.id)
            .execution_options(synchronize_session="fetch")
        )
        await self.session.commit()
        return claimed is not None

    async def _add_warning(
        self, user_id: int, increment: int, *, deduct_score: bool, detail: str = ""
    ) -> TelegramUser:
        """累加警告次数，并按需扣减等同于更新后警告次数的积分。"""
        user = await self.get_or_create(user_id)
        warning_count = await self.session.scalar(
            update(TelegramUser)
            .where(TelegramUser.id == user_id)
            .values(warning_count=TelegramUser.warning_count + increment)
            .returning(TelegramUser.warning_count)
            .execution_options(synchronize_session=False)
        )
        if deduct_score and warning_count:
            await self.scores.change(
                user_id, -warning_count, reason=ScoreReason.WARNING, detail=detail
            )
        await self.session.commit()
        await self.session.refresh(user)
        return user

    async def update_warn_and_score(
        self, user_id: int, increment: int = 1, *, detail: str = ""
    ) -> TelegramUser:
        """更新用户警告次数并按当前警告次数扣减积分。

        Args:
            user_id (int): Telegram 用户 ID。
            increment (int, optional): 增加的警告次数，默认为 ``1``，可为负数以撤销警告。
            detail (str, optional): 记入积分明细的说明。

        Returns:
            TelegramUser: 更新后的用户对象。
        """
        return await self._add_warning(
            user_id, increment, deduct_score=True, detail=detail
        )

    async def update_warn_only(self, user_id: int, increment: int = 1) -> TelegramUser:
        """仅更新用户警告次数，不改动社区积分余额。

        Args:
            user_id: Telegram 用户 ID。
            increment: 增加的警告次数，默认为 ``1``。

        Returns:
            更新后的 ``TelegramUser`` 对象。
        """
        return await self._add_warning(user_id, increment, deduct_score=False)

    async def update_score(
        self, user_id: int, score: int, *, reason: ScoreReason, detail: str = ""
    ) -> TelegramUser:
        """增减用户积分并记入明细，余额最低为 0。

        Args:
            user_id (int): Telegram用户ID
            score (int): 需要增加的积分，可以为负数以减少积分
            reason (ScoreReason): 变动原因；退回积分时沿用扣除时的原因
            detail (str): 明细说明，如服务器名或片名
        Returns:
            TelegramUser: 更新后的用户对象
        """
        user = await self.get_or_create(user_id)
        await self.scores.change(user_id, score, reason=reason, detail=detail)
        await self.session.commit()
        await self.session.refresh(user)
        return user

    async def deduct_score_if_sufficient(
        self, user_id: int, cost: int, *, reason: ScoreReason, detail: str = ""
    ) -> bool:
        """原子校验并预留扣除用户积分，防止并发超扣

        Args:
            user_id (int): Telegram 用户 ID
            cost (int): 需要扣除的积分数（必须 >= 0）
            reason (ScoreReason): 变动原因
            detail (str): 明细说明

        Returns:
            bool: 积分充足并扣除成功返回 True，否则返回 False
        """
        if cost < 0:
            raise ValueError("扣除积分不能为负数")
        await self.get_or_create(user_id)
        if cost == 0:
            return True
        if not await self.scores.charge(user_id, cost, reason=reason, detail=detail):
            await self.session.rollback()
            return False
        await self.session.commit()
        return True

    async def get_top_users(self, limit: int = 10) -> Sequence[TelegramUser]:
        """获取积分排行榜"""
        stmt = select(TelegramUser).order_by(TelegramUser.score.desc()).limit(limit)
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def get_all_users(self) -> Sequence[TelegramUser]:
        """获取所有用户"""
        stmt = select(TelegramUser)
        result = await self.session.execute(stmt)
        return result.scalars().all()

    async def batch_update_scores(
        self, score_deltas: dict[int, int], *, reason: ScoreReason
    ) -> None:
        """批量增加用户积分并逐人记入明细。

        Args:
            score_deltas: 用户 ID 与对应的积分增量。
            reason: 变动原因。
        """
        await self.scores.add_many(score_deltas, reason=reason)
        await self.session.commit()

    async def get_renew_score(self, *, scope: PointsDiscountScope | None = None) -> int:
        """获取续费/注册所需积分（支持固定积分、动态中位数及限时折扣）。

        Args:
            scope: 可选折扣作用域（``register`` / ``renew`` / ``generate_code`` / ``request`` / ``rename`` / ``traffic_pack``）；
                为 ``None`` 时返回未打折的基础续费积分。

        Returns:
            int: 计算后的积分门槛。
        """
        config_repo = ConfigRepository(self.session)
        points_cfg = await config_repo.get_points_config()
        if points_cfg["points_renew_mode"] == "fixed":
            base_score = int(points_cfg["points_renew_fixed"])
        else:
            min_score = int(points_cfg["points_renew_min"])
            max_score = int(points_cfg["points_renew_max"])

            stmt = select(TelegramUser.score).where(TelegramUser.score > 10)
            result = await self.session.execute(stmt)
            scores = result.scalars().all()

            if not scores:
                base_score = min_score
            else:
                final_score = int(median(scores))
                base_score = max(min_score, min(final_score, max_score))

        if scope is None:
            return base_score
        points_enabled = await config_repo.is_points_enabled()
        discount = evaluate_points_discount(points_cfg, points_enabled=points_enabled)
        return discount.effective_score(base_score, scope)

    # async def update_user_score(self, user_id: int, score: int):
    #     await self.session.execute(
    #         update(TelegramUser).where(TelegramUser.id == user_id).values(score=score)
    #     )
    #     await self.session.commit()

    # async def delete_user(self, user_id: int):
    #     await self.session.execute(delete(TelegramUser).where(TelegramUser.id == user_id))
    #     await self.session.commit()
