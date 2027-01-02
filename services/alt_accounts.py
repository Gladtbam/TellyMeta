"""发现疑似大小号，并执行管理员的处理决定。

几个人的媒体账号在同一台设备上用过，就可能是同一个人。家人共用电视也是如此，因此只提醒
管理员，不会自动处理。数据库只保存设备号的指纹，不保存设备号、设备名称和 IP 地址。
"""

import asyncio
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Literal, NamedTuple

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession
from telethon import Button, errors

from core.config import get_settings
from core.crypto import fingerprint
from core.database import async_session
from core.task_utils import create_background_task
from repositories.alt_account_repo import AltAccountRepository
from repositories.config_repo import ConfigRepository
from repositories.media_repo import MediaRepository
from repositories.server_repo import ServerRepository
from repositories.telegram_repo import TelegramRepository
from services.accounts.moderation import AccountModeration
from services.app_links import user_card_url
from services.group_members import (
    TELEGRAM_ERRORS,
    display_name_or_id,
    get_membership,
)
from services.notification_renderer import SharedDevicePayload, SharedDevicePerson
from services.notification_service import emit_notification_safely
from services.result import Result
from services.verification_service import VerificationService

type AltAction = Literal["stop", "ban", "ok", "undo"]

CALLBACK_PATTERN = rb"^alt_(stop|ban|ok|undo)_(\d{1,9})(?:_(\d{1,19}))?$"

# 播放期间会不断收到同一台设备的事件，这段时间内只记录一次
_RECORD_INTERVAL_SECONDS = 12 * 3600.0
# 有些播放器给所有人用相同的设备号；登录过的人超过这个数量时，不再用这台设备判断
_MAX_PEOPLE = 6
_MAX_BUTTON_NAME = 12
_SUSPEND_REASON = "疑似小号，如有误请联系群组管理员"


@dataclass(frozen=True, slots=True)
class _Person:
    """提醒中的一个人，以及当前可以对其进行的操作。"""

    card: SharedDevicePerson
    is_banned: bool
    can_suspend: bool

    @property
    def user_id(self) -> int:
        return self.card.user_id


class ReviewOutcome(NamedTuple):
    """一次按钮操作的结果，以及提醒应显示的新按钮。"""

    result: Result
    buttons: list[list[Any]] | None


def _mark_newest(people: list[_Person]) -> list[_Person]:
    """标出仍在群内的人中较晚入群的一个；有人入群时间未知时无法比较。"""
    dates = [person.card.joined_at for person in people if not person.is_banned]
    known = [date for date in dates if date is not None]
    if len(known) < 2 or len(known) < len(dates) or known.count(max(known)) > 1:
        return people
    newest = max(known)
    return [
        replace(person, card=replace(person.card, is_newest=True))
        if person.card.joined_at == newest and not person.is_banned
        else person
        for person in people
    ]


def _build_buttons(
    alert_id: int, people: Sequence[_Person], *, is_cleared: bool
) -> list[list[Any]]:
    if is_cleared:
        return [[Button.inline("↩️ 撤销「不是小号」", f"alt_undo_{alert_id}".encode())]]
    rows: list[list[Any]] = []
    for person in people:
        name = person.card.name
        if len(name) > _MAX_BUTTON_NAME:
            name = name[:_MAX_BUTTON_NAME] + "…"
        target = f"{alert_id}_{person.user_id}"
        row = []
        if person.can_suspend:
            row.append(Button.inline(f"⛔ 停用 {name}", f"alt_stop_{target}".encode()))
        if not person.is_banned:
            row.append(Button.inline(f"🚫 移出 {name}", f"alt_ban_{target}".encode()))
        if row:
            rows.append(row)
    rows.append([Button.inline("✅ 不是小号", f"alt_ok_{alert_id}".encode())])
    return rows


