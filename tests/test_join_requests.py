"""入群申请先验证后批准、多次失败自动封禁，以及成员变动事件去重。"""

import asyncio
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from telethon import errors
from telethon.events import ChatAction
from telethon.tl import types as t
from telethon.tl.functions.messages import HideChatJoinRequestRequest

import main
from bot import membership
from core.database import async_session
from core.telegram_manager import TelethonClientWarper
from core.telegram_message import TelegramMessage
from core.time_utils import utc_now
from models.orm import VerificationFailure
from repositories.config_repo import ConfigRepository
from repositories.verification_repo import VerificationRepository
from services import verification_audit, verification_service
from services.notification_renderer import (
    NotificationRenderer,
    VerificationRejectAuditPayload,
    VerificationRejectSummaryPayload,
)
from services.notification_service import NotificationService
from services.verification_audit import get_rejection_digest
from services.verification_service import VerificationService, kick_unverified_user
from tests.support import AppEnv
from tests.test_verification import (
    ADMIN,
    BOT,
    GROUP,
    MEMBER,
    Group,
    answer,
    click,
    leave,
    open_bot,
)
from tests.test_verification import membership as change

PEER = t.PeerChat(-GROUP)


class GatedGroup(Group):
    """需要审批才能加入的群组。"""

    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self.chats = defaultdict(dict, self.chats)
        self.requests: set[int] = set()
        self.inside: set[int] = set()
        self.banned: set[int] = set()
        self.request_error: Exception | None = None
        self.ban_error: Exception | None = None

    async def get_chat_title(self) -> str:
        return "影音**群"

    async def answer_join_request(
        self, user_id: int, *, approved: bool, query_id: int | None = None
    ) -> bool:
        if self.request_error:
            raise self.request_error
        if user_id not in self.requests:
            return False
        self.requests.discard(user_id)
        if approved:
            self.inside.add(user_id)
        return True

    async def get_participant(self, user_id: int) -> Any:
        if user_id not in self.inside:
            return None
        return await super().get_participant(user_id)

    async def kick_and_ban_participant(self, user_id: int) -> int | None:
        if self.ban_error:
            raise self.ban_error
        is_member = user_id in self.inside
        self.inside.discard(user_id)
        self.banned.add(user_id)
        return self.post(GROUP, "Bot 移出了成员").id if is_member else None


@pytest.fixture
def group(env: AppEnv, monkeypatch: pytest.MonkeyPatch) -> GatedGroup:
    fake = GatedGroup(env.app)
    env.telegram = env.app.state.telethon_client = fake
    main.app.state = env.app.state
    monkeypatch.setattr(membership, "_NOTICE_WAIT_SECONDS", 0.05)
    return fake


async def apply(env: AppEnv, user_id: int = MEMBER, peer: Any = PEER) -> None:
    """用户点击「申请加入」。"""
    group: Any = env.telegram
    group.requests.add(user_id)
    invite = t.ChatInvitePublicJoinRequests()
    update = t.UpdateBotChatInviteRequester(peer, utc_now(), user_id, "", invite, 1)
    await membership.join_request_handler(env.app, update)


async def fire(env: AppEnv, update: Any) -> int:
    """派发一个真实的成员变动更新，返回群内新增的验证提示数量。"""
    group: Any = env.telegram
    before = group.sent_to_group
    # 与 Telethon 一样，同一个更新会交给每个匹配的处理器
    event: Any = ChatAction.build(update)
    if event is not None:
        event.original_update = update
        event._entities = {}
        await membership.user_join_handler(env.app, event)
    if isinstance(update, t.UpdateChannelParticipant):
        await membership.member_update_handler(env.app, update)
    return group.sent_to_group - before


def notice(message_id: int, action: Any, at: datetime, sender: int = MEMBER) -> Any:
    """群内的提示消息，例如“加入了群组”。"""
    message = t.MessageService(
        message_id, PEER, date=at, from_id=t.PeerUser(sender), action=action
    )
    return t.UpdateNewChannelMessage(message, 1, 1)


def state_change(
    before: Any, after: Any, at: datetime, actor: int = MEMBER, invite: Any = None
) -> Any:
    """只有管理员 Bot 才会收到的成员状态更新。"""
    return t.UpdateChannelParticipant(
        1,
        at,
        actor,
        MEMBER,
        1,
        prev_participant=before,
        new_participant=after,
        invite=invite,
    )


