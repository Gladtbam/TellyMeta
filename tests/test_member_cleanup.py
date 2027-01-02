"""清理已退群或已注销的用户：只在确定不在群内时才删除账号。"""

from types import SimpleNamespace
from typing import Any

import pytest
from telethon.errors import (
    ChatAdminRequiredError,
    FloodWaitError,
    InputUserDeactivatedError,
    UserIdInvalidError,
)
from telethon.tl.types import (
    ChannelParticipant,
    ChannelParticipantBanned,
    ChatBannedRights,
    PeerUser,
    User,
)

from core.database import async_session
from core.telegram_manager import MemberList, TelethonClientWarper
from jobs.account_patrol import cleanup_inactive_users
from models.orm import TelegramUser
from repositories.config_repo import ConfigRepository
from services.notification_renderer import NotificationRenderer
from tests.support import AppEnv, FakeMediaServer

ADMIN, MEMBER, TARGET, OTHER = 1, 2, 3, 4


class Group:
    """主群：可以分别设置按 ID 查询与读取成员列表的结果。"""

    def __init__(self) -> None:
        self.members = {ADMIN: False, MEMBER: False}
        self.errors: dict[int, Exception] = {}  # 按 ID 查询这些人时出错
        self.list_error: Exception | None = None
        self.hidden = 0  # Telegram 没有返回的成员数
        self.list_reads = 0

    async def get_participant(self, user_id: int) -> Any:
        if error := self.errors.get(user_id):
            raise error
        if user_id not in self.members:
            return None
        user = User(user_id, deleted=self.members[user_id])
        return SimpleNamespace(
            participant=ChannelParticipant(user_id, None), users=[user]
        )

    async def get_all_members(self) -> MemberList:
        self.list_reads += 1
        if self.list_error:
            raise self.list_error
        return MemberList(dict(self.members), len(self.members) + self.hidden)


@pytest.fixture
def group(env: AppEnv, monkeypatch: pytest.MonkeyPatch) -> Group:
    fake = Group()
    for name in ("get_participant", "get_all_members"):
        monkeypatch.setattr(env.telegram, name, getattr(fake, name), raising=False)
    return fake


@pytest.fixture
async def media(env: AppEnv, group: Group) -> FakeMediaServer:
    """普通成员与待核实的用户各有一个媒体账号，并已开启自动清理。"""
    async with async_session() as session:
        await ConfigRepository(session).set_switch(
            ConfigRepository.KEY_ENABLE_CLEANUP_INACTIVE_USERS, True
        )
    await env.add_user(ADMIN, is_admin=True)
    server_id, server = await env.add_media_server("emby")
    for user_id in (MEMBER, TARGET):
        media_id = server.add_user(f"u{user_id}")
        await env.add_account(user_id, server_id, media_id)
    return server


def unknown_to_bot() -> ValueError:
    return ValueError("Could not find the input entity for PeerUser")


async def remaining(media: FakeMediaServer) -> tuple[set[int], set[str]]:
    """仍保留数据的用户，以及媒体服务器上的账号。"""
    async with async_session() as session:
        users = [u for u in (MEMBER, TARGET) if await session.get(TelegramUser, u)]
    return set(users), {user["Name"] for user in media.users.values()}


KEPT = ({MEMBER, TARGET}, {"u2", "u3"})
CLEANED = ({MEMBER}, {"u2"})


def take_notice(env: AppEnv) -> str:
    """取出唯一的一条通知；没有通知时返回空字符串。"""
    assert len(env.notifications) <= 1
    texts = [
        NotificationRenderer.render(item.payload).telegram_html
        for item in env.notifications
    ]
    env.notifications.clear()
    return "".join(texts)


async def test_member_who_left_is_cleaned(
    env: AppEnv, group: Group, media: FakeMediaServer
):
    await cleanup_inactive_users()
    assert await remaining(media) == CLEANED
    assert "user3（3）：已退群" in take_notice(env)
    assert group.list_reads == 0, "能按 ID 查到时不需要读取整个成员列表"


@pytest.mark.parametrize("listed", [True, False])
async def test_deleted_account_is_cleaned(
    env: AppEnv, group: Group, media: FakeMediaServer, listed: bool
):
    """注销后可能仍显示在成员列表中，也可能直接查询失败。"""
    if listed:
        group.members[TARGET] = True
    else:
        group.errors[TARGET] = InputUserDeactivatedError(None)
    await cleanup_inactive_users()
    assert await remaining(media) == CLEANED
    assert "Telegram 账号已注销" in take_notice(env)


@pytest.mark.parametrize("error", [unknown_to_bot(), UserIdInvalidError(None)])
@pytest.mark.parametrize(
    ("state", "reason"),
    [(None, "已退群"), (True, "Telegram 账号已注销"), (False, None)],
)
async def test_unknown_user_is_looked_up_in_member_list(
    env: AppEnv,
    group: Group,
    media: FakeMediaServer,
    error: Exception,
    state: bool | None,
    reason: str | None,
):
    group.errors[TARGET] = error
    if state is not None:
        group.members[TARGET] = state
    await cleanup_inactive_users()
    assert await remaining(media) == (CLEANED if reason else KEPT)
    notice = take_notice(env)
    assert (reason in notice) if reason else not notice
    assert "无法核实" not in notice


