import asyncio
import contextlib
import inspect
import time
from collections.abc import Callable, Mapping
from datetime import datetime
from functools import partial
from typing import Any, ClassVar, Literal, NamedTuple, cast

import python_socks
from fastapi import FastAPI
from loguru import logger
from telethon import TelegramClient, errors, utils
from telethon.errors.rpcerrorlist import (
    ChannelInvalidError,
    PeerIdInvalidError,
    UserIdInvalidError,
    UserNotParticipantError,
)
from telethon.events.common import EventBuilder
from telethon.hints import MarkupLike
from telethon.tl import functions
from telethon.tl.types import (
    BotCommand,
    BotCommandScopeChats,
    BotCommandScopeDefault,
    BotCommandScopePeer,
    BotCommandScopePeerUser,
    Channel,
    ChannelParticipantBanned,
    ChannelParticipantCreator,
    ChannelParticipantLeft,
    ChannelParticipantsAdmins,
    Chat,
    ChatBannedRights,
    JoinChatBotResultApproved,
    JoinChatBotResultDeclined,
    JoinChatBotResultQueued,
    JoinChatBotResultWebView,
    KeyboardInlineButton,
    Message,
    ReplyInlineMarkup,
    UpdateNewChannelMessage,
    User,
)

from core.config import get_data_dir, get_settings

settings = get_settings()

DATA_DIR = get_data_dir()
DATA_DIR.mkdir(parents=True, exist_ok=True)

# Telethon 自行重连失败后，由 ``keep_connected`` 按此间隔继续重试，每次失败后加倍
_RECONNECT_MIN_DELAY_SECONDS = 2.0
_RECONNECT_MAX_DELAY_SECONDS = 60.0
# Telegram 拒绝登录（如 Bot Token 失效）时重试无助于恢复，拉长间隔以免触发登录限流
_LOGIN_REJECTED_DELAY_SECONDS = 300.0
# 连接保持超过该时长才视为恢复稳定并重置间隔，避免刚连上就断开时频繁重连
_STABLE_CONNECTION_SECONDS = 60.0
# 单次重连的时限：代理可连接但上游不通时，登录请求会一直收不到响应
_RECONNECT_TIMEOUT_SECONDS = 120.0
# 断线期间其它调用等待恢复的最长时间
_ONLINE_WAIT_SECONDS = 30.0
# 按昵称搜索群成员的数量与时间上限
_MEMBER_SEARCH_LIMIT = 50
_MEMBER_SEARCH_SECONDS = 5.0


def _normalize_edit_buttons(buttons: MarkupLike | None) -> MarkupLike | None:
    """规范化编辑消息时的按钮参数，避免向 EditMessageRequest 传入空按钮结构。

    Telegram MTProto 的 ``messages.editMessage`` 在携带空 ``ReplyInlineMarkup(rows=[])``
    或由空列表生成的空 ``ReplyKeyboardMarkup(rows=[])`` 时会返回 ``REPLY_MARKUP_INVALID``；
    显式传入 ``None``（不设置 ``reply_markup`` 字段）才会安全清除原消息的内联按钮。
    """
    if buttons is None:
        return None
    if isinstance(buttons, ReplyInlineMarkup):
        has_buttons = any(getattr(row, "buttons", None) for row in (buttons.rows or ()))
        return buttons if has_buttons else None
    if isinstance(buttons, (list, tuple)):
        non_empty_rows = [
            row
            for row in buttons
            if (isinstance(row, (list, tuple)) and len(row) > 0)
            or (not isinstance(row, (list, tuple)) and row is not None)
        ]
        return cast(MarkupLike, non_empty_rows) if non_empty_rows else None
    return buttons


class ChatAdmin(NamedTuple):
    """主群管理员。"""

    user: User
    is_creator: bool


class JoinGuard(NamedTuple):
    """本 Bot 担任主群审核 Bot 的情况；两项都满足时，申请入群会直接弹出小程序。"""

    # Bot 自身的设置中允许担任审核 Bot
    is_allowed: bool
    # 群主已在群内指定本 Bot
    is_assigned: bool