def participant() -> Any:
    return t.ChannelParticipant(MEMBER, None)


def kicked_out(by: int) -> Any:
    rights = t.ChatBannedRights(None, view_messages=True)
    return t.ChannelParticipantBanned(t.PeerUser(MEMBER), by, None, rights, left=True)


async def failures(user_id: int = MEMBER) -> int:
    async with async_session() as session:
        return await VerificationRepository(session).count_failures(user_id)


async def is_pending() -> bool:
    async with async_session() as session:
        return await VerificationRepository(session).get(MEMBER) is not None


async def set_limit(limit: int) -> None:
    async with async_session() as session:
        await ConfigRepository(session).set_settings(
            "policy:verification_max_failures", str(limit)
        )


# ------------------------------------------------------------------ 先验证后入群


async def test_applicant_is_admitted_after_answering(env: AppEnv, group: GatedGroup):
    await apply(env)
    title = TelegramMessage.escape_markdown("影音**群")
    assert group.left_in(MEMBER) == [f"您正在申请加入 **{title}**。"]
    assert group.left_in(GROUP) == []
    assert MEMBER not in group.inside

    await click(env)
    assert group.inside == {MEMBER}
    assert group.left_in(MEMBER) == ["验证成功！已批准您加入群组。"]
    assert group.left_in(GROUP) == ["🎉 欢迎新成员 [user9](tg://user?id=9) 加入本群！"]
    [welcome_id] = group.chats[GROUP]
    assert env.scheduler.jobs.keys() == {f"welcome_{welcome_id}"}
    assert MEMBER not in group.muted_by
    assert not env.notifications

    # 批准后的成员状态更新不能再触发一次验证
    for actor, invite in ((BOT, None), (MEMBER, t.ChatInvitePublicJoinRequests())):
        update = state_change(None, participant(), utc_now(), actor, invite)
        assert await fire(env, update) == 0
    assert not await is_pending()


async def test_approved_applicant_is_never_asked_again_in_the_group(
    env: AppEnv, group: GatedGroup, monkeypatch: pytest.MonkeyPatch
):
    """入群事件可能不带审批信息，也可能先于批准的响应到达。"""
    await apply(env)
    admit = group.answer_join_request
    prompts: list[int] = []

    async def admit_and_notify(user_id: int, **options: Any) -> bool:
        result = await admit(user_id, **options)
        prompts.append(await fire(env, state_change(None, participant(), utc_now())))
        return result

    monkeypatch.setattr(group, "answer_join_request", admit_and_notify)
    await click(env)
    prompts.append(await fire(env, state_change(None, participant(), utc_now())))
    assert prompts == [0, 0]
    assert MEMBER not in group.muted_by

    # 只在刚批准后的一小段时间内有效
    earlier = utc_now() - timedelta(minutes=6)
    monkeypatch.setitem(verification_service._recently_admitted, MEMBER, earlier)
    assert await fire(env, state_change(None, participant(), utc_now())) == 1
    verification_service._remember_admission(8)
    assert verification_service._recently_admitted.keys() == {8}


@pytest.mark.parametrize("reason", ["error", "withdrawn"])
async def test_failed_approval_does_not_exempt_from_verification(
    env: AppEnv, group: GatedGroup, reason: str
):
    await apply(env)
    if reason == "error":
        group.request_error = ConnectionError()
    else:
        group.requests.clear()
    await click(env)
    group.inside.add(MEMBER)
    assert await fire(env, state_change(None, participant(), utc_now())) == 1


@pytest.mark.parametrize("ending", ["wrong", "timeout"])
async def test_failed_applicant_leaves_nothing_in_the_group(
    env: AppEnv, group: GatedGroup, ending: str
):
    server_id, media = await env.add_media_server("emby")
    media_id = media.add_user("u9")
    await env.add_account(MEMBER, server_id, media_id)
    await apply(env)
    if ending == "wrong":
        await click(env, "99999")
        text = "答案错误。请重新申请加入群组后再试，还有 2 次机会。"
    else:
        assert await kick_unverified_user(MEMBER)
        text = "您未在时限内完成验证，入群申请已失效。请重新申请加入群组后再试，还有 2 次机会。"
    assert group.left_in(MEMBER) == [text]
    assert group.chats[GROUP] == {}
    assert not group.requests and not group.inside and not group.kicked
    assert await failures() == 1
    # 只是没能入群，不应删除其媒体账号
    assert media.has_user(media_id)
    [sent] = env.notifications
    assert (sent.payload.action, sent.payload.cleaned_accounts_summary) == (
        "declined",
        "",
    )