class AltAccountService:
    """判断同一台设备上的人是否需要提醒，并处理提醒上的按钮。"""

    def __init__(self, app: Any, session: AsyncSession) -> None:
        self.app = app
        self.session = session
        self.repo = AltAccountRepository(session)
        self.telegram_repo = TelegramRepository(session)

    async def check_device(self, device: str, user_id: int, label: str) -> None:
        """记下某人用过的设备；其他人也用过时，提醒管理员。

        同样的人只提醒一次；其中有人后来被封禁时再提醒一次。

        Args:
            device: 设备号的指纹。
            user_id: 正在使用这台设备的人。
            label: 设备与播放器的名称，只显示在提醒中。
        """
        users = await self.repo.remember_device(device, user_id)
        if not 1 < len(users) <= _MAX_PEOPLE:
            return
        known = await self.repo.find_known_pairs(user_id)
        people = await self._load_people(
            uid for uid in users if not (uid in known and known[uid].is_cleared)
        )
        me = next((person for person in people if person.user_id == user_id), None)
        if me is None or all(person.is_banned for person in people):
            return
        if not any(
            person.user_id not in known
            or (
                (me.is_banned or person.is_banned)
                and not known[person.user_id].is_known_banned
            )
            for person in people
            if person is not me
        ):
            return

        alert_id = await self.repo.create_alert(
            {person.user_id: person.is_banned for person in people}
        )
        await emit_notification_safely(
            self.app,
            SharedDevicePayload(
                people=tuple(person.card for person in people),
                device_label=label,
                has_banned=any(person.is_banned for person in people),
                is_last=len(users) == _MAX_PEOPLE,
                buttons=_build_buttons(alert_id, people, is_cleared=False),
            ),
            source_key=f"shared_device:{alert_id}",
            session=self.session,
        )

    async def handle(
        self, action: AltAction, alert_id: int, user_id: int, operator: str
    ) -> ReviewOutcome:
        """执行管理员的选择，并按最新状态生成按钮。

        提醒可能同时发给多位管理员，因此每次都以当前状态为准，而不是提醒发出时的状态。
        """
        found = await self.repo.get_alert(alert_id)
        if found is None or (action in ("stop", "ban") and user_id not in found[1]):
            return ReviewOutcome(
                Result(False, "这条提醒已过期，请在用户卡片中处理。"), None
            )
        alert, user_ids = found
        is_cleared = alert.is_cleared
        if action == "stop":
            result = await self._suspend(user_id, operator)
        elif action == "ban":
            result = await self._ban(user_id, operator)
        else:
            is_cleared = action == "ok"
            await self.repo.set_cleared(alert_id, is_cleared)
            result = Result(
                True,
                "已标为不是小号，以后不再提醒这几个人。"
                if is_cleared
                else "已撤销，可以继续处理。",
            )
        people = await self._load_people(user_ids)
        return ReviewOutcome(
            result, _build_buttons(alert_id, people, is_cleared=is_cleared)
        )

    async def _suspend(self, user_id: int, operator: str) -> Result:
        """停用某人的全部媒体账号，可以在用户卡片中逐个恢复。"""
        name = await display_name_or_id(self.app.state.telethon_client, user_id)
        if user_id in self.app.state.admin_ids:
            return Result(False, f"{name} 是 Bot 管理员，不能停用。")
        user = await self.telegram_repo.get_by_id(user_id)
        targets = [
            (account.server_id, account.media_name)
            for account in (user.media_users if user else ())
            if not account.is_admin_bound and not account.is_admin_suspended
        ]
        if not targets:
            return Result(False, f"{name} 没有可以停用的媒体账号。")
        moderation = AccountModeration(self.app, self.session)
        failed = []
        for server_id, media_name in targets:
            result = await moderation.suspend(
                user_id, server_id, operator_name=operator, reason=_SUSPEND_REASON
            )
            if not result.success:
                failed.append(f"{media_name}：{result.message}")
        if failed:
            return Result(False, f"{name} 有账号没能停用。{'；'.join(failed)}")
        return Result(
            True, f"已停用 {name} 的 {len(targets)} 个媒体账号，可在用户卡片中恢复。"
        )

    async def _ban(self, user_id: int, operator: str) -> Result:
        """停用媒体账号后移出群组并禁止再次加入，不删除任何数据。"""
        client = self.app.state.telethon_client
        name = await display_name_or_id(client, user_id)
        if user_id in self.app.state.admin_ids:
            return Result(False, f"{name} 是 Bot 管理员，不能移出。")
        suspension = await self._suspend(user_id, operator)
        # 先记下再移出，否则中途出错时，清理退群用户的任务会删除其媒体账号
        await self.repo.add_ban(user_id)
        try:
            notice_id = await client.kick_and_ban_participant(user_id)
        except (errors.RPCError, ConnectionError, ValueError) as exc:
            logger.warning("移出用户 {} 失败: {}", user_id, exc)
            await self.repo.remove_bans([user_id])
            return Result(
                False,
                f"没能移出 {name}，对方可能是群管理员，或 Bot 没有封禁成员的权限。"
                + (suspension.message if suspension.success else ""),
            )
        await self.repo.mark_known_banned(user_id)
        # 到期的验证会以“封禁后解封”移出成员，从而解除这里的封禁
        await VerificationService(self.app, self.session).cancel_verification(user_id)
        if notice_id is not None:
            try:
                await client.delete_messages(
                    get_settings().telegram_chat_id, [notice_id]
                )
            except TELEGRAM_ERRORS as exc:
                logger.warning("删除群内的移出提示失败: {}", exc)
        message = f"已移出 {name} 并禁止再次加入。"
        user = await self.telegram_repo.get_by_id(user_id)
        if user and any(
            not account.is_admin_bound and not account.is_admin_suspended
            for account in user.media_users
        ):
            return Result(True, f"{message}{suspension.message}")
        return Result(True, f"{message}媒体账号已停用，没有删除。")

    async def _load_people(self, user_ids: Iterable[int]) -> list[_Person]:
        """读取各人的资料；没有媒体账号、也没有被封禁的人与大小号无关，不包括在内。"""
        banned_ids = await self.repo.get_banned_ids()
        server_names = {
            server.id: server.name
            for server in await ServerRepository(self.session).get_all()
        }
        people = [
            person
            for user_id in user_ids
            if user_id not in self.app.state.admin_ids
            and (person := await self._load_person(user_id, banned_ids, server_names))
        ]

        def sort_key(person: _Person) -> tuple[bool, float, int]:
            joined_at: datetime | None = person.card.joined_at
            return (
                not person.is_banned,
                joined_at.timestamp() if joined_at else 0.0,
                person.user_id,
            )

        return _mark_newest(sorted(people, key=sort_key))

    async def _load_person(
        self, user_id: int, banned_ids: set[int], server_names: dict[int, str]
    ) -> _Person | None:
        client = self.app.state.telethon_client
        user = await self.telegram_repo.get_by_id(user_id)
        accounts = user.media_users if user else []
        state, joined_at = await get_membership(self.app, user_id)
        is_banned = state == "unknown" and user_id in banned_ids
        if state == "left":
            try:
                is_banned = await client.is_banned(user_id)
            except TELEGRAM_ERRORS as exc:
                logger.warning("无法确认用户 {} 是否被封禁: {}", user_id, exc)
                is_banned = user_id in banned_ids
        if not accounts and not is_banned:
            return None
        status = {"left": "不在群里", "muted": "已被禁言"}.get(state, "")
        return _Person(
            SharedDevicePerson(
                user_id=user_id,
                name=await display_name_or_id(client, user_id),
                accounts=tuple(
                    f"{server_names.get(account.server_id, '未知服务器')} / "
                    f"{account.media_name}"
                    + ("（已停用）" if account.is_admin_suspended else "")
                    for account in accounts
                ),
                score=user.score
                if user and ConfigRepository.is_points_enabled()
                else None,
                joined_at=joined_at,
                status="已被移出并封禁" if is_banned else status,
                card_url=user_card_url(user_id) if user else "",
            ),
            is_banned=is_banned,
            can_suspend=any(
                not account.is_admin_bound and not account.is_admin_suspended
                for account in accounts
            ),
        )


