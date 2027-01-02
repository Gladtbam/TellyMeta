"""大小号提醒：同一台设备上出现不同的人时提醒管理员，并按管理员的选择处理。"""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx2
import pytest
from sqlalchemy import delete, select
from telethon import events
from telethon.errors import ChatAdminRequiredError
from telethon.extensions import html as telethon_html
from telethon.tl.types import (
    ChannelParticipant,
    ChannelParticipantAdmin,
    ChannelParticipantBanned,
    ChannelParticipantCreator,
    ChannelParticipantLeft,
    ChatAdminRights,
    ChatBannedRights,
    PeerUser,
    User,
)

from bot.membership import alt_account_handler
from core.config import get_settings
from core.crypto import fingerprint
from core.database import async_session
from core.telegram_manager import TelethonClientWarper
from core.time_utils import utc_now
from jobs.account_patrol import cleanup_inactive_users
from jobs.maintenance import cleanup_login_devices
from models.orm import (
    AltAlert,
    AltAlertMember,
    GroupBan,
    LoginDevice,
    MediaUser,
    PendingVerification,
    TelegramUser,
)
from repositories.config_repo import ConfigRepository
from services.accounts.moderation import AccountModeration
from services.alt_accounts import CALLBACK_PATTERN
from services.user_service import UserService
from tests.deployment import Deployment
from tests.support import AppEnv, login
from tests.test_account_moderation import Alerts

ADMIN, OLD, NEW, THIRD = 1, 11, 12, 13
TV = "raw-device-id-of-tv"
NOTICE_ID = 77


class Group:
    """主群的成员、入群时间与封禁情况。"""

    def __init__(self) -> None:
        start = datetime(2026, 5, 1, 4, tzinfo=UTC)
        self.joined_at = {
            user_id: start + timedelta(days=user_id) for user_id in range(1, 40)
        }
        self.banned: set[int] = set()
        self.muted: set[int] = set()
        self.owner: int | None = None
        self.deleted: set[int] = set()
        self.unreachable = False
        self.ban_error: Exception | None = None

    async def get_participant(self, user_id: int) -> Any:
        if self.unreachable:
            raise ConnectionError
        joined_at = self.joined_at.get(user_id)
        if joined_at is None:
            return None
        if user_id in self.muted:
            rights = ChatBannedRights(None, send_messages=True)
            member = ChannelParticipantBanned(PeerUser(user_id), 1, joined_at, rights)
            return SimpleNamespace(participant=member)
        if user_id == self.owner:
            return SimpleNamespace(
                participant=ChannelParticipantCreator(user_id, ChatAdminRights())
            )
        return SimpleNamespace(
            participant=ChannelParticipant(user_id, joined_at),
            users=[User(user_id, deleted=user_id in self.deleted)],
        )

    async def is_banned(self, user_id: int) -> bool:
        if self.unreachable:
            raise ConnectionError
        return user_id in self.banned

    async def kick_and_ban_participant(self, user_id: int) -> int:
        if self.ban_error:
            raise self.ban_error
        self.joined_at.pop(user_id, None)
        self.banned.add(user_id)
        return NOTICE_ID