@pytest.mark.parametrize("value", [None, "99999"])
async def test_result_is_shown_even_if_the_applicant_cannot_be_messaged(
    env: AppEnv,
    group: GatedGroup,
    monkeypatch: pytest.MonkeyPatch,
    value: str | None,
):
    """申请处理完毕后，Bot 不能再向从未点过「开始」的用户发送新消息。"""
    await apply(env)
    send = group.send_message

    async def refuse(chat_id: Any, *args: Any, **kwargs: Any) -> Any:
        if chat_id == MEMBER:
            raise errors.UserIsBlockedError(None)
        return await send(chat_id, *args, **kwargs)

    monkeypatch.setattr(group, "send_message", refuse)
    popup = await click(env, value)
    assert popup is not None and len(popup) <= 200  # Telegram 弹窗的长度上限
    assert popup.startswith("答案错误。" if value else "验证成功！")
    assert (MEMBER in group.inside) == (value is None)
    assert group.chats[MEMBER] == {}


async def test_reapplying_while_pending_keeps_one_captcha(
    env: AppEnv, group: GatedGroup
):
    await apply(env)
    [captcha_id] = group.chats[MEMBER]
    await apply(env)
    assert list(group.chats[MEMBER]) == [captcha_id]
    await click(env)
    assert MEMBER in group.inside


async def test_captcha_can_be_requested_if_it_was_not_delivered(
    env: AppEnv, group: GatedGroup, monkeypatch: pytest.MonkeyPatch
):
    """验证码未送达不算用户失败；点击开始或重新申请都能再次获取。"""
    blocked = AsyncMock(side_effect=errors.UserIsBlockedError(None))
    with monkeypatch.context() as patch:
        patch.setattr(group, "send_message", blocked)
        await apply(env)
    assert await is_pending()
    await apply(env)
    assert len(group.chats[MEMBER]) == 1
    await open_bot(env)
    assert len(group.chats[MEMBER]) == 1

    group.chats[MEMBER].clear()
    async with async_session() as session:
        await VerificationRepository(session).delete(MEMBER)
    with monkeypatch.context() as patch:
        patch.setattr(group, "send_message", blocked)
        await apply(env)
    assert await kick_unverified_user(MEMBER)
    assert await failures() == 0
    assert not group.requests


@pytest.mark.parametrize("ending", ["right", "timeout"])
async def test_withdrawn_request(env: AppEnv, group: GatedGroup, ending: str):
    """申请已撤回，或已由管理员拒绝。"""
    await apply(env)
    group.requests.clear()
    if ending == "right":
        await click(env)
        assert group.left_in(MEMBER) == ["您的入群申请已失效，请重新申请加入群组。"]
    else:
        assert await kick_unverified_user(MEMBER)
        assert group.left_in(MEMBER) == []
    assert not env.scheduler.jobs or ending == "timeout"
    assert MEMBER not in group.inside
    assert await failures() == 0
    assert not env.notifications
    assert group.chats[GROUP] == {}


@pytest.mark.parametrize("is_event_received", [True, False])
async def test_admin_approves_before_the_answer(
    env: AppEnv, group: GatedGroup, is_event_received: bool
):
    await apply(env)
    group.requests.clear()
    group.inside.add(MEMBER)
    if is_event_received:
        update = state_change(None, participant(), utc_now(), ADMIN)
        assert await fire(env, update) == 0
        assert not await is_pending()
        assert group.left_in(MEMBER) == []
        assert not env.scheduler.jobs
    else:
        await click(env)
        assert group.left_in(MEMBER) == ["验证成功！已批准您加入群组。"]
    assert MEMBER in group.inside


async def test_requests_are_left_to_admins_when_verification_is_off(
    env: AppEnv, group: GatedGroup
):
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_VERIFICATION] = "false"
    await apply(env)
    assert group.requests == {MEMBER}
    assert not await is_pending() and not group.chats[MEMBER]


