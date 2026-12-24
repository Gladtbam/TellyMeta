"""入群验证与群内禁言。"""

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from telethon import errors
from telethon.tl.types import (
    ChannelParticipant,
    ChannelParticipantBanned,
    ChatBannedRights,
    PeerUser,
)

import main
from bot.games import chest_claim_callback_handler
from bot.system import user_join_handler
from core.database import async_session
from core.telegram_manager import TelethonClientWarper
from repositories.verification_repo import VerificationRepository
from services.captcha import generate_captcha
from services.verification_service import VerificationService, kick_unverified_user
from tests.support import AppEnv, FakeTelegram, login

BOT, ADMIN, MEMBER = 777, 1, 9


class Group(FakeTelegram):
    """记住每个成员禁言状态的群组；与 Telegram 一样，离群不会解除禁言。"""

    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self.muted_by: dict[int, int] = {}
        self.kicked: list[int] = []
        self.kick_error: Exception | None = None
        self.mute_error: Exception | None = None

    async def get_own_id(self) -> int:
        return BOT

    async def get_participant(self, user_id: int) -> Any:
        if user_id not in self.muted_by:
            return SimpleNamespace(participant=ChannelParticipant(user_id, None))
        return SimpleNamespace(
            participant=ChannelParticipantBanned(
                PeerUser(user_id),
                self.muted_by[user_id],
                None,
                ChatBannedRights(None, send_messages=True),
            )
        )

    get_mute_source = TelethonClientWarper.get_mute_source

    async def ban_user(self, user_id: int, _until: Any = None) -> None:
        if self.mute_error:
            raise self.mute_error
        self.muted_by[user_id] = BOT

    async def unban_user(self, user_id: int) -> None:
        self.muted_by.pop(user_id, None)

    async def kick_participant(self, user_id: int) -> None:
        if self.kick_error:
            raise self.kick_error
        self.kicked.append(user_id)
        # Telethon 以“封禁后立即解封”的方式移出成员，会解除全部限制
        self.muted_by.pop(user_id, None)


@pytest.fixture
def group(env: AppEnv) -> Group:
    fake = Group(env.app)
    env.telegram = env.app.state.telethon_client = fake
    main.app.state = env.app.state
    return fake


async def join(env: AppEnv) -> bool:
    """成员加入群组，返回是否收到验证提示。"""
    prompt = AsyncMock(return_value=SimpleNamespace(id=5))
    event = SimpleNamespace(
        users=[SimpleNamespace(id=MEMBER)],
        user_id=MEMBER,
        added_by=None,
        user_joined=True,
        user_added=False,
        user_left=False,
        user_kicked=False,
        chat_id=-1001,
        respond=prompt,
    )
    await user_join_handler(env.app, event)  # type: ignore[arg-type]
    return prompt.await_count > 0


async def leave(env: AppEnv) -> None:
    event = SimpleNamespace(
        users=[SimpleNamespace(id=MEMBER)],
        user_id=MEMBER,
        added_by=None,
        user_joined=False,
        user_added=False,
        user_left=True,
        user_kicked=False,
        chat_id=-1001,
    )
    await user_join_handler(env.app, event)  # type: ignore[arg-type]


async def challenge(env: AppEnv) -> None:
    async with async_session() as session:
        service = VerificationService(env.app, session)
        assert await service.create_get_challenge_details(MEMBER)


async def answer(env: AppEnv, value: str | None = None) -> bool:
    """作答；缺省时填写当前的正确答案。"""
    async with async_session() as session:
        service = VerificationService(env.app, session)
        pending = await service.verification_repo.get(MEMBER)
        assert pending is not None
        value = value or pending.captcha_answer
        assert value is not None
        return (await service.process_verifocation_attempt(MEMBER, value)).success


async def test_new_member_can_talk_after_verification(env: AppEnv, group: Group):
    assert await join(env)
    assert MEMBER in group.muted_by
    await challenge(env)
    assert await answer(env)
    assert MEMBER not in group.muted_by


async def test_member_who_left_during_verification_can_try_again(
    env: AppEnv, group: Group
):
    """验证时的临时禁言不能被当作管理员禁言。"""
    await join(env)
    await leave(env)
    assert await join(env)
    await challenge(env)
    assert await answer(env)
    assert MEMBER not in group.muted_by


