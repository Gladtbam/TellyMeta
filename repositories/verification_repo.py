from datetime import datetime, timedelta
from typing import Any, NamedTuple

from sqlalchemy import Update, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from core.time_utils import utc_now
from models.orm import GroupMute, PendingVerification, VerificationFailure

# 距上次失败超过该时长后重新计数，避免偶尔失误的成员多年后被封禁
_FAILURE_MEMORY = timedelta(days=30)


class VerificationMessages(NamedTuple):
    """一次入群验证留下的消息与进度；验证码在私聊中，其余在群组中。"""

    prompt_id: int | None = None
    captcha_id: int | None = None
    join_id: int | None = None
    # 尚未入群的申请者，群内没有任何消息
    is_join_request: bool = False
    join_query_id: int | None = None
    reading_started_at: datetime | None = None
    is_notice_read: bool = False
    is_help_requested: bool = False

    @property
    def is_delivered(self) -> bool:
        """申请者是否收到过验证码或打开过验证页面；都没有时，未完成验证不能算失败。"""
        return self.captcha_id is not None or self.reading_started_at is not None


class VerificationRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def create(
        self,
        user_id: int,
        job_id: str,
        messages: VerificationMessages = VerificationMessages(),
        captcha_answer: str | None = None,
    ) -> PendingVerification:
        """创建或重置待验证用户记录（幂等写入，避免重复入群触发主键冲突）。"""
        challenge = await self.get(user_id)
        if challenge is None:
            challenge = PendingVerification(id=user_id)
            self.session.add(challenge)
        challenge.scheduler_job_id = job_id
        challenge.captcha_answer = captcha_answer
        challenge.message_id = messages.prompt_id
        challenge.captcha_message_id = messages.captcha_id
        challenge.join_message_id = messages.join_id
        challenge.is_join_request = messages.is_join_request
        challenge.join_query_id = messages.join_query_id
        challenge.reading_started_at = messages.reading_started_at
        challenge.is_notice_read = messages.is_notice_read
        challenge.is_help_requested = messages.is_help_requested
        await self.session.commit()
        await self.session.refresh(challenge)
        return challenge

    async def get(self, user_id: int) -> PendingVerification | None:
        """获取待验证用户记录"""
        return await self.session.get(PendingVerification, user_id)

    async def delete(self, user_id: int) -> VerificationMessages | None:
        """删除待验证记录，返回其留下的消息；记录已被他处删除时返回 ``None``。"""
        result = await self.session.execute(
            delete(PendingVerification)
            .where(PendingVerification.id == user_id)
            .returning(
                PendingVerification.message_id,
                PendingVerification.captcha_message_id,
                PendingVerification.join_message_id,
                PendingVerification.is_join_request,
                PendingVerification.join_query_id,
                PendingVerification.reading_started_at,
                PendingVerification.is_notice_read,
                PendingVerification.is_help_requested,
            )
        )
        row = result.one_or_none()
        await self.session.commit()
        return VerificationMessages(*row) if row is not None else None

    async def count_failures(self, user_id: int) -> int:
        """返回近期连续未通过验证的次数。"""
        count = await self.session.scalar(
            select(VerificationFailure.count).where(
                VerificationFailure.user_id == user_id,
                VerificationFailure.last_failed_at >= self._oldest_counted_failure(),
            )
        )
        return count or 0

    async def record_failure(self, user_id: int) -> None:
        """累计一次验证失败，并清理不再计入的旧记录。"""
        count = await self.count_failures(user_id) + 1
        await self.session.merge(
            VerificationFailure(user_id=user_id, count=count, last_failed_at=utc_now())
        )
        await self.session.execute(
            delete(VerificationFailure).where(
                VerificationFailure.last_failed_at < self._oldest_counted_failure()
            )
        )
        await self.session.commit()

    async def clear_failures(self, user_id: int) -> None:
        """清零验证失败次数。"""
        await self.session.execute(
            delete(VerificationFailure).where(VerificationFailure.user_id == user_id)
        )
        await self.session.commit()

    @staticmethod
    def _oldest_counted_failure() -> datetime:
        return utc_now() - _FAILURE_MEMORY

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

    async def list_all(self) -> list[PendingVerification]:
        """返回全部待验证记录。"""
        return list(await self.session.scalars(select(PendingVerification)))

    async def is_unverified_member(self, user_id: int) -> bool:
        """已在群内但还没有通过入群验证。"""
        challenge = await self.get(user_id)
        return challenge is not None and not challenge.is_join_request

    async def set_answer(self, user_id: int, answer: str) -> str:
        """保存验证码答案；同时打开两次验证页时只有先保存的有效，返回有效的答案。"""
        await self._update_pending(
            update(PendingVerification)
            .where(
                PendingVerification.id == user_id,
                PendingVerification.captcha_answer.is_(None),
            )
            .values(captcha_answer=answer)
        )
        stored = await self.session.scalar(
            select(PendingVerification.captcha_answer).where(
                PendingVerification.id == user_id
            )
        )
        return stored or answer

    async def start_reading(self, user_id: int, *, restart: bool = False) -> None:
        """记录打开验证页面的时间；重复打开不重新计时，除非要求从头阅读。"""
        statement = update(PendingVerification).where(PendingVerification.id == user_id)
        if not restart:
            statement = statement.where(
                PendingVerification.reading_started_at.is_(None)
            )
        await self._update_pending(statement.values(reading_started_at=utc_now()))

    async def finish_reading(self, user_id: int) -> None:
        """标记已读完入群须知。"""
        await self._update_pending(
            update(PendingVerification)
            .where(PendingVerification.id == user_id)
            .values(is_notice_read=True)
        )

    async def count_help_requests(self) -> int:
        """返回正在等待管理员处理的人数。"""
        count = await self.session.scalar(
            select(func.count())
            .select_from(PendingVerification)
            .where(PendingVerification.is_help_requested)
        )
        return count or 0

    async def set_help_requested(self, user_id: int, is_requested: bool) -> bool:
        """更新是否在等待管理员处理，返回是否有变化。"""
        updated = await self.session.scalar(
            update(PendingVerification)
            .where(
                PendingVerification.id == user_id,
                PendingVerification.is_help_requested != is_requested,
            )
            .values(is_help_requested=is_requested)
            .returning(PendingVerification.id)
        )
        await self.session.commit()
        return updated is not None

    async def set_join_query(self, user_id: int, query_id: int) -> None:
        """申请者再次申请时，改用最新的查询编号回复审批结果。"""
        await self._update_pending(
            update(PendingVerification)
            .where(PendingVerification.id == user_id)
            .values(join_query_id=query_id)
        )

    async def _update_pending(self, statement: Update) -> None:
        await self.session.execute(statement)
        await self.session.commit()

    async def set_prompt(self, user_id: int, message_id: int) -> int | None:
        """记录群内验证提示，返回因此不再需要的消息 ID。"""
        return await self._set_message(
            user_id, PendingVerification.message_id, message_id
        )

    async def set_captcha(self, user_id: int, message_id: int) -> int | None:
        """记录私聊验证码，返回因此不再需要的消息 ID。"""
        return await self._set_message(
            user_id, PendingVerification.captcha_message_id, message_id
        )

    async def _set_message(
        self, user_id: int, column: InstrumentedAttribute[Any], message_id: int
    ) -> int | None:
        """保存消息 ID，返回被替换的旧消息；验证在发送期间已结束时返回新消息本身。"""
        previous = await self.session.scalar(
            select(column).where(PendingVerification.id == user_id)
        )
        updated = await self.session.scalar(
            update(PendingVerification)
            .where(PendingVerification.id == user_id)
            .values({column: message_id})
            .returning(PendingVerification.id)
        )
        await self.session.commit()
        return previous if updated is not None else message_id