class MemberList(NamedTuple):
    """主群的成员列表。"""

    # 仍在群内的成员 ID，以及对应的账号是否已注销
    deleted_by_id: dict[int, bool]
    # Telegram 记录的成员总数
    total: int

    @property
    def is_complete(self) -> bool:
        """是否取到了全部成员；成员过多时 Telegram 只提供其中一部分。"""
        return 0 < self.total <= len(self.deleted_by_id)


def is_account_deleted(result: Any, user_id: int) -> bool:
    """查到的成员是否已注销 Telegram 账号；注销后仍可能留在成员列表中。"""
    return any(user.id == user_id and user.deleted for user in result.users)


def is_in_chat(member: Any) -> bool:
    """成员记录是否表示仍在群内；曾被限制或封禁的人离群后，Telegram 仍会保留其记录。"""
    if isinstance(member, ChannelParticipantBanned):
        return not (member.left or member.banned_rights.view_messages)
    return member is not None and not isinstance(member, ChannelParticipantLeft)


def is_banned(member: Any) -> bool:
    """成员记录是否表示已被移出，并禁止再次加入。"""
    return isinstance(member, ChannelParticipantBanned) and bool(
        member.banned_rights.view_messages
    )


def is_muted(member: Any) -> bool:
    """成员是否被禁止在群里发言；限时禁言到期后，记录不一定会立即消失。"""
    if not isinstance(member, ChannelParticipantBanned):
        return False
    rights = member.banned_rights
    until = rights.until_date
    # Telegram 以时间戳 0 表示永久
    is_expired = until is not None and 0 < until.timestamp() <= time.time()
    return bool(rights.send_messages) and not is_expired