class Watch(Alerts):
    """让成员在设备上登录或播放，并查看管理员收到的提醒。"""

    def __init__(self, env: AppEnv, api: httpx2.AsyncClient, group: Group) -> None:
        super().__init__(env, api)
        self.group = group

    async def add_member(self, user_id: int, **fields: Any) -> str:
        media_id = self.media.add_user(f"u{user_id}")
        await self.env.add_account(user_id, self.server_id, media_id, **fields)
        return media_id

    def _fields(self, media_id: str, device_id: str) -> dict[str, Any]:
        if self.kind == "emby":
            return {
                "User": {"Id": media_id, "Name": "x"},
                "Session": {
                    "Id": "s",
                    "DeviceId": device_id,
                    "DeviceName": "客厅 <TV>",
                    "Client": "Infuse",
                },
            }
        return {
            "UserId": media_id.replace("-", ""),
            "NotificationUsername": "x",
            "DeviceId": device_id,
            "DeviceName": "客厅 <TV>",
            "Client": "Infuse",
        }

    async def log_in(self, *media_ids: str, device_id: str = TV) -> None:
        event = "user.authenticated" if self.kind == "emby" else "AuthenticationSuccess"
        for media_id in media_ids:
            await self._post(event, self._fields(media_id, device_id))

    async def play(self, media_id: str, device_id: str = TV) -> None:
        fields = self._fields(media_id, device_id)
        if self.kind == "emby":
            item = {"Name": "片", "Id": "i1", "ServerId": "s", "Type": "Movie"}
            return await self._post("playback.start", {**fields, "Item": item})
        fields |= {
            "ItemId": "i1",
            "Name": "片",
            "ItemType": "Movie",
            "PlaybackPositionTicks": 0,
            "PlaybackPosition": "00:00:00",
            "IsPaused": False,
            "MediaSourceId": "m",
        }
        return await self._post("PlaybackStart", fields)

    def half_a_day_later(self) -> None:
        self.env.app.state.alt_account_watch._noted_at.clear()

    def take(self) -> list[tuple[str, list[str]]]:
        """取出新收到的提醒：文字与按钮的回调数据。"""
        found = []
        for name, args, kwargs in self.env.telegram.calls:
            text = str(kwargs.get("message") or (args[1:] and args[1]) or "")
            if name == "send_message" and "大小号" in text:
                rows = kwargs["buttons"]
                found.append(
                    (
                        text,
                        [button.type.data.decode() for row in rows for button in row],
                    )
                )
        self.env.telegram.calls.clear()
        return found

    def take_one(self) -> tuple[str, dict[str, str]]:
        """取出唯一的提醒；按钮以“操作_用户”为键，不针对某人的只有操作。"""
        [(text, callbacks)] = self.take()
        return text, name_buttons(callbacks)

    async def press(self, data: str, admin_id: int = ADMIN) -> Any:
        assert len(data.encode()) <= 64
        event = MagicMock(spec=events.CallbackQuery.Event, sender_id=admin_id)
        event.pattern_match = re.match(CALLBACK_PATTERN, data.encode())
        assert event.pattern_match
        event.answer, event.edit = AsyncMock(), AsyncMock()
        text, entities = telethon_html.parse("客厅 <code>&lt;TV&gt;</code>")
        event.get_message = AsyncMock(
            return_value=SimpleNamespace(message=text, entities=entities)
        )
        await alt_account_handler(self.env.app, event)
        return event


def name_buttons(callbacks: list[str]) -> dict[str, str]:
    buttons = {}
    for data in callbacks:
        _, action, _, *user_id = data.split("_")
        buttons["_".join([action, *user_id])] = data
    return buttons


def shown(event: Any) -> set[str]:
    """点击后提醒上的按钮。"""
    rows = event.edit.await_args.kwargs["buttons"] or []
    return set(name_buttons([b.type.data.decode() for row in rows for b in row]))


def answer(event: Any) -> str:
    event.answer.assert_awaited_once()
    return event.answer.await_args.args[0]


async def rows(model: Any) -> list[Any]:
    async with async_session() as session:
        return list(await session.scalars(select(model)))


@pytest.fixture
def group(live_env: AppEnv, monkeypatch: pytest.MonkeyPatch) -> Group:
    fake = Group()
    for name in ("get_participant", "is_banned", "kick_and_ban_participant"):
        monkeypatch.setattr(live_env.telegram, name, getattr(fake, name), raising=False)
    return fake


@pytest.fixture(params=["emby", "jellyfin"])
async def watch(
    live_env: AppEnv,
    api: httpx2.AsyncClient,
    group: Group,
    request: pytest.FixtureRequest,
) -> Watch:
    watch = Watch(live_env, api, group)
    await live_env.add_user(ADMIN, is_admin=True)
    await watch.setup(request.param)
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_ALT_DETECTION] = "true"
    return watch


@pytest.fixture
async def pair(watch: Watch) -> tuple[str, str]:
    """两名成员，各有一个媒体账号。"""
    return await watch.add_member(OLD), await watch.add_member(NEW)


# ------------------------------------------------------------------ 发现与提醒


