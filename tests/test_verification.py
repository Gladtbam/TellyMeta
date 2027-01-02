"""入群验证与群内禁言。"""

from datetime import datetime, timedelta
from random import Random
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from telethon import errors, events
from telethon.tl.types import (
    ChannelParticipant,
    ChannelParticipantBanned,
    ChatBannedRights,
    MessageEmpty,
    PeerUser,
    UpdateNewChannelMessage,
    Updates,
)

import main
from bot.admin import ban_handler, kick_handler
from bot.games import chest_claim_callback_handler
from bot.membership import user_join_handler
from bot.system import start_handler, verify_handler
from core.database import async_session
from core.telegram_manager import TelethonClientWarper
from core.time_utils import utc_now
from repositories.config_repo import ConfigRepository
from repositories.verification_repo import VerificationRepository
from services import verification_service
from services.captcha import draw_captcha
from services.verification_service import (
    VerificationService,
    kick_unverified_user,
    recover_verifications,
    remove_welcome_message,
)
from tests.support import AppEnv, FakeTelegram, login

BOT, ADMIN, MEMBER = 777, 1, 9
GROUP = -1001


class Group(FakeTelegram):
    """记住每个成员禁言状态的群组；与 Telegram 一样，离群不会解除禁言。"""

    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self.muted_by: dict[int, int] = {}
        self.muted_until: dict[int, datetime | None] = {}
        self.kicked: list[int] = []
        self.kick_error: Exception | None = None
        self.mute_error: Exception | None = None
        self.edit_error: Exception | None = None
        self.delete_error: Exception | None = None
        # 各聊天中现存的消息：{聊天: {消息 ID: 内容}}
        self.chats: dict[int, dict[int, str]] = {GROUP: {}, MEMBER: {}}
        self.last_id = 100
        self.sent_to_group = 0

    def post(self, chat_id: int, text: str) -> SimpleNamespace:
        self.last_id += 1
        self.chats[chat_id][self.last_id] = text
        return SimpleNamespace(id=self.last_id, chat_id=chat_id)

    def left_in(self, chat_id: int) -> list[str]:
        """返回聊天中剩余消息的首行。"""
        return [text.strip().split("\n")[0] for text in self.chats[chat_id].values()]

    async def send_message(self, chat_id: int, message: str, **_: Any) -> Any:
        self.sent_to_group += chat_id == GROUP
        return self.post(chat_id, message)

    async def edit_message(
        self, chat_id: int, message_id: int, text: str, *, clear_buttons: bool
    ) -> None:
        if self.edit_error:
            raise self.edit_error
        assert clear_buttons
        assert message_id in self.chats[chat_id]
        self.chats[chat_id][message_id] = text

    async def delete_messages(self, chat_id: int, message_ids: list[int]) -> None:
        if self.delete_error:
            raise self.delete_error
        for message_id in message_ids:
            self.chats[chat_id].pop(message_id, None)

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
                ChatBannedRights(self.muted_until.get(user_id), send_messages=True),
            )
        )

    get_mute_source = TelethonClientWarper.get_mute_source

    async def ban_user(self, user_id: int, until: datetime | None = None) -> None:
        if self.mute_error:
            raise self.mute_error
        self.muted_by[user_id] = BOT
        self.muted_until[user_id] = until

    async def unban_user(self, user_id: int) -> None:
        self.muted_by.pop(user_id, None)

    async def kick_participant(self, user_id: int) -> int:
        if self.kick_error:
            raise self.kick_error
        self.kicked.append(user_id)
        # Telethon 以“封禁后立即解封”的方式移出成员，会解除全部限制
        self.muted_by.pop(user_id, None)
        return self.post(GROUP, "Bot 移出了成员").id

    async def kick_and_ban_participant(self, user_id: int) -> int | None:
        return await self.kick_participant(user_id)


@pytest.fixture
def group(env: AppEnv) -> Group:
    fake = Group(env.app)
    env.telegram = env.app.state.telethon_client = fake
    main.app.state = env.app.state
    return fake


def membership(env: AppEnv, notice: str, **changes: bool) -> Any:
    """构造成员变动事件；Telegram 会同时在群内显示一条提示。"""
    group: Any = env.telegram
    flags = ("user_joined", "user_added", "user_left", "user_kicked")
    return SimpleNamespace(
        users=[SimpleNamespace(id=MEMBER)],
        user_id=MEMBER,
        added_by=None,
        chat_id=GROUP,
        action_message=group.post(GROUP, notice),
        **{flag: changes.get(flag, False) for flag in flags},
    )