class AltAccountWatch:
    """从登录与播放事件中收集设备，达到条件时提醒管理员。"""

    def __init__(self, app: Any) -> None:
        self._app = app
        # 同一台设备的两次登录不能同时处理，否则会重复提醒
        self._lock = asyncio.Lock()
        self._noted_at: dict[tuple[int, str, str], float] = {}

    def note_device(
        self,
        server_id: int,
        media_user_id: str,
        device_id: str | None,
        *,
        device_name: str | None,
        client_name: str | None,
    ) -> None:
        """记下某个媒体账号正在使用的设备；没有开启检测时忽略。"""
        if (
            not ConfigRepository.is_on(ConfigRepository.KEY_ENABLE_ALT_DETECTION)
            or not media_user_id
            or not device_id
        ):
            return
        now = time.monotonic()
        key = (server_id, media_user_id, device_id)
        if now - self._noted_at.get(key, -_RECORD_INTERVAL_SECONDS) < (
            _RECORD_INTERVAL_SECONDS
        ):
            return
        for known, noted_at in list(self._noted_at.items()):
            if now - noted_at >= _RECORD_INTERVAL_SECONDS:
                del self._noted_at[known]
        self._noted_at[key] = now
        label = " · ".join(filter(None, (device_name, client_name)))
        create_background_task(self._record(server_id, media_user_id, device_id, label))

    async def _record(
        self, server_id: int, media_user_id: str, device_id: str, label: str
    ) -> None:
        async with self._lock, async_session() as session:
            account = await MediaRepository(session).find_by_media_user(
                server_id, media_user_id
            )
            # 服务器管理员账号与 Bot 管理员常用于协助他人，不参与判断
            if (
                account is None
                or account.is_admin_bound
                or account.id in self._app.state.admin_ids
            ):
                return
            await AltAccountService(self._app, session).check_device(
                fingerprint("device", device_id), account.id, label
            )


def get_alt_account_watch(app: Any) -> AltAccountWatch:
    """获取应用共用的 ``AltAccountWatch``。"""
    watch = getattr(app.state, "alt_account_watch", None)
    if watch is None:
        watch = app.state.alt_account_watch = AltAccountWatch(app)
    return watch