async def test_nothing_is_recorded_until_enabled(
    watch: Watch, pair: tuple[str, str], api: httpx2.AsyncClient
):
    url = "/api/settings/system/enable_alt_detection/toggle"
    assert (await api.post(url, headers=login(ADMIN))).json()["new_state"] is False
    await watch.log_in(*pair)
    assert not watch.take() and not await rows(LoginDevice)

    assert (await api.post(url, headers=login(ADMIN))).json()["new_state"] is True
    await watch.log_in(*pair)
    assert len(watch.take()) == 1


def test_detection_is_off_by_default():
    ConfigRepository.cache.pop(ConfigRepository.KEY_ENABLE_ALT_DETECTION, None)
    assert not ConfigRepository.is_on(ConfigRepository.KEY_ENABLE_ALT_DETECTION)


async def test_two_people_on_one_device(watch: Watch, pair: tuple[str, str]):
    await watch.log_in(pair[0])
    assert not watch.take()
    await watch.log_in(pair[1])

    text, buttons = watch.take_one()
    old, new = text.split("2. ")
    assert "疑似大小号" in old and "客厅 &lt;TV&gt; · Infuse" in old
    assert "user11" in old and "影院 / u11" in old and "积分: 1000000" in old
    assert "入群: 2026-05-12" in old and "较晚入群" not in old
    assert "积分: 1000000 · <a href=" in old
    assert "startapp=user_info_11" in old and "startapp=user_info_12" in new
    assert "user12" in new and "入群: 2026-05-13" in new and "【较晚入群】" in new
    assert set(buttons) == {"stop_11", "ban_11", "stop_12", "ban_12", "ok"}

    # 同样的人不重复提醒，无论是再次登录还是换一台设备
    watch.half_a_day_later()
    await watch.log_in(*pair)
    await watch.log_in(*pair, device_id="phone")
    assert not watch.take()


async def test_only_fingerprint_is_stored(watch: Watch, pair: tuple[str, str]):
    await watch.log_in(*pair)
    devices = await rows(LoginDevice)
    assert {device.user_id for device in devices} == {OLD, NEW}
    [stored] = {device.fingerprint for device in devices}
    assert stored == fingerprint("device", TV) and len(stored) == 64
    content = str([vars(row) for row in devices + await rows(AltAlert)])
    assert TV not in content and "客厅" not in content


def test_fingerprint_needs_the_bot_token(monkeypatch: pytest.MonkeyPatch):
    before = fingerprint("device", TV)
    assert before == fingerprint("device", TV) != fingerprint("other", TV)
    monkeypatch.setattr(get_settings(), "telegram_bot_token", "another")
    assert fingerprint("device", TV) != before


async def test_playback_counts_as_use(watch: Watch, pair: tuple[str, str]):
    await watch.play(pair[0])
    await watch.play(pair[1])
    assert len(watch.take()) == 1


async def test_same_person_on_several_servers(watch: Watch, pair: tuple[str, str]):
    await watch.log_in(pair[0])
    other_id, other = await watch.env.add_media_server("emby", name="二号")
    mine, theirs = other.add_user("a"), other.add_user("b")
    await watch.env.add_account(OLD, other_id, mine)
    await watch.env.add_account(THIRD, other_id, theirs)
    watch.kind, token = "emby", "二号-token"

    async def log_in(media_id: str) -> None:
        body = {
            "Title": "t",
            "Date": "2026-12-01T00:00:00Z",
            "Event": "user.authenticated",
            "Severity": "Info",
            "Server": {"Name": "二号", "Id": "s", "Version": "4.9"},
            **watch._fields(media_id, TV),
        }
        response = await watch.api.post(
            "/webhook/emby", params={"token": token}, json=body
        )
        assert response.status_code < 300, response.text
        await watch.env.settle()
        await asyncio.sleep(0.05)

    await log_in(mine)
    assert not watch.take()
    # 不同服务器上的账号同样可以对上
    await log_in(theirs)
    text, _ = watch.take_one()
    assert "影院 / u11、二号 / u11" in text or "二号 / u11、影院 / u11" in text
    assert "user13" in text


