"""登录告警的账号处理：生成告警按钮，并执行管理员的选择。"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import Button

from core.config import get_settings
from core.time_utils import utc_now
from models.orm import MediaUser, ServerInstance, ServerType
from repositories.media_repo import MediaRepository
from services.accounts.login_lock import remind_login_locked
from services.accounts.moderation import AccountModeration, describe_restrictions
from services.external_accounts import sync_external_disabled_state
from services.notification_renderer import (
    LoginLockedPayload,
    MediaUserLockedOutPayload,
)
from services.notification_service import emit_notification_safely
from services.result import Result

type AccountAction = Literal["unlock", "suspend", "restore"]

_LABELS: dict[AccountAction, str] = {
    "unlock": "🔓 解除锁定",
    "suspend": "⛔ 停用账号",
    "restore": "✅ 恢复账号",
}
# 媒体账号 ID 来自 Webhook；限制字符与长度，使回调数据不超过 Telegram 的 64 字节
_MEDIA_ID = re.compile(r"[0-9A-Za-z-]{1,40}")
CALLBACK_PATTERN = rb"^mua_(unlock|suspend|restore)_(\d{1,10})_([0-9A-Za-z-]{1,40})$"


@dataclass(frozen=True, slots=True)
class AlertOutcome:
    """一次按钮操作的结果，以及告警应显示的新按钮。"""

    result: Result
    buttons: list[list[Any]] | None = None
    # 操作未生效且账号状态与告警一致，保留原按钮以便重试
    keep_message: bool = False


def _user_card_url(user_id: int) -> str:
    bot_name = (get_settings().telegram_bot_name or "").lstrip("@").strip()
    return f"https://t.me/{bot_name}?startapp=user_info_{user_id}" if bot_name else ""


def _buttons(
    server_id: int,
    media_id: str,
    actions: list[AccountAction],
    account: MediaUser | None,
) -> list[list[Any]] | None:
    rows: list[list[Any]] = []
    if actions and _MEDIA_ID.fullmatch(media_id):
        rows.append(
            [
                Button.inline(
                    _LABELS[action], f"mua_{action}_{server_id}_{media_id}".encode()
                )
                for action in actions
            ]
        )
    if account is not None and (url := _user_card_url(account.id)):
        rows.append([Button.url("👤 查看用户卡片", url)])
    return rows or None


def _describe(account: MediaUser, now: datetime) -> str:
    if account.is_admin_bound:
        return "绑定的服务器管理员账号"
    reasons = describe_restrictions(account)
    if account.is_admin_suspended:
        reasons.insert(0, "已被管理员停用")
    elif not reasons and account.expires_at <= now:
        reasons.append("已过期，需续期或延长有效期")
    return "；".join(reasons)


class LoginAlertService:
    """为登录锁定与登录异常告警提供账号处理入口。"""

    def __init__(self, app: FastAPI, session: AsyncSession) -> None:
        self.app = app
        self.media_repo = MediaRepository(session)
        self.moderation = AccountModeration(app, session)

    async def report_locked_out(
        self, server: ServerInstance, server_name: str, media_id: str, media_name: str
    ) -> None:
        """向管理员发送账号锁定告警，并提醒账号本人可以重置密码解除锁定。"""
        server_id = server.id
        reminder = None
        account = None
        if media_id:
            account = await self.media_repo.find_by_media_user(server_id, media_id)

        status, buttons, user_id = "", None, 0
        if account is not None:
            status = _describe(account, utc_now())
            actions = self._actions(account, locked=True)
            buttons = _buttons(server_id, account.media_id, actions, account)
            # 账号另有停用原因时，重置密码不能恢复登录
            if not account.is_admin_suspended and not describe_restrictions(account):
                user_id = account.id
                reminder = LoginLockedPayload(
                    server_name=server.name,
                    media_name=account.media_name,
                    is_temporary=server.server_type == ServerType.EMBY,
                )
                status = "；".join(filter(None, [status, "用户可自行重置密码解锁"]))
        elif media_id:
            status = "不是由本程序管理的账号"
            buttons = _buttons(server_id, media_id, ["unlock", "suspend"], None)

        await emit_notification_safely(
            self.app,
            MediaUserLockedOutPayload(
                server_name=server_name,
                media_user_name=media_name,
                media_user_id=media_id,
                account_status=status,
                buttons=buttons,
            ),
            server_id=server_id,
            source_key=f"media_lockout:{server_id}:{media_id or media_name}",
            session=self.media_repo.session,
        )
        if reminder is not None:
            await remind_login_locked(
                self.app,
                reminder,
                user_id=user_id,
                server_id=server_id,
                session=self.media_repo.session,
            )

    async def for_failed_logins(
        self, server_id: int, username: str
    ) -> tuple[str, list[list[Any]] | None]:
        """返回登录异常告警中的账号情况与按钮。

        用户名由登录者任意填写，只有与本程序管理的账号一致时才提供按钮。
        """
        if not username.strip():
            return "", None
        account = await self.media_repo.find_by_media_name(server_id, username)
        if account is None:
            return "", None
        return _describe(account, utc_now()), _buttons(
            server_id, account.media_id, self._actions(account, locked=False), account
        )

    async def handle(
        self, action: AccountAction, server_id: int, media_id: str, operator_name: str
    ) -> AlertOutcome:
        """执行按钮操作，并按账号的最新状态生成按钮。

        告警可能同时发给多位管理员，因此每次都以当前状态为准，而不是告警发出时的状态。
        """
        account = await self.media_repo.find_by_media_user(server_id, media_id)
        if account is None:
            return await self._handle_unmanaged(action, server_id, media_id)

        user_id = account.id
        if action == "suspend":
            result = await self.moderation.suspend(
                user_id, server_id, operator_name=operator_name
            )
        elif action == "restore":
            result = await self.moderation.restore(
                user_id, server_id, operator_name=operator_name
            )
        else:
            result = await self.moderation.unlock(
                user_id, server_id, operator_name=operator_name
            )
        account = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
        if account is None:
            return AlertOutcome(result)
        # 操作被拒绝时，只有账号已被其他管理员处理过才需要更换按钮
        is_stale = (action == "restore") != bool(account.is_admin_suspended)
        return AlertOutcome(
            result,
            _buttons(
                server_id,
                account.media_id,
                self._actions(account, locked=False),
                account,
            ),
            keep_message=not result.success and not is_stale,
        )

    async def _handle_unmanaged(
        self, action: AccountAction, server_id: int, media_id: str
    ) -> AlertOutcome:
        """直接处理服务器上不由本程序管理的账号，本地没有可保存的状态。"""
        disable = action == "suspend"
        outcome = await sync_external_disabled_state(
            self.moderation.media_clients.get(server_id),
            media_id=media_id,
            target_disabled=disable,
            log_context="处理登录锁定告警",
            server_id=server_id,
        )
        if not outcome.ok:
            return AlertOutcome(
                Result(
                    False,
                    "媒体服务器未连接，或拒绝了操作（管理员账号不能停用），请到服务器后台处理。",
                ),
                keep_message=True,
            )
        done = {"unlock": "解除锁定", "suspend": "停用", "restore": "恢复"}[action]
        return AlertOutcome(
            Result(True, f"已在媒体服务器上{done}该账号。"),
            _buttons(server_id, media_id, ["restore" if disable else "suspend"], None),
        )

    @staticmethod
    def _actions(account: MediaUser, *, locked: bool) -> list[AccountAction]:
        if account.is_admin_suspended:
            return ["restore"]
        actions: list[AccountAction] = []
        if locked and not describe_restrictions(account):
            actions.append("unlock")
        if not account.is_admin_bound:
            actions.append("suspend")
        return actions