@pytest.mark.parametrize("muted_in", ["miniapp", "telegram"])
async def test_rejoining_does_not_lift_admin_mute(
    env: AppEnv, group: Group, api: Any, muted_in: str
):
    await env.add_user(MEMBER)
    if muted_in == "miniapp":
        url = f"/api/miniapp/admin/user/{MEMBER}/ban"
        assert (await api.post(url, headers=login(ADMIN))).status_code == 200
    else:
        group.muted_by[MEMBER] = ADMIN
    await leave(env)
    assert not await join(env)
    assert MEMBER in group.muted_by

    # 管理员在 Telegram 中解除后恢复正常流程
    del group.muted_by[MEMBER]
    await leave(env)
    assert await join(env)
    await challenge(env)
    assert await answer(env)
    assert MEMBER not in group.muted_by


@pytest.mark.parametrize("ending", ["right", "wrong", "timeout"])
async def test_mute_during_verification_is_kept(env: AppEnv, group: Group, ending: str):
    """等待验证期间被管理员禁言的成员，不能靠答错或超时后重新入群解除禁言。"""
    await join(env)
    await challenge(env)
    async with async_session() as session:
        await VerificationService.mute_member(session, group, MEMBER)  # type: ignore[arg-type]
    if ending == "timeout":
        assert await kick_unverified_user(MEMBER)
    else:
        assert not await answer(env, None if ending == "right" else "99999")
    assert MEMBER in group.muted_by
    await leave(env)
    assert not await join(env)


async def test_wrong_answer_removes_member(env: AppEnv, group: Group):
    await join(env)
    await challenge(env)
    assert not await answer(env, "99999")
    assert group.kicked == [MEMBER]


async def test_admin_can_remove_muted_member(env: AppEnv, group: Group):
    await join(env)
    async with async_session() as session:
        await VerificationService.mute_member(session, group, MEMBER)  # type: ignore[arg-type]
        await VerificationService(env.app, session).reject_verification(MEMBER)
    assert group.kicked == [MEMBER]


async def test_opening_the_bot_twice_keeps_the_answer(env: AppEnv, group: Group):
    await join(env)
    await challenge(env)
    async with async_session() as session:
        pending = await VerificationRepository(session).get(MEMBER)
        assert pending is not None
        first = pending.captcha_answer
    await challenge(env)
    assert await answer(env, first)


@pytest.mark.parametrize("expected", [0, 7, 2500])
def test_captcha_for_existing_answer(expected: int):
    assert generate_captcha(expected)[0] == str(expected)


async def test_member_is_told_even_if_mute_fails(env: AppEnv, group: Group):
    group.mute_error = errors.FloodWaitError(None, capture=30)
    assert await join(env)


def test_client_reports_the_real_error():
    """默认只抛出 ValueError，与参数错误无法区分，移出失败的成员便不会重试。"""
    assert TelethonClientWarper(main.app).client._raise_last_call_error


@pytest.mark.parametrize(
    "error",
    [
        errors.FloodWaitError(None, capture=30),
        errors.RpcCallFailError(None),
        errors.TimedOutError(None, "Timeout"),
        ConnectionError(),
    ],
)
async def test_failed_removal_is_retried(env: AppEnv, group: Group, error: Exception):
    await join(env)
    group.kick_error = error
    env.scheduler.jobs.clear()
    assert not await kick_unverified_user(MEMBER)
    assert f"kick_{MEMBER}" in env.scheduler.jobs
    group.kick_error = None
    assert await kick_unverified_user(MEMBER)
    assert group.kicked == [MEMBER]


async def test_outsiders_cannot_claim_chests(
    env: AppEnv, group: Group, monkeypatch: pytest.MonkeyPatch
):
    claim = AsyncMock(return_value=(True, "ok"))
    monkeypatch.setattr("bot.games.GameService.handle_chest_claim", claim)
    event = SimpleNamespace(
        sender_id=MEMBER,
        pattern_match=SimpleNamespace(group=lambda _index: b"1"),
        answer=AsyncMock(),
    )
    await chest_claim_callback_handler(env.app, event)  # type: ignore[arg-type]
    claim.assert_awaited_once()
    monkeypatch.setattr(group, "get_participant", AsyncMock(return_value=None))
    await chest_claim_callback_handler(env.app, event)  # type: ignore[arg-type]
    claim.assert_awaited_once()