async def test_emby_internal_number_is_not_a_device(
    watch: Watch, pair: tuple[str, str]
):
    """Emby 的 DeviceInfo.Id 是服务器内部的编号，ReportedDeviceId 才是设备号。"""
    if watch.kind != "emby":
        pytest.skip("只有 Emby 有两种编号")

    async def log_in(media_id: str, **device: str) -> None:
        user = {"Id": media_id, "Name": "x"}
        fields = {"User": user, "DeviceInfo": {"Id": "12", **device}}
        await watch._post("user.authenticated", fields)

    for media_id in pair:
        await log_in(media_id)
    assert not await rows(LoginDevice)
    for media_id in pair:
        await log_in(media_id, ReportedDeviceId=TV, Name="平板", AppName="Emby")
    text, _ = watch.take_one()
    assert "平板 · Emby" in text


async def test_administrators_are_ignored(watch: Watch, pair: tuple[str, str]):
    watch.env.app.state.admin_ids.add(THIRD)
    helper = await watch.add_member(THIRD)
    owner = await watch.add_member(14, is_admin_bound=True)
    await watch.log_in(pair[0], helper, owner, "unmanaged")
    assert not watch.take()
    assert {device.user_id for device in await rows(LoginDevice)} == {OLD}


async def test_simultaneous_logins_alert_once(watch: Watch, pair: tuple[str, str]):
    await asyncio.gather(*(watch.log_in(media_id) for media_id in pair))
    assert len(watch.take()) == 1

    # 提醒到期后，设备记录可能仍然保留
    async with async_session() as session:
        await session.execute(delete(AltAlert))
        await session.commit()
    watch.half_a_day_later()
    await asyncio.gather(*(watch.log_in(media_id) for media_id in pair))
    assert len(watch.take()) == 1


async def test_repeated_events_are_not_recorded_again(
    watch: Watch, pair: tuple[str, str]
):
    """播放期间的事件很多，同一台设备半天内只写入一次。"""
    await watch.log_in(pair[0])
    async with async_session() as session:
        await session.execute(delete(LoginDevice))
        await session.commit()
    await watch.play(pair[0])
    assert not await rows(LoginDevice)
    await watch.play(pair[0], device_id="phone")
    assert len(await rows(LoginDevice)) == 1, "其他设备照常记录"
    watch.half_a_day_later()
    await watch.play(pair[0])
    assert len(await rows(LoginDevice)) == 2


async def test_people_who_left_are_ignored(watch: Watch, pair: tuple[str, str]):
    """自行退群的人已没有媒体账号，换号回来不算大小号。"""
    await watch.log_in(pair[0])
    async with async_session() as session:
        await UserService(watch.env.app, session).delete_account(OLD, "both")
    del watch.group.joined_at[OLD]
    await watch.log_in(pair[1])
    assert not watch.take()


async def test_banned_person_returns_with_new_account(
    watch: Watch, pair: tuple[str, str]
):
    await watch.log_in(pair[0])
    async with async_session() as session:
        await UserService(watch.env.app, session).kick_and_cleanup_user(
            OLD, client=watch.env.telegram
        )
    watch.env.telegram.calls.clear()

    await watch.log_in(pair[1])

    text, buttons = watch.take_one()
    assert "🚨" in text and "被封的人可能换号回来了" in text
    assert "【已被移出并封禁】" in text.split("2. ")[0]
    assert "较晚入群" not in text, "只有一人在群里，没有可比较的"
    assert "user_info_11" not in text, "数据已删除的人没有用户卡片"
    assert set(buttons) == {"stop_12", "ban_12", "ok"}


async def test_ban_after_alert_is_reported_once(watch: Watch, pair: tuple[str, str]):
    await watch.log_in(*pair)
    watch.take()
    await watch.group.kick_and_ban_participant(OLD)
    for expected in (1, 0):
        watch.half_a_day_later()
        await watch.log_in(pair[1])
        assert len(watch.take()) == expected


async def test_unknown_join_time_is_not_compared(watch: Watch, pair: tuple[str, str]):
    watch.group.muted.add(OLD)
    third = await watch.add_member(THIRD)
    watch.group.unreachable = True
    await watch.log_in(*pair)
    text, _ = watch.take_one()
    assert text.count("入群: 未知") == 2 and "较晚入群" not in text
    watch.group.unreachable = False
    await watch.log_in(third)
    text, _ = watch.take_one()
    assert "【已被禁言】" in text and "user13" in text.split("【较晚入群】")[0]