async def join(env: AppEnv) -> bool:
    """成员加入群组，返回是否收到验证提示。"""
    group: Any = env.telegram
    before = group.sent_to_group
    event = membership(env, "成员加入了群组", user_joined=True)
    await user_join_handler(env.app, event)
    return group.sent_to_group > before


async def leave(env: AppEnv) -> None:
    event = membership(env, "成员离开了群组", user_left=True)
    await user_join_handler(env.app, event)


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


@pytest.mark.parametrize("answer", [0, 7, 2500])
def test_answers_from_older_versions_can_still_be_drawn(answer: int):
    assert draw_captcha(answer, Random(1)).getvalue().startswith(b"\x89PNG")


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


async def open_bot(env: AppEnv) -> None:
    """成员在私聊中点击开始。"""
    group: Any = env.telegram

    async def respond(text: str, **_: Any) -> SimpleNamespace:
        return group.post(MEMBER, text)

    event = SimpleNamespace(sender_id=MEMBER, is_private=True, respond=respond)
    await start_handler(env.app, event)  # type: ignore[arg-type]


async def click(
    env: AppEnv, value: str | None = None, message_id: int = 0
) -> str | None:
    """成员点选验证码答案，缺省时点选正确答案；返回弹窗的内容。"""
    group: Any = env.telegram
    async with async_session() as session:
        pending = await VerificationRepository(session).get(MEMBER)
    if pending is not None:
        value = value or pending.captcha_answer

    event = SimpleNamespace(
        sender_id=MEMBER,
        message_id=message_id or max(group.chats[MEMBER]),
        pattern_match=SimpleNamespace(group=lambda _index: str(value).encode()),
        answer=AsyncMock(),
    )
    await verify_handler(env.app, event)  # type: ignore[arg-type]
    [popup] = event.answer.await_args_list
    return popup.args[0]


async def press(env: AppEnv, handler: Any, prompt_id: int) -> str:
    """管理员点击验证提示上的按钮，返回弹出的结果。"""
    event = MagicMock(spec=events.CallbackQuery.Event)
    event.sender_id = ADMIN
    event.message_id = prompt_id
    event.pattern_match = SimpleNamespace(group=lambda _index: str(MEMBER).encode())
    event.answer = AsyncMock()
    await handler(env.app, event)
    return event.answer.await_args.args[0]


async def test_passing_leaves_only_a_temporary_welcome(env: AppEnv, group: Group):
    await join(env)
    prompt_id = max(group.chats[GROUP])
    await open_bot(env)
    await click(env)
    assert group.left_in(GROUP) == [
        "成员加入了群组",
        f"🎉 欢迎新成员 [user9](tg://user?id={MEMBER}) 加入本群！",
    ]
    assert group.left_in(MEMBER) == ["验证成功！您现在可以在群组中发言了。"]

    due = env.scheduler.jobs[f"welcome_{prompt_id}"] - utc_now()
    assert timedelta(minutes=4) < due <= timedelta(minutes=5)
    await remove_welcome_message(prompt_id)
    assert group.left_in(GROUP) == ["成员加入了群组"]


async def test_welcome_can_be_kept(env: AppEnv, group: Group):
    async with async_session() as session:
        await ConfigRepository(session).set_settings(
            "policy:welcome_message_keep_minutes", "0"
        )
    await join(env)
    await open_bot(env)
    await click(env)
    assert len(group.left_in(GROUP)) == 2
    assert not [job for job in env.scheduler.jobs if job.startswith("welcome_")]


async def test_prompt_is_removed_if_it_cannot_become_a_welcome(
    env: AppEnv, group: Group
):
    """编辑失败时，提示上仍带有踢出和封禁按钮。"""
    await join(env)
    prompt_id = max(group.chats[GROUP])
    await open_bot(env)
    group.edit_error = errors.FloodWaitError(None, capture=30)
    await click(env)
    assert env.scheduler.jobs[f"welcome_{prompt_id}"] <= utc_now()


