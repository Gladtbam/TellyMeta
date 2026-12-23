from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from models.orm import GroupMute, PendingVerification


class VerificationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(self, user_id: int, job_id: str) -> PendingVerification:
        """创建或重置待验证用户记录（幂等写入，避免重复入群触发主键冲突）。"""
        challenge = await self.get(user_id)
        if challenge is not None:
            challenge.scheduler_job_id = job_id
            challenge.captcha_answer = None
            challenge.message_id = None
        else:
            challenge = PendingVerification(
                id=user_id,
                scheduler_job_id=job_id,
            )
            self.session.add(challenge)
        await self.session.commit()
        await self.session.refresh(challenge)
        return challenge

    async def get(self, user_id: int) -> PendingVerification | None:
        """获取待验证用户记录"""
        return await self.session.get(PendingVerification, user_id)

    async def delete(self, user_id: int) -> bool:
        """删除待验证记录，返回本次调用是否确实删除了记录。"""
        deleted = await self.session.scalar(
            delete(PendingVerification)
            .where(PendingVerification.id == user_id)
            .returning(PendingVerification.id)
        )
        await self.session.commit()
        return deleted is not None

    async def mark_muted(self, user_id: int) -> None:
        """记录该成员由管理员禁言。"""
        await self.session.merge(GroupMute(user_id=user_id))
        await self.session.commit()

    async def is_marked_muted(self, user_id: int) -> bool:
        """管理员是否通过 Bot 禁言过该成员；禁言可能已在 Telegram 中解除。"""
        return await self.session.get(GroupMute, user_id) is not None

    async def clear_muted(self, user_id: int) -> None:
        """清除禁言记录。"""
        await self.session.execute(
            delete(GroupMute).where(GroupMute.user_id == user_id)
        )
        await self.session.commit()

    async def update_answer(self, user_id: int, answer: str) -> bool:
        """更新用户的验证码答案"""
        verification = await self.get(user_id)
        if verification:
            verification.captcha_answer = answer
            await self.session.commit()
            await self.session.refresh(verification)
            return True
        return False

    async def update_message_id(self, user_id: int, message_id: int) -> bool:
        """更新用户的消息ID"""
        verification = await self.get(user_id)
        if verification:
            verification.message_id = message_id
            await self.session.commit()
            await self.session.refresh(verification)
            return True
        return False