@pytest.mark.parametrize(
    ("list_error", "hidden", "note"),
    [
        (None, 1, "群成员列表不完整，只取到 2/3 人"),
        (ChatAdminRequiredError(None), 0, "读取群成员列表失败"),
        (TimeoutError(), 0, "读取群成员列表失败"),
    ],
)
async def test_unverifiable_user_is_kept_and_reported_once(
    env: AppEnv,
    group: Group,
    media: FakeMediaServer,
    list_error: Exception | None,
    hidden: int,
    note: str,
):
    group.errors[TARGET] = unknown_to_bot()
    group.list_error, group.hidden = list_error, hidden
    await cleanup_inactive_users()
    assert await remaining(media) == KEPT
    notice = take_notice(env)
    assert note in notice
    assert "• 3" in notice

    await cleanup_inactive_users()
    assert not take_notice(env), "同一个人不应每晚重复提示"

    # 只提示新出现的人
    await env.add_user(OTHER)
    group.errors[OTHER] = unknown_to_bot()
    await cleanup_inactive_users()
    notice = take_notice(env)
    assert "• 4" in notice
    assert "• 3" not in notice
    assert "无法核实: <code>2（其中 1 人以前提示过）</code>" in notice

    # 能核实之后再次查不到，属于新的情况
    del group.errors[TARGET], group.errors[OTHER]
    group.members |= {TARGET: False, OTHER: False}
    await cleanup_inactive_users()
    assert not take_notice(env)
    group.errors[TARGET] = unknown_to_bot()
    del group.members[TARGET]
    group.hidden = 1
    await cleanup_inactive_users()
    assert "• 3" in take_notice(env)


async def test_incomplete_list_can_still_confirm_presence(
    env: AppEnv, group: Group, media: FakeMediaServer
):
    group.errors[TARGET] = unknown_to_bot()
    group.members[TARGET] = False
    group.hidden = 1
    await cleanup_inactive_users()
    assert await remaining(media) == KEPT
    assert not take_notice(env)


async def test_failed_cleanup_is_retried_and_reported(
    env: AppEnv, group: Group, media: FakeMediaServer
):
    media.down = True
    await cleanup_inactive_users()
    assert await remaining(media) == KEPT
    notice = take_notice(env)
    assert "清理失败，下次重试" in notice
    assert "user3（3）" in notice

    media.down = False
    await cleanup_inactive_users()
    assert await remaining(media) == CLEANED
    assert "已退群" in take_notice(env)


async def test_admin_is_never_cleaned(
    env: AppEnv, group: Group, media: FakeMediaServer
):
    group.members = {MEMBER: False, TARGET: False}
    await cleanup_inactive_users()
    async with async_session() as session:
        assert await session.get(TelegramUser, ADMIN)
    assert not take_notice(env)


async def test_rate_limit_stops_the_run(
    env: AppEnv, group: Group, media: FakeMediaServer
):
    """被 Telegram 限流时不能当作查不到，也不再继续发请求。"""
    group.errors[MEMBER] = FloodWaitError(None, capture=600)
    await cleanup_inactive_users()
    assert await remaining(media) == KEPT
    assert group.list_reads == 0
    assert not take_notice(env)


async def test_switched_off(env: AppEnv, group: Group, media: FakeMediaServer):
    async with async_session() as session:
        await ConfigRepository(session).set_switch(
            ConfigRepository.KEY_ENABLE_CLEANUP_INACTIVE_USERS, False
        )
    await cleanup_inactive_users()
    assert await remaining(media) == KEPT
    assert not take_notice(env)


@pytest.mark.parametrize(
    ("count", "is_complete"), [(3, True), (2, True), (4, False), (None, False)]
)
async def test_reading_member_list(
    monkeypatch: pytest.MonkeyPatch, count: int | None, is_complete: bool
):
    """总数以群资料为准：列表附带的数量在成员过多时可能同样不完整。"""

    def member(user_id: int, participant: Any, *, deleted: bool = False) -> User:
        user = User(user_id, deleted=deleted)
        vars(user)["participant"] = participant  # Telethon 在查询成员时附加
        return user

    def banned(user_id: int, *, left: bool) -> ChannelParticipantBanned:
        rights = ChatBannedRights(None, send_messages=True)
        return ChannelParticipantBanned(PeerUser(user_id), 1, None, rights, left=left)

    members = [
        member(1, ChannelParticipant(1, None)),
        member(2, ChannelParticipant(2, None), deleted=True),
        member(3, banned(3, left=False)),
        member(4, banned(4, left=True)),
    ]

    class Client:
        async def iter_participants(self, _chat_id: int, **_: object):
            for item in members:
                yield item

        async def __call__(self, _request: object) -> Any:
            chat = SimpleNamespace(participants_count=count)
            return SimpleNamespace(full_chat=chat)

    async def online() -> None: ...

    client = TelethonClientWarper.__new__(TelethonClientWarper)
    client.client = Client()  # type: ignore[assignment]
    client.chat_id = -1001  # type: ignore[assignment]
    monkeypatch.setattr(client, "_wait_until_online", online)
    result = await client.get_all_members()
    assert result.deleted_by_id == {1: False, 2: True, 3: False}
    assert result.is_complete is is_complete