@pytest.mark.parametrize("ending", ["wrong", "timeout", "left", "kick", "ban"])
async def test_failing_leaves_nothing_in_the_group(
    env: AppEnv, group: Group, ending: str
):
    await join(env)
    prompt_id = max(group.chats[GROUP])
    await open_bot(env)
    explanation = []
    if ending == "wrong":
        await click(env, "99999")
        explanation = ["答案错误。请重新加入群组后再试，还有 2 次机会。"]
    elif ending == "timeout":
        assert await kick_unverified_user(MEMBER)
        explanation = [
            "您未在时限内完成验证，已被移出群组。请重新加入群组后再试，还有 2 次机会。"
        ]
    elif ending == "left":
        await leave(env)
    else:
        handler = kick_handler if ending == "kick" else ban_handler
        assert "已将 user9 移出群组" in await press(env, handler, prompt_id)
    assert group.left_in(GROUP) == []
    assert group.left_in(MEMBER) == explanation


async def test_member_who_never_opened_the_bot_gets_no_message(
    env: AppEnv, group: Group
):
    await join(env)
    assert await kick_unverified_user(MEMBER)
    assert group.left_in(MEMBER) == []


async def test_opening_the_bot_twice_shows_one_captcha(env: AppEnv, group: Group):
    await join(env)
    await open_bot(env)
    await open_bot(env)
    assert group.left_in(MEMBER) == [
        "欢迎！请在入群后 **5 分钟内**算出图中算式的结果，选择正确答案："
    ]


async def test_rejoining_removes_the_previous_prompt(env: AppEnv, group: Group):
    """未收到离群事件时，上一次的提示不能留在群里。"""
    await join(env)
    await open_bot(env)
    await join(env)
    prompts = [text for text in group.left_in(GROUP) if text.startswith("欢迎新成员")]
    assert len(prompts) == 1
    assert group.left_in(MEMBER) == []


async def test_messages_sent_after_verification_ended_are_removed(
    env: AppEnv, group: Group
):
    """提示或验证码发送期间，成员可能已经离群或超时。"""
    await join(env)
    await leave(env)
    prompt, captcha = group.post(GROUP, "迟到的提示"), group.post(MEMBER, "验证码")
    async with async_session() as session:
        service = VerificationService(env.app, session)
        await service.remember_prompt(MEMBER, prompt.id)
        await service.remember_captcha(MEMBER, captcha.id)
    assert group.left_in(GROUP) == []
    assert group.left_in(MEMBER) == []


async def test_buttons_of_finished_verifications_remove_themselves(
    env: AppEnv, group: Group
):
    prompt, captcha = group.post(GROUP, "旧提示"), group.post(MEMBER, "旧验证码")
    assert "验证已结束" in await press(env, kick_handler, prompt.id)
    await click(env, "1", captcha.id)
    assert group.left_in(GROUP) == []
    assert group.left_in(MEMBER) == [
        "未找到您的验证记录，可能已过期。请重新加入群组以获取新的验证机会。"
    ]
    assert group.kicked == []


async def test_muted_member_stays_without_prompts(env: AppEnv, group: Group):
    await join(env)
    await open_bot(env)
    group.muted_by[MEMBER] = ADMIN
    assert await kick_unverified_user(MEMBER)
    assert group.left_in(GROUP) == ["成员加入了群组"]
    assert group.left_in(MEMBER) == []


async def test_messages_are_removed_after_a_retried_removal(env: AppEnv, group: Group):
    """移出失败时成员仍在群内，管理员还需要提示上的按钮。"""
    await join(env)
    await open_bot(env)
    group.kick_error = ConnectionError()
    assert not await kick_unverified_user(MEMBER)
    assert len(group.left_in(GROUP)) == 2
    group.kick_error = None
    assert await kick_unverified_user(MEMBER)
    assert group.left_in(GROUP) == []
    assert "验证码" not in "".join(group.left_in(MEMBER))


async def test_failed_unmute_keeps_the_captcha_for_another_try(
    env: AppEnv, group: Group, monkeypatch: pytest.MonkeyPatch
):
    await join(env)
    await open_bot(env)
    captcha_id = max(group.chats[MEMBER])
    with monkeypatch.context() as broken:
        broken.setattr(group, "unban_user", AsyncMock(side_effect=ConnectionError()))
        await click(env)
    assert captcha_id in group.chats[MEMBER]
    await click(env, message_id=captcha_id)
    assert captcha_id not in group.chats[MEMBER]
    assert MEMBER not in group.muted_by
    assert group.left_in(GROUP)[1].startswith("🎉")