class TelethonClientWarper:
    _handlers: ClassVar[list[tuple[Callable, EventBuilder]]] = []

    def __init__(self, app: FastAPI) -> None:
        self.app = app
        proxy_dict = None
        if settings.proxy:
            try:
                ptype, host, port, username, password = python_socks.parse_proxy_url(
                    settings.proxy
                )
                proxy_dict = {
                    "proxy_type": ptype.value,
                    "addr": host,
                    "port": port,
                    "username": username,
                    "password": password,
                    "rdns": True,
                }
            except (ValueError, KeyError, TypeError) as e:
                # 代理地址可能包含密码，不能写入日志
                logger.error(
                    "无法解析 .env 中的 proxy，将直接连接: {}", type(e).__name__
                )

        kwargs = {}
        if proxy_dict:
            kwargs["proxy"] = proxy_dict

        self.client = TelegramClient(
            str(DATA_DIR / "telegram"),
            settings.telegram_api_id,
            settings.telegram_api_hash,
            # 否则 Telegram 持续故障时只抛出 ValueError，无法与参数错误区分并安排重试
            raise_last_call_error=True,
            **kwargs,
        )
        self.chat_id = settings.telegram_chat_id
        # 缓存当前 Bot 自身的用户 ID，避免频繁调用 get_me()
        self._cached_me_id: int | None = None
        self._cached_chat_title: str | None = None
        # 已连接且登录成功；断线后由 keep_connected 清除
        self._online = asyncio.Event()
        # 连接成功到程序准备好之间也会收到事件，须等配置与调度器就绪后再处理
        self._ready = asyncio.Event()
        self._register_handlers()

    @staticmethod
    def handler(event_builder: EventBuilder, *, first: bool = False):
        """静态装饰器
        用于注册事件处理器

        Args:
            event_builder: 要处理的事件。
            first: 先于其他处理器执行，可以抛出 ``StopPropagation`` 拦截事件。
        """

        def decorator(func: Callable):
            handlers = TelethonClientWarper._handlers
            handlers.insert(0 if first else len(handlers), (func, event_builder))
            return func

        return decorator

    def _register_handlers(self) -> None:
        """注册所有处理器"""
        for func, event_builder in self._handlers:
            self.client.add_event_handler(partial(self._handle, func), event_builder)

    async def _handle(self, func: Callable, event: Any) -> None:
        await self._ready.wait()
        await func(self.app, event)

    def start_receiving(self) -> None:
        """开始处理事件，包括启动期间已经收到的。"""
        self._ready.set()

    def stop_receiving(self) -> None:
        """不再接收新事件；停机时须在关闭调度器之前调用，否则新登记的任务会丢失。"""
        for callback, event_builder in self.client.list_event_handlers():
            self.client.remove_event_handler(callback, event_builder)

    async def connect(self) -> None:
        """连接并登录 Telegram；仅供启动流程与 ``keep_connected`` 调用。"""
        try:
            await self.client.start(bot_token=settings.telegram_bot_token)  # type: ignore
        except errors.SessionPasswordNeededError:
            logger.error(
                "Two-step verification is enabled. Please provide the password."
            )
            raise
        self._online.set()

    async def disconnect(self) -> None:
        """断开与 Telegram 的连接；须先停止 ``keep_connected``，否则会被重新连接。"""
        self._online.clear()
        await self.client.disconnect()  # type: ignore

    async def is_connected(self) -> bool:
        """检查是否已连接并登录 Telegram。"""
        return self._online.is_set() and self.client.is_connected()

    async def _wait_until_online(self) -> None:
        """断线时等待后台重连。

        Raises:
            ConnectionError: 等待超时仍未恢复。
        """
        if await self.is_connected():
            return
        # Telethon 刚放弃重连时 keep_connected 可能尚未察觉
        self._online.clear()
        try:
            async with asyncio.timeout(_ONLINE_WAIT_SECONDS):
                await self._online.wait()
        except TimeoutError:
            raise ConnectionError("Telegram 连接已断开，正在自动重连") from None

    async def _reconnect(self) -> None:
        """清理上次残留的连接后重新登录，并补收断线期间的消息。"""
        # 登录中途失败时底层连接仍在，不先断开会被误认为已登录
        await self.client.disconnect()  # type: ignore
        await self.connect()
        await self.client.catch_up()

    async def keep_connected(self) -> None:
        """保持在线直到任务被取消。

        Telethon 只能自行恢复短暂断线，连续失败后会彻底断开，此后由本协程持续重连。
        """
        delay = _RECONNECT_MIN_DELAY_SECONDS
        while True:
            online_since: float | None = None
            rejected = False
            try:
                if not self._online.is_set():
                    async with asyncio.timeout(_RECONNECT_TIMEOUT_SECONDS):
                        await self._reconnect()
                    logger.info("Telegram 已恢复连接")
                online_since = time.monotonic()
                await self.client.run_until_disconnected()  # type: ignore
                reason = "连接已关闭"
            except asyncio.CancelledError:
                # 连接关闭时 Telethon 会取消未完成的请求，须与停机时的任务取消区分
                task = asyncio.current_task()
                if task is None or task.cancelling():
                    raise
                reason = "连接已关闭"
            except errors.FloodWaitError as exc:
                delay = max(delay, float(exc.seconds or 0))
                reason = str(exc)
            except (errors.UnauthorizedError, errors.BadRequestError) as exc:
                # 在线时会话失效可立即重新登录；重新登录仍被拒绝才需要人工处理
                rejected = online_since is None
                reason = str(exc)
            except Exception as exc:  # pylint: disable=broad-exception-caught
                reason = str(exc) or type(exc).__name__
            finally:
                self._online.clear()

            if (
                online_since is not None
                and time.monotonic() - online_since >= _STABLE_CONNECTION_SECONDS
            ):
                delay = _RECONNECT_MIN_DELAY_SECONDS
            if rejected:
                delay = max(delay, _LOGIN_REJECTED_DELAY_SECONDS)
                logger.error(
                    "Telegram 拒绝登录，请检查 Bot Token，将于 {:.0f} 秒后重试: {}",
                    delay,
                    reason,
                )
            else:
                logger.warning(
                    "Telegram 连接已断开，将于 {:.0f} 秒后重连: {}", delay, reason
                )
            await asyncio.sleep(delay)
            delay = min(delay * 2, _RECONNECT_MAX_DELAY_SECONDS)

    async def get_user_name(
        self, user_id: int | str, need_username: bool = False
    ) -> str | Literal[False] | None:
        """获取用户的名称或用户名
        Args:
            user_id (int | str): 用户的ID或用户名
            need_username (bool): 是否需要返回用户名，默认为False
        Returns:
            str | bool: 返回用户名或名称，如果不存在则返回False
        """
        await self._wait_until_online()
        try:
            entity = await self.client.get_entity(user_id)
            if isinstance(entity, User):
                if entity.bot:
                    logger.warning("用户ID {} 对应的是机器人，非用户实体。", user_id)
                    return False
                if need_username:
                    return entity.username if entity.username else False
                return entity.first_name
            if isinstance(entity, (Channel, Chat)):
                logger.warning("用户ID {} 对应的是频道/群组，非用户实体。", user_id)
                return False
        except errors.UsernameNotOccupiedError as e:
            logger.error("用户名 {} 不存在：{}", user_id, e)
            return False
        except errors.UserIdInvalidError as e:
            logger.error("用户ID {} 无效：{}", user_id, e)
            return False

    async def set_command_menu(
        self,
        commands: Mapping[str, str],
        place: Literal["private", "main_group", "other_groups"],
        user_id: int | None = None,
    ) -> None:
        """设置输入 ``/`` 时显示的指令菜单。

        Args:
            commands: 指令名与说明；为空时移除该范围的菜单，改为显示更大范围的。
            place: 显示范围。私聊使用默认范围，与 BotFather 中设置的是同一份。
            user_id: 只对主群中的这个人显示，仅用于 ``main_group``。
        """
        await self._wait_until_online()
        if place == "private":
            scope = BotCommandScopeDefault()
        elif place == "other_groups":
            scope = BotCommandScopeChats()
        else:
            chat = await self.client.get_input_entity(self.chat_id)
            if user_id is None:
                scope = BotCommandScopePeer(chat)
            else:
                user = await self.client.get_input_entity(user_id)
                scope = BotCommandScopePeerUser(chat, utils.get_input_user(user))
        if commands:
            items = [BotCommand(name, text) for name, text in commands.items()]
            request = functions.bots.SetBotCommandsRequest(scope, "", items)
        else:
            request = functions.bots.ResetBotCommandsRequest(scope, "")
        await self.client(request)

    async def get_chat_admins(self) -> list[ChatAdmin]:
        """获取主群的全部管理员（不含机器人），群组创建者排在最前。"""
        await self._wait_until_online()
        admins: list[ChatAdmin] = []
        try:
            async for user in self.client.iter_participants(
                self.chat_id, filter=ChannelParticipantsAdmins()
            ):
                if not user.bot:
                    is_creator = isinstance(user.participant, ChannelParticipantCreator)
                    admins.append(ChatAdmin(user, is_creator))
        except errors.PeerIdInvalidError as e:
            logger.error("无法获取 {} 的管理员：{}", self.chat_id, e)
        return sorted(admins, key=lambda admin: not admin.is_creator)

    async def get_all_members(self) -> MemberList:
        """获取主群的成员列表；隐藏了成员的群，只有管理员 Bot 能取到完整列表。"""
        await self._wait_until_online()
        deleted_by_id = {
            user.id: bool(user.deleted)
            async for user in self.client.iter_participants(self.chat_id)
            if is_in_chat(user.participant)
        }
        # 在取完列表之后查询总数：期间有人加入时视为不完整
        full = await self.client(
            functions.channels.GetFullChannelRequest(self.chat_id)  # type: ignore
        )
        return MemberList(deleted_by_id, full.full_chat.participants_count or 0)

    async def find_users(self, text: str, *, by_username: bool = False) -> set[int]:
        """按昵称或用户名查找主群成员的 ID；``by_username`` 时也查找已退群的用户。"""
        async with asyncio.timeout(_MEMBER_SEARCH_SECONDS):
            await self._wait_until_online()
            found = {
                user.id
                async for user in self.client.iter_participants(
                    self.chat_id, search=text, limit=_MEMBER_SEARCH_LIMIT
                )
                if not user.bot
            }
            if by_username and not found:
                with contextlib.suppress(ValueError, errors.UsernameInvalidError):
                    entity = await self.client.get_entity(text)
                    if isinstance(entity, User) and not entity.bot:
                        found.add(entity.id)
        return found

    async def get_participant(self, user_id: int) -> Any | None:
        """获取指定用户在主群中的成员信息
        Args:
            user_id (int): 用户ID
        Returns:
            成员信息；用户不在群内（含被限制后已离开）时返回 ``None``
        """
        result = await self._find_participant(user_id)
        return result if result and is_in_chat(result.participant) else None

    async def is_banned(self, user_id: int) -> bool:
        """用户是否已被移出群组并禁止再次加入。"""
        result = await self._find_participant(user_id)
        return result is not None and is_banned(result.participant)

    async def _find_participant(self, user_id: int) -> Any | None:
        """查询主群保存的成员记录；被移出或限制过的人离群后仍有记录。"""
        await self._wait_until_online()
        try:
            return await self.client(
                functions.channels.GetParticipantRequest(
                    channel=self.chat_id,  # type: ignore
                    participant=await self.client.get_input_entity(user_id),
                )
            )
        except UserNotParticipantError:
            logger.warning("用户 {} 不是频道/群组 {} 的成员。", user_id, self.chat_id)
            return None

    async def get_mute_source(self, user_id: int) -> Literal["bot", "admin"] | None:
        """返回成员当前的禁言来自 Bot 还是其他管理员；未被禁言时返回 ``None``。"""
        result = await self.get_participant(user_id)
        if result is None or not is_muted(result.participant):
            return None
        return (
            "bot"
            if result.participant.kicked_by == await self.get_own_id()
            else "admin"
        )

    async def get_own_id(self) -> int | None:
        """返回 Bot 自身的用户 ID。"""
        if self._cached_me_id is None:
            self._cached_me_id = getattr(await self.client.get_me(), "id", None)
        return self._cached_me_id

    async def get_chat_title(self) -> str:
        """返回主群名称；仅查询一次，改名后重启程序生效。"""
        title = self._cached_chat_title
        if title is None:
            await self._wait_until_online()
            chat = await self.client.get_entity(self.chat_id)
            title = self._cached_chat_title = getattr(chat, "title", None) or ""
        return title

    async def show_join_page(self, query_id: int, url: str) -> None:
        """向申请入群的用户直接弹出小程序页面；Telegram 要求在收到申请后 10 秒内调用。"""
        await self._answer_join_query(query_id, JoinChatBotResultWebView(url=url))

    async def leave_join_request_to_admins(self, query_id: int) -> None:
        """把入群申请留给其他管理员审批。"""
        await self._answer_join_query(query_id, JoinChatBotResultQueued())

    async def _answer_join_query(self, query_id: int, result: Any) -> bool:
        await self._wait_until_online()
        return bool(
            await self.client(
                functions.bots.SetJoinChatResultsRequest(query_id, result)
            )
        )

    async def get_join_guard(self) -> JoinGuard:
        """查询申请入群时能否直接弹出小程序。"""
        await self._wait_until_online()
        me: Any = await self.client.get_me()
        full: Any = await self.client(
            functions.channels.GetFullChannelRequest(
                await self.client.get_input_entity(self.chat_id)  # type: ignore
            )
        )
        return JoinGuard(
            is_allowed=bool(me.bot_guard),
            is_assigned=full.full_chat.guard_bot_id == me.id,
        )

    async def answer_join_request(
        self, user_id: int, *, approved: bool, query_id: int | None = None
    ) -> bool:
        """批准或拒绝加入主群的申请，需要「邀请用户」的管理员权限。

        Args:
            user_id: 申请者的 Telegram ID。
            approved: 是否批准。
            query_id: 由本 Bot 担任审核 Bot 时收到的查询编号。

        Returns:
            申请已撤回，或已由其他管理员处理时返回 ``False``。
        """
        if query_id is not None:
            result = (
                JoinChatBotResultApproved() if approved else JoinChatBotResultDeclined()
            )
            try:
                if await self._answer_join_query(query_id, result):
                    return True
            except errors.BadRequestError as exc:
                # 查询已失效，例如管理员中途换了审核 Bot；申请可能仍在等待审批
                logger.warning("回复用户 {} 的入群查询失败: {}", user_id, exc)
        await self._wait_until_online()
        try:
            await self.client(
                functions.messages.HideChatJoinRequestRequest(
                    peer=await self.client.get_input_entity(self.chat_id),  # type: ignore
                    user_id=await self.client.get_input_entity(user_id),  # type: ignore
                    approved=approved,
                )
            )
        except errors.HideRequesterMissingError, errors.UserAlreadyParticipantError:
            return False
        return True

    async def send_message(
        self,
        chat_id: str | int,
        message: str,
        file: Any = None,
        buttons: MarkupLike | list[list[KeyboardInlineButton]] | None = None,
        reply_to: int | Message | None = None,
        **kwargs,
    ) -> Message:
        """发送消息到指定的聊天ID
        Args:
            message (str): 要发送的消息内容
            chat_id (str): 目标聊天ID
        """
        await self._wait_until_online()
        try:
            return await self.client.send_message(
                chat_id,
                message,
                file=file,
                buttons=cast(MarkupLike | None, buttons),
                reply_to=reply_to,  # type: ignore
                **kwargs,
            )
        except errors.FloodWaitError as e:
            logger.error("Failed to send message: {}", e)
            raise

    async def _resolve_existing_inline_markup(
        self, chat_id: str | int, message_id: int
    ) -> ReplyInlineMarkup | None:
        """读取目标消息当前附带的内联按钮，供未显式改写或清空按钮时保留原布局。"""
        get_messages = getattr(self.client, "get_messages", None)
        if not inspect.iscoroutinefunction(get_messages):
            return None
        with contextlib.suppress(errors.RPCError, ValueError, TypeError):
            existing_msg = await get_messages(chat_id, ids=message_id)
            existing_markup = getattr(existing_msg, "reply_markup", None)
            if isinstance(existing_markup, ReplyInlineMarkup):
                normalized = _normalize_edit_buttons(existing_markup)
                if isinstance(normalized, ReplyInlineMarkup):
                    return normalized
        return None

    async def edit_message(
        self,
        chat_id: str | int,
        message_id: int,
        new_content: str,
        *,
        buttons: MarkupLike | None = None,
        clear_buttons: bool = False,
        parse_mode: str | None = "markdown",
        file: Any = None,
        link_preview: bool = True,
    ) -> Message:
        """编辑指定聊天中的消息内容。

        Args:
            chat_id: 目标聊天 ID。
            message_id: 要编辑的消息 ID。
            new_content: 新的消息文本内容。
            buttons: 可选的新内联按钮布局；未传入且 ``clear_buttons=False`` 时保留原按钮。
            clear_buttons: 为 ``True`` 时不携带 ``reply_markup``（传 ``None``），清空原消息附带的内联按钮。
            parse_mode: 文本解析模式，默认启用 ``"markdown"`` 以支持用户提及链接。
            file: 可选的新媒体文件（用于猜片等场景原地替换图片）。
            link_preview: 是否显示正文中链接的预览。
        """
        await self._wait_until_online()
        if clear_buttons:
            # MTProto EditMessageRequest 传 ReplyInlineMarkup(rows=[]) 会触发 REPLY_MARKUP_INVALID；
            # 传 None 使底层不携带 reply_markup 字段，从而移除原有内联键盘。
            effective_buttons: MarkupLike | None = None
        elif buttons is not None:
            effective_buttons = _normalize_edit_buttons(buttons)
        else:
            effective_buttons = await self._resolve_existing_inline_markup(
                chat_id, message_id
            )
        try:
            edit_kwargs: dict[str, Any] = {
                "buttons": effective_buttons,
                "parse_mode": parse_mode,
                "link_preview": link_preview,
            }
            if file is not None:
                edit_kwargs["file"] = file
            return await self.client.edit_message(
                chat_id,
                message_id,
                new_content,
                **edit_kwargs,
            )
        except errors.MessageEditTimeExpiredError as e:
            logger.error("无法编辑消息 {}：{}", message_id, e)
            raise

    async def delete_messages(self, chat_id: str | int, message_ids: list[int]) -> None:
        """删除指定聊天中的消息；消息已不存在时不会报错。"""
        await self._wait_until_online()
        await self.client.delete_messages(chat_id, message_ids)

    async def pin_message(
        self,
        chat_id: str | int,
        message_id: int,
        *,
        notify: bool = False,
    ) -> None:
        """置顶指定聊天中的某条消息。

        Args:
            chat_id: 目标群组或频道 ID。
            message_id: 要置顶的正整数消息 ID（严禁传空值以免触发批量取消置顶）。
            notify: 是否向群成员发送置顶提醒通知。
        """
        if (
            not isinstance(message_id, int)
            or isinstance(message_id, bool)
            or message_id <= 0
        ):
            raise ValueError(f"无效的置顶消息 ID: {message_id!r}")
        await self._wait_until_online()
        await self.client.pin_message(chat_id, message_id, notify=notify)

    async def unpin_message(
        self,
        chat_id: str | int,
        message_id: int,
    ) -> None:
        """取消指定聊天中某条消息的置顶状态。

        Args:
            chat_id: 目标群组或频道 ID。
            message_id: 要取消置顶的正整数消息 ID（严禁传空值以免误取消群内全部置顶）。
        """
        if (
            not isinstance(message_id, int)
            or isinstance(message_id, bool)
            or message_id <= 0
        ):
            raise ValueError(f"无效的取消置顶消息 ID: {message_id!r}")
        await self._wait_until_online()
        await self.client.unpin_message(chat_id, message_id)

    async def _edit_banned_rights(
        self, user_id: int, rights: ChatBannedRights, action: str
    ) -> Any:
        """更新用户在主群中的受限权限，返回 Telegram 的响应。"""
        await self._wait_until_online()
        try:
            return await self.client(
                functions.channels.EditBannedRequest(
                    channel=await self.client.get_input_entity(self.chat_id),  # type: ignore
                    participant=await self.client.get_input_entity(user_id),
                    banned_rights=rights,
                )
            )
        except (ChannelInvalidError, UserIdInvalidError) as e:
            logger.error("无法{}用户 {}：{}", action, user_id, e)
            raise

    async def ban_user(self, user_id: int, until_date: datetime | None = None) -> None:
        """禁止用户在群内发言与操作，但保留其成员身份

        若需将用户移出并禁止再次加入，请使用 :meth:`kick_and_ban_participant`；移出群组会触发
        退群清理并删除其媒体账号。

        Args:
            user_id (int): 要封禁的用户ID
            until_date: 封禁截止时间，缺省为永久
        """
        await self._edit_banned_rights(
            user_id,
            ChatBannedRights(
                until_date=until_date,
                send_messages=True,
                send_media=True,
                send_stickers=True,
                send_gifs=True,
                send_games=True,
                send_inline=True,
                embed_links=True,
                send_polls=True,
                change_info=True,
                invite_users=True,
                pin_messages=True,
                manage_topics=True,
                send_photos=True,
                send_videos=True,
                send_roundvideos=True,
                send_audios=True,
                send_voices=True,
                send_docs=True,
                send_plain=True,
            ),
            "封禁",
        )

    async def unban_user(self, user_id: int) -> None:
        """解除用户在群内的全部限制
        Args:
            user_id (int): 要解封的用户ID
        """
        await self._edit_banned_rights(
            user_id, ChatBannedRights(until_date=None), "解封"
        )

    async def kick_participant(self, user_id: int) -> int | None:
        """将用户移出频道/群组
        Args:
            user_id (int): 要移出的用户ID

        Returns:
            Telegram 在群内显示的移出提示的消息 ID；没有提示时为 ``None``。
        """
        await self._wait_until_online()
        try:
            notice = await self.client.kick_participant(self.chat_id, user_id)
            return getattr(notice, "id", None)
        except (PeerIdInvalidError, UserNotParticipantError) as e:
            logger.exception("未能踢出用户 {}：{}", user_id, e)
            raise

    async def kick_and_ban_participant(self, user_id: int) -> int | None:
        """将用户移出群组并禁止其再次加入
        Args:
            user_id (int): 要移出的用户ID

        Returns:
            Telegram 在群内显示的移出提示的消息 ID；没有提示时为 ``None``。
        """
        response = await self._edit_banned_rights(
            user_id,
            ChatBannedRights(until_date=None, view_messages=True),
            "移出并封禁",
        )
        # Bot 自己的操作只出现在响应中，不会触发成员变动事件
        for change in getattr(response, "updates", ()):
            if isinstance(change, UpdateNewChannelMessage):
                return change.message.id
        return None