async def test_group_owner_has_no_join_time(watch: Watch, pair: tuple[str, str]):
    """群主没有入群时间，另外两人谁更晚也不能说明谁是小号。"""
    watch.group.owner = THIRD
    await watch.log_in(*pair)
    watch.take()
    await watch.log_in(await watch.add_member(THIRD))
    text, _ = watch.take_one()
    assert text.count("入群: 未知") == 1 and "较晚入群" not in text


async def test_shared_device_number_is_dropped(watch: Watch):
    """有些播放器给所有人用相同的设备号，不能没完没了地提醒。"""
    for user_id in range(11, 19):
        await watch.log_in(await watch.add_member(user_id))
    alerts = watch.take()
    assert len(alerts) == 5
    assert ["以后不再用它判断" in text for text, _ in alerts] == [False] * 4 + [True]


async def test_points_are_hidden_when_disabled(watch: Watch, pair: tuple[str, str]):
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_POINTS] = "false"
    await watch.log_in(*pair)
    assert "积分" not in watch.take_one()[0]


# ------------------------------------------------------------------ 处理


async def test_stop_suspends_every_account(watch: Watch, pair: tuple[str, str]):
    other_id, other = await watch.env.add_media_server("jellyfin", name="二号")
    second = other.add_user("second")
    await watch.env.add_account(NEW, other_id, second)
    await watch.log_in(*pair)
    _, buttons = watch.take_one()

    denied = await watch.press(buttons["stop_12"], admin_id=NEW)
    denied.edit.assert_not_awaited()
    assert not watch.media.is_disabled(pair[1])

    event = await watch.press(buttons["stop_12"])
    assert "已停用 user12 的 2 个媒体账号" in answer(event)
    assert watch.media.is_disabled(pair[1]) and other.is_disabled(second)
    assert not watch.media.is_disabled(pair[0])
    assert shown(event) == {"stop_11", "ban_11", "ban_12", "ok"}
    edited = event.edit.await_args.args[0]
    assert "<code>&lt;TV&gt;</code>" in edited and "user1: 已停用" in edited
    assert NEW in watch.group.joined_at

    # 另一位管理员再点一次不会出错，账号可以恢复
    assert "没有可以停用" in answer(await watch.press(buttons["stop_12"]))
    async with async_session() as session:
        service = AccountModeration(watch.env.app, session)
        for server_id in (watch.server_id, other_id):
            assert (await service.restore(NEW, server_id, operator_name="x")).success
    assert watch.media.can_login(pair[1]) and other.can_login(second)


async def test_ban_keeps_the_data(watch: Watch, pair: tuple[str, str]):
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_CLEANUP_INACTIVE_USERS] = "true"
    watch.env.scheduler.add_job(print, "date", id="kick_12")
    async with async_session() as session:
        session.add(PendingVerification(id=NEW, scheduler_job_id="kick_12"))
        await session.commit()
    await watch.log_in(*pair)
    _, buttons = watch.take_one()

    event = await watch.press(buttons["ban_12"])

    assert "已移出 user12 并禁止再次加入" in answer(event)
    assert watch.group.banned == {NEW}
    assert watch.media.is_disabled(pair[1]) and not watch.media.is_disabled(pair[0])
    assert shown(event) == {"stop_11", "ban_11", "ok"}
    deleted = [
        a for name, a, _ in watch.env.telegram.calls if name == "delete_messages"
    ]
    assert (get_settings().telegram_chat_id, [NOTICE_ID]) in deleted
    assert not await rows(PendingVerification), "到期的验证会解除封禁"
    assert watch.env.scheduler.get_job("kick_12") is None

    # 夜间清理不会删除，也不会因此再提醒一次
    await cleanup_inactive_users()
    account = await watch.env.get_account(NEW, watch.server_id)
    assert account.is_admin_suspended and watch.media.has_user(pair[1])
    watch.half_a_day_later()
    watch.env.telegram.calls.clear()
    await watch.log_in(pair[0])
    assert not watch.take()

    # 解除封禁并重新入群后，与其他成员一样
    watch.group.banned.clear()
    watch.group.joined_at[NEW] = utc_now()
    await cleanup_inactive_users()
    assert not await rows(GroupBan)
    del watch.group.joined_at[NEW]
    await cleanup_inactive_users()
    assert not watch.media.has_user(pair[1]) and watch.media.has_user(pair[0])