async def test_missing_permission_to_delete_does_not_stop_removal(
    env: AppEnv, group: Group
):
    await join(env)
    await open_bot(env)
    group.delete_error = errors.MessageDeleteForbiddenError(None)
    assert await kick_unverified_user(MEMBER)
    assert group.kicked == [MEMBER]
    await remove_welcome_message(1)
    assert "welcome_1" not in env.scheduler.jobs


async def test_welcome_removal_waits_for_telegram(env: AppEnv, group: Group):
    group.delete_error = ConnectionError()
    await remove_welcome_message(1)
    assert env.scheduler.jobs["welcome_1"] > utc_now()


async def test_shared_join_notice_is_kept(env: AppEnv, group: Group):
    """一次邀请多人时只有一条提示，不能因其中一人未通过验证而删除。"""
    event = membership(env, "成员邀请了 2 人", user_added=True)
    event.users = [SimpleNamespace(id=MEMBER), SimpleNamespace(id=MEMBER + 1)]
    await user_join_handler(env.app, event)
    assert await kick_unverified_user(MEMBER)
    assert "成员邀请了 2 人" in group.left_in(GROUP)


@pytest.mark.parametrize("telegram_fails", [False, True])
async def test_admin_kick_ends_the_verification(
    env: AppEnv, group: Group, api: Any, telegram_fails: bool
):
    """否则超时后的移出会解除管理员的封禁。"""
    await env.add_user(MEMBER)
    await join(env)
    group.kick_error = ConnectionError() if telegram_fails else None
    url = f"/api/miniapp/admin/user/{MEMBER}/kick"
    response = await api.post(url, headers=login(ADMIN))
    assert response.status_code == 200
    assert response.json()["success"] != telegram_fails, response.text
    async with async_session() as session:
        pending = await VerificationRepository(session).get(MEMBER)
    # 未能移出时保留验证，由超时任务继续处理
    assert (pending is not None) == telegram_fails
    assert (f"kick_{MEMBER}" in env.scheduler.jobs) == telegram_fails


async def test_client_returns_the_removal_notice(monkeypatch: pytest.MonkeyPatch):
    """Bot 自己移出成员时不会收到事件，只能从响应中得知群内提示的 ID。"""
    wrapper = TelethonClientWarper(main.app)
    monkeypatch.setattr(wrapper, "_wait_until_online", AsyncMock())
    client = AsyncMock(
        return_value=Updates(
            [UpdateNewChannelMessage(MessageEmpty(77, None), 1, 1)], [], [], None, 0
        )
    )
    client.kick_participant.return_value = SimpleNamespace(id=78)
    monkeypatch.setattr(wrapper, "client", client)
    assert await wrapper.kick_and_ban_participant(MEMBER) == 77
    assert await wrapper.kick_participant(MEMBER) == 78
    client.kick_participant.return_value = None
    client.return_value = None
    assert await wrapper.kick_participant(MEMBER) is None
    assert await wrapper.kick_and_ban_participant(MEMBER) is None


async def read_options() -> list[str]:
    async with async_session() as session:
        pending = await VerificationRepository(session).get(MEMBER)
        assert pending is not None
        app: Any = main.app
        options, _ = await VerificationService(app, session).issue_captcha(pending)
        assert pending.captcha_answer in options
        return options


async def test_reopening_never_reveals_the_answer(
    env: AppEnv, group: Group, monkeypatch: pytest.MonkeyPatch
):
    """选项每次重新随机的话，不看图片，取几次的交集就能得出答案。"""
    for value in (0, 1, 7, 2500):
        await join(env)
        async with async_session() as session:
            repo = VerificationRepository(session)
            assert await repo.set_answer(MEMBER, str(value)) == str(value)
            # 同时打开两次时，后生成的答案不能覆盖已经显示的
            assert await repo.set_answer(MEMBER, "99") == str(value)
        first = await read_options()
        assert len(set(first)) == 9
        assert all(int(option) >= 0 for option in first), "按钮不支持负数"
        for _ in range(5):
            assert await read_options() == first
        # 代码是公开的，换一个 Bot Token 就应得到不同的选项
        with monkeypatch.context() as patch:
            patch.setattr(verification_service.settings, "telegram_bot_token", "x")
            assert await read_options() != first


