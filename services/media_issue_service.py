"""片源报错：成员提交、管理员处理与结果通知。"""

import asyncio
import json
from collections.abc import Sequence
from typing import Any, cast
from weakref import WeakValueDictionary

from sqlalchemy.ext.asyncio import AsyncSession

from models.orm import MediaIssue
from models.schemas import (
    AdminMediaIssueDto,
    MediaIssueCreateDto,
    MediaIssueDto,
    MediaIssueKind,
    MediaIssueStatus,
)
from repositories.issue_repo import IssueRepository
from repositories.server_repo import ServerRepository
from services.group_members import resolve_tg_display_name, resolve_tg_display_names
from services.notification_renderer import (
    MediaIssueHandledPayload,
    MediaIssueSubmitPayload,
    render_handled_issue_card,
)
from services.notification_service import NotificationService, emit_notification_safely
from services.result import Result

MAX_OPEN_ISSUES_PER_USER = 5
_LIST_LIMIT = 50
_submit_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()


class MediaIssueService:
    """片源报错的提交与处理流程。"""

    def __init__(self, app: Any, session: AsyncSession) -> None:
        self.app = app
        self.session = session
        self.repo = IssueRepository(session)
        self.notifications = NotificationService(app)

    async def submit(self, user_id: int, issue: MediaIssueCreateDto) -> Result:
        """保存报错并向管理员发送处理卡片；卡片未送达时仍可在小程序中处理。"""
        # 同一成员的提交依次检查数量，并发请求不能绕过上限
        lock = _submit_locks.setdefault(user_id, asyncio.Lock())
        async with lock:
            if await self.repo.count_open(user_id) >= MAX_OPEN_ISSUES_PER_USER:
                return Result(
                    False,
                    f"您已有 {MAX_OPEN_ISSUES_PER_USER} 个问题在等待处理，请稍后再提交。",
                )
            created = await self.repo.create(
                MediaIssue(
                    user_id=user_id,
                    server_id=issue.server_id,
                    kind=issue.kind,
                    title=issue.title,
                    detail=issue.detail,
                )
            )
        issue_id = created.id
        cards = await self.notifications.emit_sync(
            await self._card_payload(created), session=self.session
        )
        if cards:
            await self.repo.record_cards(issue_id, cards)
            # 卡片陆续送达期间可能已有管理员处理，此时后到的卡片还显示待处理
            await self.refresh_cards(issue_id)
        return Result(True, "已提交，处理后会通知您。")

    async def handle(
        self, issue_id: int, *, status: str, operator_id: int, reply: str = ""
    ) -> Result:
        """处理报错：更新全部管理员卡片，并私聊告知提交人。"""
        handler = await resolve_tg_display_name(self.app, operator_id)
        closed = await self.repo.close(
            issue_id,
            status=status,
            handler_name=handler or str(operator_id),
            reply=reply,
        )
        issue = await self.repo.get(issue_id)
        if issue is None:
            return Result(False, "报错记录不存在。")
        await self.refresh_cards(issue_id)
        if not closed:
            return Result(False, f"{issue.handler_name} 已经处理过这个问题。")
        server_names = await self._server_names([issue])
        await emit_notification_safely(
            self.app,
            MediaIssueHandledPayload(
                server_name=server_names[issue.server_id],
                kind=issue.kind,
                media_title=issue.title,
                is_resolved=status == "resolved",
                reply=reply,
            ),
            user_id=issue.user_id,
            session=self.session,
        )
        return Result(True, "已处理，并通知了提交人。")

    async def refresh_cards(self, issue_id: int) -> None:
        """将已处理报错的全部卡片更新为处理结果并移除按钮。"""
        issue = await self.repo.get(issue_id)
        if issue is None or issue.status == "open" or not issue.cards_json:
            return
        await self.notifications.edit_messages(
            [
                (chat_id, message_id)
                for chat_id, message_id in json.loads(issue.cards_json)
            ],
            render_handled_issue_card(
                await self._card_payload(issue),
                is_resolved=issue.status == "resolved",
                handler_name=issue.handler_name or "管理员",
                reply=issue.reply,
            ),
        )

    async def _card_payload(self, issue: MediaIssue) -> MediaIssueSubmitPayload:
        user_name = await resolve_tg_display_name(self.app, issue.user_id)
        return MediaIssueSubmitPayload(
            issue_id=issue.id,
            server_name=(await self._server_names([issue]))[issue.server_id],
            user_id=issue.user_id,
            user_name=user_name or str(issue.user_id),
            kind=issue.kind,
            media_title=issue.title,
            detail=issue.detail,
        )

    async def _server_names(self, issues: Sequence[MediaIssue]) -> dict[int, str]:
        servers = await ServerRepository(self.session).get_all()
        names = {server.id: server.name for server in servers}
        return {issue.server_id: names[issue.server_id] for issue in issues}

    async def list_own(self, user_id: int) -> list[MediaIssueDto]:
        """返回本人最近提交的报错。"""
        issues = await self.repo.list_by_user(user_id, _LIST_LIMIT)
        names = await self._server_names(issues)
        return [
            MediaIssueDto(**self._fields(issue, names[issue.server_id]))
            for issue in issues
        ]

    async def list_for_admin(self, *, is_open: bool) -> list[AdminMediaIssueDto]:
        """返回待处理或最近处理的报错。"""
        issues = await self.repo.list_by_state(is_open=is_open, limit=_LIST_LIMIT)
        names = await self._server_names(issues)
        user_names = await resolve_tg_display_names(
            self.app, [issue.user_id for issue in issues]
        )
        return [
            AdminMediaIssueDto(
                **self._fields(issue, names[issue.server_id]),
                user_id=issue.user_id,
                user_name=user_name,
                handler_name=issue.handler_name,
            )
            for issue, user_name in zip(issues, user_names, strict=True)
        ]

    @staticmethod
    def _fields(issue: MediaIssue, server_name: str) -> dict[str, Any]:
        return {
            "id": issue.id,
            "server_name": server_name,
            "kind": cast("MediaIssueKind", issue.kind),
            "title": issue.title,
            "detail": issue.detail,
            "status": cast("MediaIssueStatus", issue.status),
            "reply": issue.reply,
            "created_at": issue.created_at,
            "handled_at": issue.handled_at,
        }