@pytest.mark.parametrize("reason", ["telegram_deleted", "no_accounts"])
async def test_banned_person_is_cleaned_up(
    watch: Watch, pair: tuple[str, str], reason: str
):
    """对方已注销 Telegram，或已没有媒体账号时，数据不必再保留。"""
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_CLEANUP_INACTIVE_USERS] = "true"
    await watch.log_in(*pair)
    await watch.press(watch.take_one()[1]["ban_12"])
    if reason == "telegram_deleted":
        watch.group.joined_at[NEW] = utc_now()
        watch.group.deleted.add(NEW)
    else:
        async with async_session() as session:
            await session.execute(delete(MediaUser).where(MediaUser.id == NEW))
            await session.commit()

    await cleanup_inactive_users()

    assert {user.id for user in await rows(TelegramUser)} == {ADMIN, OLD}


async def test_only_listed_people_can_be_targeted(watch: Watch, pair: tuple[str, str]):
    third = await watch.add_member(THIRD)
    await watch.log_in(*pair)
    _, buttons = watch.take_one()
    for action in ("stop_12", "ban_12"):
        event = await watch.press(buttons[action].replace("_12", "_13"))
        assert event.answer.await_args.kwargs["alert"]
    assert not watch.media.is_disabled(third) and not watch.group.banned


async def test_failed_ban_is_reported(watch: Watch, pair: tuple[str, str]):
    await watch.log_in(*pair)
    _, buttons = watch.take_one()
    watch.group.ban_error = ChatAdminRequiredError(None)
    event = await watch.press(buttons["ban_12"])
    assert "没能移出 user12" in answer(event) and "已停用" in answer(event)
    assert event.answer.await_args.kwargs["alert"]
    assert shown(event) == {"stop_11", "ban_11", "ban_12", "ok"}
    assert not await rows(GroupBan)
    assert not any(row.is_known_banned for row in await rows(AltAlertMember))


async def test_ban_when_media_server_is_offline(watch: Watch, pair: tuple[str, str]):
    await watch.log_in(*pair)
    _, buttons = watch.take_one()
    watch.media.down = True
    event = await watch.press(buttons["ban_12"])
    assert "已移出 user12" in answer(event) and "没能停用" in answer(event)
    assert "stop_12" in shown(event), "账号仍可使用，需要能够重试"
    watch.media.down = False
    event = await watch.press(buttons["stop_12"])
    assert watch.media.is_disabled(pair[1]) and "stop_12" not in shown(event)


async def test_administrator_cannot_be_targeted(watch: Watch, pair: tuple[str, str]):
    await watch.log_in(*pair)
    _, buttons = watch.take_one()
    watch.env.app.state.admin_ids.add(NEW)
    for action in ("stop_12", "ban_12"):
        event = await watch.press(buttons[action])
        assert "Bot 管理员" in answer(event)
    assert not watch.media.is_disabled(pair[1]) and not watch.group.banned


async def test_not_alts_are_never_reported_again(watch: Watch, pair: tuple[str, str]):
    await watch.log_in(*pair)
    _, buttons = watch.take_one()
    event = await watch.press(buttons["ok"])
    assert "不再提醒" in answer(event) and shown(event) == {"undo"}

    # 之后有人被封禁，或来了第三个人，都不再牵连已确认的两人
    await watch.group.kick_and_ban_participant(OLD)
    watch.half_a_day_later()
    await watch.log_in(pair[1], device_id="phone")
    await watch.log_in(pair[1])
    assert not watch.take()
    watch.group.banned.clear()
    watch.group.joined_at[OLD] = utc_now()
    third = await watch.add_member(THIRD)
    await watch.log_in(third)
    text, _ = watch.take_one()
    assert "user11" in text and "user12" in text

    event = await watch.press(buttons["ok"].replace("_ok_", "_undo_"))
    assert shown(event) == {"stop_11", "ban_11", "stop_12", "ban_12", "ok"}


