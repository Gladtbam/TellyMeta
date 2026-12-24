"""管理员按 Telegram 资料或媒体账号名查找用户。"""

import re

from fastapi import FastAPI
from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from core.telegram_manager import TelethonClientWarper
from core.time_utils import utc_now
from models.schemas import (
    AccountState,
    UserLookupAccountDto,
    UserLookupItemDto,
    UserLookupResponse,
)
from repositories.user_lookup_repo import UserLookupRepository
from services.notification_service import resolve_tg_display_names

PAGE_SIZE = 30
_USERNAME = re.compile(r"(?:https?://)?(?:t\.me/|@)(\w{4,32})/?", re.ASCII)
# 超出数据库整数范围的数字不可能是用户 ID
_MAX_USER_ID = 2**63 - 1


class UserLookupService:
    """为用户查询页提供搜索与列表。"""

    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
        self.client: TelethonClientWarper = app.state.telethon_client
        self.repo = UserLookupRepository(session)

    async def search(
        self, query: str, *, state: AccountState | None = None, offset: int = 0
    ) -> UserLookupResponse:
        """查找用户；关键词为空时列出全部有媒体账号的用户。

        关键词可以是 Telegram ID、用户名、群内昵称，或媒体账号名的一部分。
        """
        query = query.strip()
        username = _USERNAME.fullmatch(query)
        text = username[1] if username else query
        now = utc_now()
        user_ids = await self.repo.list_user_ids(
            now=now,
            text=text,
            matched_ids=await self._match_telegram(text, bool(username)),
            state=state,
            limit=PAGE_SIZE + 1,
            offset=offset,
        )
        page = user_ids[:PAGE_SIZE]
        accounts: dict[int, list[UserLookupAccountDto]] = {}
        for account, server, account_state in await self.repo.list_accounts(page, now):
            accounts.setdefault(account.id, []).append(
                UserLookupAccountDto(
                    server_id=server.id,
                    server_name=server.name,
                    server_type=server.server_type,
                    media_name=account.media_name,
                    state=account_state,
                )
            )
        names = await resolve_tg_display_names(self.app, page)
        return UserLookupResponse(
            items=[
                UserLookupItemDto(
                    user_id=user_id, name=name, accounts=accounts.get(user_id, [])
                )
                for user_id, name in zip(page, names, strict=True)
            ],
            has_more=len(user_ids) > PAGE_SIZE,
        )

    async def _match_telegram(self, text: str, is_username: bool) -> set[int]:
        """按 ID、用户名与群内昵称匹配；Telegram 查询失败时仍可按账号名搜索。"""
        if not text:
            return set()
        matched: set[int] = set()
        if text.isascii() and text.isdigit() and int(text) <= _MAX_USER_ID:
            matched.add(int(text))
        try:
            matched.update(await self.client.find_users(text, by_username=is_username))
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.warning("按 Telegram 资料查找用户失败: {}", exc)
        return matched