@pytest.mark.parametrize(
    "error", [ConnectionError("offline"), errors.FloodWaitError(None, capture=9)]
)
async def test_unknown_name_does_not_skip_verification(
    env: AppEnv, group: Group, monkeypatch: pytest.MonkeyPatch, error: Exception
):
    with monkeypatch.context() as patch:
        patch.setattr(group, "get_user_name", AsyncMock(side_effect=error))
        assert await join(env)
        assert MEMBER in group.muted_by
        env.scheduler.jobs.clear()
        group.kick_error = error
        assert not await kick_unverified_user(MEMBER)
    # 任务执行后就不在了，失败时必须重新登记，否则成员会一直被禁言
    assert f"kick_{MEMBER}" in env.scheduler.jobs
    group.kick_error = None
    assert await kick_unverified_user(MEMBER)
    assert group.kicked == [MEMBER]


async def test_missing_permission_is_reported_and_account_kept(
    env: AppEnv, group: Group
):
    server_id, media = await env.add_media_server("emby")
    media_id = media.add_user("u9")
    await env.add_account(MEMBER, server_id, media_id)
    group.kick_error = errors.ChatAdminRequiredError(None)
    await join(env)
    prompt_id = max(group.chats[GROUP])
    reply = await press(env, kick_handler, prompt_id)
    assert reply == "无法移出 user9：Bot 没有「封禁用户」权限。稍后会自动重试。"
    assert prompt_id in group.chats[GROUP], "成员仍在群内，提示不能删除"
    assert media.has_user(media_id)
    assert not env.notifications, "不能通知管理员已经移出"
    assert f"kick_{MEMBER}" in env.scheduler.jobs

    group.kick_error = None
    assert await kick_unverified_user(MEMBER)
    assert not media.has_user(media_id)
    assert prompt_id not in group.chats[GROUP]


async def test_member_who_already_left_is_cleaned_up(env: AppEnv, group: Group):
    await join(env)
    group.kick_error = errors.UserNotParticipantError(None)
    env.scheduler.jobs.clear()
    assert await kick_unverified_user(MEMBER)
    assert f"kick_{MEMBER}" not in env.scheduler.jobs


async def test_lost_timeout_is_restored_on_startup(env: AppEnv, group: Group):
    await join(env)
    kept = env.scheduler.jobs[f"kick_{MEMBER}"]
    app: Any = env.app
    await recover_verifications(app)
    assert env.scheduler.jobs[f"kick_{MEMBER}"] == kept, "已有的任务不重新计时"
    env.scheduler.jobs.clear()
    await recover_verifications(app)
    assert env.scheduler.jobs[f"kick_{MEMBER}"] > utc_now()


async def test_unverified_members_cannot_use_the_group_services(
    env: AppEnv, group: Group, api: Any
):
    """尚未通过入群验证的人不能注册账号，否则可以反复占用限量名额。"""
    server_id, media = await env.add_media_server(
        "emby", registration_mode="count", registration_count_limit=1
    )
    await env.add_user(MEMBER)
    await join(env)
    url = f"/api/miniapp/signup/{server_id}"
    refused = await api.post(url, json={"media_name": "nine"}, headers=login(MEMBER))
    assert (refused.status_code, refused.json()["message"]) == (403, "请先完成入群验证")
    assert not media.writes

    await challenge(env)
    assert await answer(env)
    done = await api.post(url, json={"media_name": "nine"}, headers=login(MEMBER))
    assert done.json()["success"], done.text


async def test_muted_members_cannot_play_but_keep_their_services(
    env: AppEnv, group: Group, api: Any, monkeypatch: pytest.MonkeyPatch
):
    claim = AsyncMock(return_value=(True, "抢到了"))
    monkeypatch.setattr("bot.games.GameService.handle_chest_claim", claim)
    group.muted_by[MEMBER] = ADMIN
    event = SimpleNamespace(
        sender_id=MEMBER,
        pattern_match=SimpleNamespace(group=lambda _index: b"1"),
        answer=AsyncMock(),
    )
    await chest_claim_callback_handler(env.app, event)  # type: ignore[arg-type]
    claim.assert_not_awaited()
    assert "禁言" in event.answer.await_args.args[0]
    submitted = await api.post(
        "/api/miniapp/games/sudoku/1/submit",
        json={"grid": "1" * 81},
        headers=login(MEMBER),
    )
    assert submitted.status_code == 403
    assert "禁言" in submitted.json()["message"]

    preferences = "/api/miniapp/notifications/preferences"
    assert (await api.get(preferences, headers=login(MEMBER))).status_code == 200
