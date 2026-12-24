from collections.abc import Collection
from datetime import datetime

from sqlalchemy import ColumnElement, and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.orm import MediaUser, ServerInstance, TelegramUser
from models.schemas import AccountState
from repositories.overview_repo import account_state


class UserLookupRepository:
    """管理员查找用户所需的查询"""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_user_ids(
        self,
        *,
        now: datetime,
        text: str,
        matched_ids: Collection[int],
        state: AccountState | None,
        limit: int,
        offset: int,
    ) -> list[int]:
        """返回符合条件的用户 ID，最早到期的账号在前，没有媒体账号的用户在最后。

        Args:
            now: 判断账号是否过期的时间。
            text: 媒体账号名包含的文字；为空时列出全部有媒体账号的用户。
            matched_ids: 按 Telegram 资料匹配到的用户，与 ``text`` 任一符合即可。
            state: 只返回至少有一个账号处于该状态的用户。
            limit: 最多返回的数量。
            offset: 跳过的数量。
        """
        accounts: list[ColumnElement[bool]] = [MediaUser.id == TelegramUser.id]
        if state is not None:
            accounts.append(account_state(now) == state)
        by_name = exists().where(
            and_(*accounts, MediaUser.media_name.icontains(text, autoescape=True))
        )
        if text:
            condition = or_(by_name, TelegramUser.id.in_(matched_ids))
            if state is not None:
                condition = and_(condition, exists().where(and_(*accounts)))
        else:
            condition = exists().where(and_(*accounts))

        first_expiry = (
            select(func.min(MediaUser.expires_at))
            .where(MediaUser.id == TelegramUser.id)
            .scalar_subquery()
        )
        rows = await self.session.scalars(
            select(TelegramUser.id)
            .where(condition)
            .order_by(first_expiry.is_(None), first_expiry, TelegramUser.id)
            .limit(limit)
            .offset(offset)
        )
        return list(rows)

    async def list_accounts(
        self, user_ids: Collection[int], now: datetime
    ) -> list[tuple[MediaUser, ServerInstance, AccountState]]:
        """返回这些用户的媒体账号、所在服务器与账号状态。"""
        rows = await self.session.execute(
            select(MediaUser, ServerInstance, account_state(now))
            .join(ServerInstance, ServerInstance.id == MediaUser.server_id)
            .where(MediaUser.id.in_(user_ids))
            .order_by(ServerInstance.priority.desc(), ServerInstance.id)
        )
        return [(account, server, state) for account, server, state in rows]