async def test_requests_to_other_chats_are_ignored(env: AppEnv, group: GatedGroup):
    await apply(env, peer=t.PeerChat(5))
    assert not await is_pending() and not group.chats[MEMBER]


async def test_nameless_applicant_is_declined(
    env: AppEnv, group: GatedGroup, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(group, "get_user_name", AsyncMock(return_value=False))
    await apply(env)
    assert not group.requests and not await is_pending()


async def test_failed_approval_can_be_retried(env: AppEnv, group: GatedGroup):
    await apply(env)
    group.request_error = ConnectionError()
    assert not await answer(env)
    assert MEMBER not in group.inside and f"kick_{MEMBER}" in env.scheduler.jobs
    group.request_error = None
    assert await answer(env)
    assert MEMBER in group.inside


async def test_failed_decline_is_retried(env: AppEnv, group: GatedGroup):
    await apply(env)
    group.request_error = errors.FloodWaitError(None, capture=30)
    assert not await kick_unverified_user(MEMBER)
    assert await failures() == 0 and group.requests == {MEMBER}
    group.request_error = None
    assert await kick_unverified_user(MEMBER)
    assert await failures() == 1 and not group.requests


@pytest.mark.parametrize("muted_by", ["leftover", "marked", "admin"])
async def test_mute_after_approval(env: AppEnv, group: GatedGroup, muted_by: str):
    """入群后验证留下的临时禁言要解除，管理员的禁言要保留。"""
    group.muted_by[MEMBER] = ADMIN if muted_by == "admin" else BOT
    if muted_by == "marked":
        async with async_session() as session:
            await VerificationRepository(session).mark_muted(MEMBER)
    await apply(env)
    assert await answer(env)
    assert (MEMBER in group.muted_by) == (muted_by != "leftover")


# ------------------------------------------------------------------ 多次失败


async def fail_once(env: AppEnv, group: GatedGroup, *, is_applicant: bool) -> None:
    if is_applicant:
        await apply(env)
    else:
        group.inside.add(MEMBER)
        event = change(env, "成员加入了群组", user_joined=True)
        await membership.user_join_handler(env.app, event)
        await open_bot(env)
    assert await kick_unverified_user(MEMBER)


@pytest.mark.parametrize("is_applicant", [True, False])
async def test_repeated_failures_lead_to_a_ban(
    env: AppEnv, group: GatedGroup, is_applicant: bool
):
    for count in (1, 2):
        await fail_once(env, group, is_applicant=is_applicant)
        assert await failures() == count
        assert not group.banned
    group.chats[MEMBER].clear()
    await fail_once(env, group, is_applicant=is_applicant)
    assert group.banned == {MEMBER}
    assert group.chats[GROUP] == {}
    [text] = group.left_in(MEMBER)
    assert text.endswith(
        "您多次未通过验证，无法再次加入群组。如有疑问，请联系群组管理员。"
    )
    assert env.notifications[0].payload.action != "banned"
    assert await failures() == 0  # 管理员解封后重新计数


async def test_passing_resets_the_failures(env: AppEnv, group: GatedGroup):
    for _ in range(2):
        await fail_once(env, group, is_applicant=True)
    await apply(env)
    assert await answer(env)
    assert await failures() == 0


async def test_failures_can_be_unlimited(env: AppEnv, group: GatedGroup):
    await set_limit(0)
    for _ in range(5):
        group.chats[MEMBER].clear()
        await fail_once(env, group, is_applicant=True)
    assert not group.banned
    assert group.left_in(MEMBER)[0].endswith("请重新申请加入群组后再试。")


async def test_old_failures_are_forgotten(env: AppEnv, group: GatedGroup):
    async with async_session() as session:
        old = utc_now() - timedelta(days=31)
        for user_id in (MEMBER, 8):
            session.add(
                VerificationFailure(user_id=user_id, count=9, last_failed_at=old)
            )
        await session.commit()
    await fail_once(env, group, is_applicant=True)
    assert not group.banned and await failures() == 1
    async with async_session() as session:
        assert await session.get(VerificationFailure, 8) is None


async def test_admin_removal_is_not_counted(env: AppEnv, group: GatedGroup):
    await apply(env)
    async with async_session() as session:
        service = VerificationService(env.app, session)
        assert (await service.reject_verification(MEMBER)).success
    assert await failures() == 0 and not group.requests


async def test_applicant_is_declined_even_if_the_ban_fails(
    env: AppEnv, group: GatedGroup
):
    await set_limit(1)
    group.ban_error = errors.ChatAdminRequiredError(None)
    await fail_once(env, group, is_applicant=True)
    assert not group.requests and not group.banned
    assert await failures() == 1
    assert group.left_in(MEMBER)[0].endswith("请重新申请加入群组后再试。")
    assert env.notifications[0].payload.action == "declined"


# ------------------------------------------------------------------ 事件去重


@pytest.mark.parametrize("order", ["notice first", "state first", "together"])
async def test_one_join_shows_one_prompt(env: AppEnv, group: GatedGroup, order: str):
    """同一次入群会收到群内提示与成员状态更新两个事件。"""
    group.inside.add(MEMBER)
    now = utc_now()
    message_id = group.post(GROUP, "成员加入了群组").id
    shown = notice(message_id, t.MessageActionChatAddUser([MEMBER]), now)
    state = state_change(None, participant(), now + timedelta(seconds=1))
    if order == "notice first":
        prompts = await fire(env, shown) + await fire(env, state)
    elif order == "state first":
        prompts = sum(await asyncio.gather(fire(env, state), fire(env, shown)))
    else:
        prompts = sum(await asyncio.gather(fire(env, shown), fire(env, state)))
    assert prompts == 1
    # 记住了入群提示，验证失败后群内不留消息
    assert await kick_unverified_user(MEMBER)
    assert group.chats[GROUP] == {}


async def test_join_without_notice_is_verified(env: AppEnv, group: GatedGroup):
    """群组隐藏成员时没有群内提示；上一次入群的提示不能掩盖这一次。"""
    group.inside.add(MEMBER)
    earlier = utc_now() - timedelta(seconds=30)
    action = t.MessageActionChatAddUser([MEMBER])
    assert await fire(env, notice(1, action, earlier)) == 1
    assert await fire(env, state_change(None, participant(), utc_now())) == 1
    assert MEMBER in group.muted_by


async def test_one_departure_is_cleaned_up_once(env: AppEnv, group: GatedGroup):
    now = utc_now()
    await fire(env, notice(1, t.MessageActionChatDeleteUser(MEMBER), now))
    await fire(env, state_change(participant(), None, now))
    assert [n.name for n in env.notifications] == ["MemberLeftCleanupAuditPayload"]


async def test_own_actions_are_not_treated_as_membership_changes(
    env: AppEnv, group: GatedGroup
):
    """Bot 移出成员、封禁申请者后也会收到成员状态更新。"""
    now = utc_now()
    await fire(env, state_change(kicked_out(BOT), None, now, BOT))
    assert await fire(env, state_change(None, kicked_out(BOT), now, BOT)) == 0
    assert not env.notifications and not await is_pending()


async def test_admin_bans_an_applicant(env: AppEnv, group: GatedGroup):
    await apply(env)
    update = state_change(None, kicked_out(MEMBER), utc_now(), actor=2)
    assert await fire(env, update) == 0
    assert not await is_pending() and not group.muted_by


@pytest.mark.parametrize(("inviter", "prompts"), [(ADMIN, 0), (8, 1)])
@pytest.mark.parametrize("is_notice", [True, False])
async def test_only_members_added_by_an_admin_skip_verification(
    env: AppEnv, group: GatedGroup, inviter: int, prompts: int, is_notice: bool
):
    group.inside.add(MEMBER)
    now = utc_now()
    if is_notice:
        update = notice(1, t.MessageActionChatAddUser([MEMBER]), now, sender=inviter)
    else:
        update = state_change(None, participant(), now, inviter)
    assert await fire(env, update) == prompts


async def test_joining_by_another_way_starts_the_usual_verification(
    env: AppEnv, group: GatedGroup
):
    await apply(env)
    group.inside.add(MEMBER)
    action = t.MessageActionChatAddUser([MEMBER])
    assert await fire(env, notice(1, action, utc_now())) == 1
    assert group.left_in(MEMBER) == []
    async with async_session() as session:
        pending = await VerificationRepository(session).get(MEMBER)
    assert pending is not None and not pending.is_join_request
    await leave(env)
    assert not await is_pending()


async def test_remembered_notices_are_limited(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(membership, "_MAX_REMEMBERED_NOTICES", 3)
    for user_id in (1, 2, 3, 1, 4):
        membership._remember_notice([user_id], True, utc_now())
    assert [user_id for user_id, _ in membership._handled_notices] == [3, 1, 4]


# ------------------------------------------------------------------ 合并通知


def rejection(user_id: int, cleaned: str = "") -> VerificationRejectAuditPayload:
    return VerificationRejectAuditPayload(
        user_id, f"<user{user_id}>", "declined", "入群验证超时", cleaned
    )


async def test_many_rejections_are_merged(env: AppEnv, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(verification_audit, "_WINDOW_SECONDS", 0.05)
    digest = get_rejection_digest(env.app)
    async with async_session() as session:
        for user_id in range(100, 140):
            await digest.add(rejection(user_id), session)
    assert len(env.notifications) == 1
    await env.settle()
    _, summary = env.notifications
    assert isinstance(summary.payload, VerificationRejectSummaryPayload)
    assert len(summary.payload.rejections) == 39

    # 平静之后恢复为逐条立即通知
    async with async_session() as session:
        await digest.add(rejection(200), session)
    assert env.notifications[-1].payload == rejection(200)
    await env.settle()
    assert len(env.notifications) == 3


async def test_held_rejections_are_sent_on_shutdown(env: AppEnv):
    digest = get_rejection_digest(env.app)
    async with async_session() as session:
        await digest.add(rejection(1), session)
        await digest.add(rejection(2), session)
    await digest.flush()
    await digest.flush()
    assert [n.payload for n in env.notifications] == [rejection(1), rejection(2)]


def test_summary_content():
    items = [rejection(user_id) for user_id in range(12)]
    items += [rejection(0), rejection(50, "已清理 <Emby>")]
    html = NotificationRenderer.render(
        VerificationRejectSummaryPayload(items)
    ).telegram_html
    assert "<b>14</b> 次，涉及 13 人" in html
    assert "入群验证超时: <code>14</code>" in html
    assert "&lt;user0&gt;" in html and "，另有 3 人" in html
    assert "已清理 &lt;Emby&gt;" in html
    # 数量再多也不能超出 Telegram 的长度上限
    items = [rejection(user_id, "x" * 500) for user_id in range(500)]
    html = NotificationRenderer.render(
        VerificationRejectSummaryPayload(items)
    ).telegram_html
    assert len(html) < 4096
    assert html.count("tg://user?id=") == 10 + 20
    assert "，另有 490 人" in html and "另有 480 人" in html


async def test_summary_reaches_admins(live_env: AppEnv):
    digest = get_rejection_digest(live_env.app)
    async with async_session() as session:
        for user_id in (1, 2, 3):
            await digest.add(rejection(user_id), session)
    await digest.flush()
    await NotificationService(live_env.app).runtime.drain(10)
    texts = [kw["message"] for name, _, kw in live_env.telegram.calls if "send" in name]
    assert len(texts) == 2
    assert "入群验证未通过汇总" in texts[1]


# ------------------------------------------------------------------ Telegram 接口


@pytest.mark.parametrize(
    "error",
    [None, errors.HideRequesterMissingError, errors.UserAlreadyParticipantError],
)
async def test_client_answers_join_requests(
    monkeypatch: pytest.MonkeyPatch, error: type[Exception] | None
):
    wrapper = TelethonClientWarper(main.app)
    monkeypatch.setattr(wrapper, "_wait_until_online", AsyncMock())
    client = AsyncMock(side_effect=error(None) if error else None)
    client.get_input_entity = AsyncMock(side_effect=lambda value: value)
    client.get_entity = AsyncMock(return_value=MagicMock(title="群组"))
    monkeypatch.setattr(wrapper, "client", client)
    is_open = await wrapper.answer_join_request(MEMBER, approved=True)
    assert is_open == (error is None)
    [call] = client.await_args_list
    request = call.args[0]
    assert isinstance(request, HideChatJoinRequestRequest)
    assert (request.user_id, request.approved) == (MEMBER, True)

    assert await wrapper.get_chat_title() == await wrapper.get_chat_title() == "群组"
    client.get_entity.assert_awaited_once()


# ------------------------------------------------------------------ 只有成员状态更新


def muted_by(actor: int, *, left: bool = False) -> Any:
    rights = t.ChatBannedRights(None, send_messages=True)
    return t.ChannelParticipantBanned(
        t.PeerUser(MEMBER), actor, None, rights, left=left
    )


async def join_silently(env: AppEnv, group: GatedGroup) -> None:
    """群组隐藏了成员：入群时没有群内提示，只有成员状态更新。"""
    group.inside.add(MEMBER)
    assert await fire(env, state_change(None, participant(), utc_now())) == 1
    assert await is_pending()


async def test_lifting_an_automatic_ban_keeps_the_account(
    env: AppEnv, group: GatedGroup
):
    """不在群内的用户多次申请失败被封禁，管理员解封时不能当作其退群而删除账号。"""
    server_id, media = await env.add_media_server("emby")
    media_id = media.add_user("u9")
    await env.add_account(MEMBER, server_id, media_id)
    for _ in range(3):
        await apply(env)
        assert await kick_unverified_user(MEMBER)
    assert group.banned == {MEMBER}
    await fire(env, state_change(kicked_out(BOT), None, utc_now(), actor=ADMIN))
    assert media.has_user(media_id)


@pytest.mark.parametrize("before", [participant, lambda: muted_by(BOT)])
async def test_admin_ban_without_a_notice_ends_verification(
    env: AppEnv, group: GatedGroup, before: Any
):
    """超时移出以“封禁后立即解封”实现，不结束验证的话会解除管理员的封禁。"""
    await join_silently(env, group)
    await fire(env, state_change(before(), kicked_out(ADMIN), utc_now(), actor=ADMIN))
    assert not await is_pending()
    assert await kick_unverified_user(MEMBER)
    assert not group.kicked


async def test_removed_member_loses_account_without_a_notice(
    env: AppEnv, group: GatedGroup
):
    server_id, media = await env.add_media_server("emby")
    media_id = media.add_user("u9")
    await env.add_account(MEMBER, server_id, media_id)
    muted = state_change(participant(), muted_by(ADMIN), utc_now(), actor=ADMIN)
    await fire(env, muted)
    assert media.has_user(media_id), "禁言不是离群"
    await fire(
        env, state_change(participant(), kicked_out(ADMIN), utc_now(), actor=ADMIN)
    )
    assert not media.has_user(media_id)


@pytest.mark.parametrize("after", [participant, lambda: t.ChannelParticipantAdmin])
async def test_unmuting_by_an_admin_counts_as_approval(
    env: AppEnv, group: GatedGroup, after: Any
):
    await join_silently(env, group)
    # Bot 自己禁言产生的更新不算
    await fire(env, state_change(participant(), muted_by(BOT), utc_now(), actor=BOT))
    assert await is_pending()

    group.muted_by.clear()
    await fire(env, state_change(muted_by(BOT), after(), utc_now(), actor=ADMIN))
    assert not await is_pending()
    assert group.left_in(GROUP) == [], "验证提示随之删除"
    assert await kick_unverified_user(MEMBER)
    assert not group.kicked


async def test_muted_member_rejoining_silently_stays_muted(
    env: AppEnv, group: GatedGroup
):
    group.inside.add(MEMBER)
    group.muted_by[MEMBER] = ADMIN
    before, after = muted_by(ADMIN, left=True), muted_by(ADMIN)
    assert await fire(env, state_change(before, after, utc_now())) == 0
    assert group.muted_by == {MEMBER: ADMIN}


async def test_invitation_by_an_anonymous_admin_is_exempt(
    env: AppEnv, group: GatedGroup
):
    """匿名管理员拉人时，提示的操作者是群组本身，随后的状态更新才带有真实身份。"""
    group.inside.add(MEMBER)
    now = utc_now()
    message = t.MessageService(
        1, PEER, now, t.MessageActionChatAddUser([MEMBER]), from_id=PEER
    )
    assert await fire(env, t.UpdateNewChannelMessage(message, 1, 1)) == 0
    assert await fire(env, state_change(None, participant(), now, ADMIN)) == 0
    assert not await is_pending()
    assert not group.muted_by


def test_only_the_main_group_is_watched(monkeypatch: pytest.MonkeyPatch):
    update = state_change(None, participant(), utc_now())
    assert not membership._is_main_group(update)
    monkeypatch.setattr(membership.settings, "telegram_chat_id", -1000000000001)
    assert membership._is_main_group(update)