async def test_cleared_person_is_left_out(watch: Watch, pair: tuple[str, str]):
    await watch.log_in(*pair)
    await watch.press(watch.take_one()[1]["ok"])
    third = await watch.add_member(THIRD)
    await watch.log_in(third, device_id="laptop")
    await watch.log_in(pair[0], device_id="laptop")
    text, _ = watch.take_one()
    assert "user13" in text and "user11" in text
    await watch.log_in(pair[1], device_id="laptop")
    text, buttons = watch.take_one()
    assert "user11" not in text and set(buttons) >= {"ban_12", "ban_13"}


async def test_expired_records(watch: Watch, pair: tuple[str, str]):
    third = await watch.add_member(THIRD)
    await watch.log_in(*pair)
    _, cleared = watch.take_one()
    await watch.press(cleared["ok"])
    await watch.log_in(third, pair[0], device_id="laptop")
    _, pending = watch.take_one()
    old = utc_now() - timedelta(days=91)
    async with async_session() as session:
        for alert in await session.scalars(select(AltAlert)):
            alert.created_at = old
        for device in await session.scalars(select(LoginDevice)):
            if device.user_id != THIRD:
                device.last_seen_at = old
        await session.commit()

    await cleanup_login_devices()

    assert {device.user_id for device in await rows(LoginDevice)} == {THIRD}
    event = await watch.press(pending["ban_13"])
    assert "已过期" in answer(event) and not shown(event)
    assert not watch.group.banned
    assert {row.user_id for row in await rows(AltAlertMember)} == {OLD, NEW}
    event = await watch.press(cleared["ok"].replace("_ok_", "_undo_"))
    assert "已撤销" in answer(event)


async def test_recent_records_are_kept(watch: Watch, pair: tuple[str, str]):
    await watch.log_in(*pair)
    await cleanup_login_devices()
    assert len(await rows(LoginDevice)) == 2 and len(await rows(AltAlert)) == 1


# ------------------------------------------------------------------ Telegram 与数据库


def banned(**rights: bool) -> ChannelParticipantBanned:
    return ChannelParticipantBanned(
        PeerUser(NEW), ADMIN, None, ChatBannedRights(None, **rights), left=True
    )


@pytest.mark.parametrize(
    ("member", "expected"),
    [
        (banned(view_messages=True), True),
        (banned(send_messages=True), False),
        (ChannelParticipantLeft(PeerUser(NEW)), False),
        (ChannelParticipant(NEW, None), False),
        (ChannelParticipantAdmin(NEW, ADMIN, None, ChatAdminRights()), False),
    ],
)
async def test_banned_membership(member: Any, expected: bool):
    client = TelethonClientWarper.__new__(TelethonClientWarper)
    client.client = AsyncMock(return_value=SimpleNamespace(participant=member))
    client.chat_id = -100
    client._wait_until_online = AsyncMock()
    assert await client.is_banned(NEW) is expected


def test_upgrade_and_downgrade(deployment: Deployment):
    deployment.alembic("upgrade", "head")
    deployment.query(
        "INSERT INTO alt_alerts (is_cleared, created_at)"
        " VALUES (:no, CURRENT_TIMESTAMP)",
        no=False,
    )
    deployment.query(
        "INSERT INTO alt_alert_members (alert_id, user_id) VALUES (1, 7000000000)"
    )
    deployment.query(
        "INSERT INTO login_devices VALUES ('f', 7000000000, CURRENT_TIMESTAMP)"
    )
    deployment.query("INSERT INTO group_bans VALUES (7000000000, CURRENT_TIMESTAMP)")
    deployment.query(
        "INSERT INTO telegram_users (id, last_checkin) VALUES (5, '2026-01-01 00:00:00')"
    )
    deployment.alembic("downgrade", "c6e9a2b5d8f3")
    deployment.alembic("upgrade", "head")
    for table in ("alt_alerts", "alt_alert_members", "login_devices", "group_bans"):
        assert not deployment.query(f"SELECT * FROM {table}")
    assert len(deployment.query("SELECT id FROM telegram_users")) == 1
