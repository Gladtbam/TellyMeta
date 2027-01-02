"""媒体账号的登录用户名：填写规则、改名与收费。"""

import contextlib
import unicodedata

from httpx2 import HTTPError, HTTPStatusError
from loguru import logger

from clients.media_service import MediaService
from core.economy_policy import RenameQuote, quote_rename
from core.media_utils import get_account_lock, get_media_name_lock, media_ids_match
from core.telegram_message import TelegramMessage
from models.orm import MediaUser, ScoreReason, ServerInstance
from repositories.config_repo import ConfigRepository
from services.accounts.base import AccountBase
from services.result import Result

MEDIA_NAME_MIN_LENGTH = 2
MEDIA_NAME_MAX_LENGTH = 32
_PUNCTUATION = frozenset("_-")

# 没有填写用户名时写入 ``Result.extra_data``，小程序据此显示填写界面
MEDIA_NAME_REQUIRED = "media_name_required"

_UNREACHABLE = "暂时无法连接媒体服务器，请稍后重试。"


def _is_alphanumeric(char: str) -> bool:
    category = unicodedata.category(char)
    return category.startswith("L") or category == "Nd"


def normalize_media_name(raw: str) -> str:
    """统一全角与半角写法并检查用户名；只允许 Emby 与 Jellyfin 都接受的字符。

    Raises:
        ValueError: 用户名不符合要求，消息可直接展示给用户。
    """
    name = unicodedata.normalize("NFKC", raw).strip()
    if not MEDIA_NAME_MIN_LENGTH <= len(name) <= MEDIA_NAME_MAX_LENGTH:
        raise ValueError(
            f"用户名需要 {MEDIA_NAME_MIN_LENGTH} 到 {MEDIA_NAME_MAX_LENGTH} 个字符。"
        )
    if not all(_is_alphanumeric(char) or char in _PUNCTUATION for char in name):
        raise ValueError("用户名只能使用中文、字母、数字和 _ -，不能有空格或点。")
    if not (_is_alphanumeric(name[0]) and _is_alphanumeric(name[-1])):
        raise ValueError("用户名的开头和结尾不能是 _ -。")
    return name


def is_same_media_name(first: str | None, second: str) -> bool:
    """两种媒体服务器都不区分用户名的大小写。"""
    return (first or "").casefold() == second.casefold()


class AccountRename(AccountBase):
    """修改媒体账号的登录用户名。"""

    async def rename_account(
        self, user_id: int, server_id: int, new_name: str
    ) -> Result:
        """修改用户在指定服务器上的登录用户名，密码与账号状态不变。

        按服务器设置的价格扣除积分；安全锁定时发放的免费机会优先使用。没有改成时全额退回。

        Args:
            user_id: 账号所属用户的 Telegram ID。
            server_id: 目标媒体服务器 ID。
            new_name: 用户填写的新用户名。
        """
        try:
            name = normalize_media_name(new_name)
        except ValueError as exc:
            return Result(False, str(exc))

        async with (
            get_account_lock(user_id, server_id),
            get_media_name_lock(server_id, name),
        ):
            await self.media_repo.end_clean_read_tx()
            account = await self.media_repo.get_by_id(user_id, server_id, fresh=True)
            server = await self.server_repo.get_by_id(server_id, fresh=True)
            if account is None or server is None:
                return Result(False, "未找到该账号。")
            client: MediaService | None = self.media_clients.get(server_id)
            if client is None:
                return Result(False, _UNREACHABLE)
            try:
                users = await client.list_users()
            except HTTPError, ValueError:
                return Result(False, _UNREACHABLE)

            # 以媒体服务器上的用户名为准：可能在其后台改过名，或上次改名没有收到响应
            current = next(
                (u for u in users if media_ids_match(str(u.Id), account.media_id)),
                None,
            )
            if current is None:
                return Result(False, "媒体服务器上找不到您的账号，请联系管理员。")
            # 已在媒体服务器后台改成这个名字时，只同步记录
            if current.Name != name and (
                reason := self._find_blocked_reason(user_id, name)
            ):
                return Result(False, reason)
            if any(
                user is not current and is_same_media_name(user.Name, name)
                for user in users
            ):
                return Result(False, f"用户名 {name} 已被使用，请换一个。")
            old_name = account.media_name
            if current.Name == name == old_name:
                return Result(False, "新用户名和现在的一样。")
            if current.Name == name:
                await self.media_repo.set_media_name(account, name)
            elif error := await self._pay_and_rename(client, server, account, name):
                return Result(False, error)
            is_locked = account.is_security_locked

        logger.info(
            "用户修改了媒体账号用户名: user_id={}, server_id={}, old={}, new={}",
            user_id,
            server_id,
            old_name,
            name,
        )
        hint = (
            "账号仍处于安全锁定，重置密码后才能使用。"
            if is_locked
            else "密码不变，下次登录请使用新用户名。"
        )
        return Result(
            True,
            TelegramMessage.render_markdown(t"用户名已改为 **{name}**。{hint}"),
        )

    async def _quote(self, server: ServerInstance, account: MediaUser) -> RenameQuote:
        return quote_rename(
            server,
            await self.telegram_repo.get_renew_score(scope="rename"),
            has_free_rename=account.free_rename,
            points_enabled=self.config_repo.is_points_enabled(),
            points_rename_enabled=self.config_repo.is_points_feature_enabled(
                ConfigRepository.KEY_ENABLE_POINTS_RENAME
            ),
        )

    async def _pay_and_rename(
        self,
        client: MediaService,
        server: ServerInstance,
        account: MediaUser,
        name: str,
    ) -> str:
        """扣除积分并改名；成功时返回空字符串，否则返回给用户的说明。"""
        quote = await self._quote(server, account)
        if not quote.is_open:
            return "管理员已关闭积分改名，暂时无法修改用户名。"
        user_id, server_name = account.id, server.name
        if quote.cost and not await self.telegram_repo.deduct_score_if_sufficient(
            user_id, quote.cost, reason=ScoreReason.RENAME, detail=server_name
        ):
            return f"您的积分不足，修改用户名需要 {quote.cost} 积分。"
        if error := await self._rename_external(client, account.media_id, name):
            if quote.cost:
                await self.telegram_repo.update_score(
                    user_id, quote.cost, reason=ScoreReason.RENAME, detail=server_name
                )
            return error
        await self.media_repo.set_media_name(
            account, name, use_free_rename=quote.uses_free_rename
        )
        return ""

    @staticmethod
    async def _rename_external(client: MediaService, media_id: str, name: str) -> str:
        """在媒体服务器上改名；成功时返回空字符串，否则返回给用户的说明。"""
        try:
            await client.rename_user(media_id, name)
            return ""
        except HTTPStatusError as exc:
            if exc.response.status_code in (400, 409):
                return f"媒体服务器不接受用户名 {name}，请换一个。"
        except HTTPError, ValueError:
            pass
        # 没有收到成功响应时，服务器可能已经改好
        with contextlib.suppress(HTTPError, ValueError):
            user = await client.get_user_info(media_id)
            if user is not None and user.Name == name:
                return ""
        return "改名没有成功，请稍后重试。"
