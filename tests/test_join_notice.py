"""入群须知：申请入群时弹出验证页面，读完须知、答对题目后才能完成验证。"""

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from sqlalchemy import update
from telethon import errors
from telethon.tl import types as t
from telethon.tl.functions.bots import SetJoinChatResultsRequest
from telethon.tl.functions.messages import HideChatJoinRequestRequest

import main
from bot import membership
from clients import bot_api
from core.database import async_session
from core.telegram_manager import JoinGuard, TelethonClientWarper
from core.time_utils import utc_now
from models.orm import PendingVerification
from repositories.config_repo import ConfigRepository
from repositories.verification_repo import VerificationRepository
from services.join_notice import JoinNotice
from services.verification_service import kick_unverified_user
from tests.support import AppEnv, login
from tests.test_join_requests import PEER, GatedGroup, failures, is_pending
from tests.test_verification import ADMIN, GROUP, MEMBER, click, join, open_bot

PAGE_URL = "https://bot.example.test/webapp/join"
QUERY = 987654321
NOTICE = {
    "join_notice_enabled": True,
    "join_notice_text": "1. 禁止广告\n2. 求片用小程序 https://example.com/a",
    "join_notice_url": "",
    "join_notice_seconds": 15,
    "join_notice_question": "在哪里求片？",
    "join_notice_answer": "小程序",
    "join_notice_wrong_answers": "群里\n私聊管理员",
}


@pytest.fixture
def group(env: AppEnv, monkeypatch: pytest.MonkeyPatch) -> GatedGroup:
    fake = GatedGroup(env.app)
    env.telegram = env.app.state.telethon_client = fake
    main.app.state = env.app.state
    monkeypatch.setattr(membership, "_NOTICE_WAIT_SECONDS", 0.05)
    return fake


async def apply(
    env: AppEnv, query_id: int | None = QUERY, peer: Any = PEER, user_id: int = MEMBER
) -> None:
    """用户点击「申请加入」；本 Bot 担任审核 Bot 时带有查询编号。"""
    group: Any = env.telegram
    group.requests.add(user_id)
    invite = t.ChatInvitePublicJoinRequests()
    request = t.UpdateBotChatInviteRequester(
        peer, utc_now(), user_id, "", invite, 1, query_id=query_id
    )
    await membership.join_request_handler(env.app, request)


async def save_notice(api: httpx2.AsyncClient, **changes: Any) -> httpx2.Response:
    return await api.post(
        "/api/settings/system/join_notice",
        json=NOTICE | changes,
        headers=login(ADMIN),
    )


async def visit(
    api: httpx2.AsyncClient, step: str = "open", user_id: int = MEMBER, **body: Any
) -> Any:
    """在页面上完成一步，返回页面随后的内容。"""
    response = await api.post(
        f"/api/miniapp/join/{step}", json=body, headers=login(user_id)
    )
    assert response.status_code == 200, response.text
    return response.json()


async def wait(seconds: int) -> None:
    """让阅读开始的时间提前，相当于过去了一段时间。"""
    async with async_session() as session:
        pending = await VerificationRepository(session).get(MEMBER)
        assert pending is not None and pending.reading_started_at is not None
        await session.execute(
            update(PendingVerification).values(
                reading_started_at=pending.reading_started_at
                - timedelta(seconds=seconds)
            )
        )
        await session.commit()


async def right_answer() -> str:
    async with async_session() as session:
        pending = await VerificationRepository(session).get(MEMBER)
        assert pending is not None and pending.captcha_answer is not None
        return pending.captcha_answer


def sent(group: GatedGroup, name: str) -> list[tuple[Any, ...]]:
    return [args for call, args, _ in group.calls if call == name]


# ---------------------------------------------------------------- 弹出验证页面


async def test_applicant_sees_the_page_right_away(
    env: AppEnv, group: GatedGroup, api: Any
):
    await apply(env)
    assert sent(group, "show_join_page") == [(QUERY, PAGE_URL)]
    assert not group.chats[MEMBER] and not group.chats[GROUP]

    page = await visit(api)
    assert (page["step"], page["notice"], page["chat_title"]) == (
        "captcha",
        None,
        "影音**群",
    )
    assert page["captcha"]["image"].startswith("data:image/png;base64,iVBOR")
    assert await right_answer() in page["captcha"]["options"]
    assert len(set(page["captcha"]["options"])) == 4

    result = await visit(api, "captcha", answer=await right_answer())
    assert result == {"success": True, "message": "验证成功！已批准您加入群组。"}
    assert group.inside == {MEMBER}
    assert not await is_pending()
    assert (await visit(api))["step"] == "none"


@pytest.mark.parametrize("approved", [True, False])
async def test_the_query_is_answered_with_the_result(
    env: AppEnv,
    group: GatedGroup,
    api: Any,
    monkeypatch: pytest.MonkeyPatch,
    approved: bool,
):
    answer = AsyncMock(return_value=True)
    monkeypatch.setattr(group, "answer_join_request", answer)
    await apply(env)
    await visit(api)
    value = await right_answer() if approved else "99999"
    assert (await visit(api, "captcha", answer=value))["success"] == approved
    answer.assert_awaited_once_with(MEMBER, approved=approved, query_id=QUERY)


async def test_private_message_is_used_if_the_page_cannot_be_shown(
    env: AppEnv, group: GatedGroup, monkeypatch: pytest.MonkeyPatch
):
    broken = AsyncMock(side_effect=errors.BadRequestError(None, "QUERY_ID_INVALID"))
    monkeypatch.setattr(group, "show_join_page", broken)
    await apply(env)
    assert len(group.chats[MEMBER]) == 1
    await click(env)
    assert MEMBER in group.inside


async def test_reapplying_keeps_the_progress(
    env: AppEnv, group: GatedGroup, api: Any, monkeypatch: pytest.MonkeyPatch
):
    await save_notice(api)
    await apply(env)
    await visit(api)
    await wait(10)
    deadline = env.scheduler.jobs[f"kick_{MEMBER}"]
    await apply(env, QUERY + 1)
    assert sent(group, "show_join_page")[-1] == (QUERY + 1, PAGE_URL)
    assert (await visit(api))["notice"]["wait_seconds"] in (4, 5)
    assert env.scheduler.jobs[f"kick_{MEMBER}"] == deadline

    answer = AsyncMock(return_value=True)
    monkeypatch.setattr(group, "answer_join_request", answer)
    assert await kick_unverified_user(MEMBER)
    answer.assert_awaited_once_with(MEMBER, approved=False, query_id=QUERY + 1)


@pytest.mark.parametrize("opened", [True, False])
async def test_timeout_only_counts_if_the_page_was_opened(
    env: AppEnv, group: GatedGroup, api: Any, opened: bool
):
    """旧版客户端可能弹不出页面，不能因此封禁申请者。"""
    await apply(env)
    if opened:
        await visit(api)
    assert await kick_unverified_user(MEMBER)
    assert await failures() == int(opened)
    assert not group.requests


@pytest.mark.parametrize("reason", ["disabled", "other_chat"])
async def test_other_requests_are_left_to_admins(
    env: AppEnv, group: GatedGroup, reason: str
):
    peer: Any = PEER
    if reason == "disabled":
        ConfigRepository.cache[ConfigRepository.KEY_ENABLE_VERIFICATION] = "false"
    else:
        peer = t.PeerChat(5)
    await apply(env, peer=peer)
    assert sent(group, "leave_join_request_to_admins") == [(QUERY,)]
    assert not sent(group, "show_join_page") and not await is_pending()

    group.calls.clear()
    await apply(env, None, peer=peer)
    assert not group.calls


# -------------------------------------------------------------------- 阅读须知


async def test_notice_must_be_read_before_the_captcha(
    env: AppEnv, group: GatedGroup, api: Any
):
    assert (await save_notice(api)).status_code == 200
    await apply(env)
    page = await visit(api)
    assert (page["step"], page["captcha"], page["is_join_request"]) == (
        "notice",
        None,
        True,
    )
    notice = page["notice"]
    assert notice["text"] == NOTICE["join_notice_text"]
    assert sorted(notice["options"]) == sorted(["小程序", "群里", "私聊管理员"])
    assert notice["wait_seconds"] in (14, 15)

    page = await visit(api, "notice", answer="小程序")
    assert page["step"] == "notice"
    assert page["message"] in ("请再阅读 14 秒", "请再阅读 15 秒")

    await wait(15)
    page = await visit(api, "notice", answer="小程序")
    assert (page["step"], page["message"]) == ("captcha", "")
    assert (await visit(api))["step"] == "captcha"
    assert (await visit(api, "captcha", answer=await right_answer()))["success"]
    assert group.inside == {MEMBER}


async def test_wrong_answer_restarts_the_reading(
    env: AppEnv, group: GatedGroup, api: Any
):
    await save_notice(api)
    await apply(env)
    await visit(api)
    await wait(20)
    page = await visit(api, "notice", answer="群里")
    assert (page["step"], page["message"]) == (
        "notice",
        "答错了，请重新阅读入群须知",
    )
    assert page["notice"]["wait_seconds"] in (14, 15)
    assert await is_pending() and await failures() == 0
    await wait(20)
    assert (await visit(api, "notice", answer="小程序"))["step"] == "captcha"


async def test_link_has_to_be_opened(env: AppEnv, group: GatedGroup, api: Any):
    link = "https://example.com/rules?id=1"
    await save_notice(
        api,
        join_notice_text="",
        join_notice_url=f" {link} ",
        join_notice_seconds=0,
        join_notice_question="",
        join_notice_answer="",
        join_notice_wrong_answers="",
    )
    await apply(env)
    page = await visit(api)
    assert (page["notice"]["url"], page["notice"]["options"]) == (link, [])
    page = await visit(api, "notice")
    assert (page["step"], page["message"]) == ("notice", "请先打开链接阅读")
    assert (await visit(api, "notice", is_link_opened=True))["step"] == "captcha"


async def test_reading_cannot_be_skipped(env: AppEnv, group: GatedGroup, api: Any):
    """直接调用接口，或点选旧的验证码按钮，都不能跳过须知。"""
    await apply(env, None)
    [captcha_id] = group.chats[MEMBER]
    answer = await right_answer()
    await save_notice(api)

    # 没有打开过页面就提交，不能算已读
    page = await visit(api, "notice", answer="小程序")
    assert (page["step"], page["message"]) == ("notice", "请再阅读 15 秒")
    result = await visit(api, "captcha", answer=answer)
    assert not result["success"] and "请先阅读入群须知" in result["message"]
    await click(env, answer, captcha_id)
    assert await is_pending() and not group.inside and await failures() == 0


async def test_failed_approval_does_not_require_reading_again(
    env: AppEnv, group: GatedGroup, api: Any
):
    await save_notice(api)
    await apply(env)
    await visit(api)
    await wait(15)
    await visit(api, "notice", answer="小程序")
    group.request_error = ConnectionError()
    result = await visit(api, "captcha", answer=await right_answer())
    assert not result["success"] and "请稍后再次点击答案重试" in result["message"]
    assert (await visit(api))["step"] == "captcha"
    group.request_error = None
    assert (await visit(api, "captcha", answer=await right_answer()))["success"]


async def test_page_only_shows_the_visitors_own_verification(
    env: AppEnv, group: GatedGroup, api: Any
):
    await save_notice(api)
    await apply(env)
    assert (await visit(api, user_id=55))["step"] == "none"
    assert (await visit(api, "notice", user_id=55, answer="小程序"))["step"] == "none"
    assert not (await visit(api, "captcha", user_id=55, answer="1"))["success"]
    assert await is_pending()
    for step in ("open", "notice", "captcha"):
        response = await api.post(
            f"/api/miniapp/join/{step}",
            json={"answer": "1"},
            headers={"X-Telegram-Init-Data": "user=%7B%22id%22%3A9%7D&hash=0"},
        )
        assert response.status_code == 401


# ------------------------------------------------------------------ 私聊与群内


def page_button(kwargs: dict[str, Any]) -> str:
    [[button]] = kwargs["buttons"]
    assert isinstance(button.type, t.InlineButtonTypeWebView)
    assert kwargs["file"] is None
    return button.type.url


async def test_private_message_leads_to_the_page(
    env: AppEnv, group: GatedGroup, api: Any, monkeypatch: pytest.MonkeyPatch
):
    await save_notice(api)
    links: list[str] = []
    send = group.send_message

    async def record(chat_id: Any, text: str, **kwargs: Any) -> Any:
        if chat_id == MEMBER:
            links.append(page_button(kwargs))
        return await send(chat_id, text, **kwargs)

    monkeypatch.setattr(group, "send_message", record)
    await apply(env, None)
    assert links == [PAGE_URL]
    [text] = group.chats[MEMBER].values()
    assert "阅读入群须知并完成验证" in text

    await visit(api)
    await wait(15)
    await visit(api, "notice", answer="小程序")
    assert (await visit(api, "captcha", answer=await right_answer()))["success"]
    assert group.inside == {MEMBER}
    assert group.chats[MEMBER] == {}


async def test_member_who_already_joined_reads_it_too(
    env: AppEnv, group: GatedGroup, api: Any
):
    await save_notice(api)
    group.inside.add(MEMBER)
    assert await join(env)
    [prompt] = [text for text in group.chats[GROUP].values() if "欢迎" in text]
    assert "阅读入群须知、完成人机验证" in prompt
    await open_bot(env)
    assert MEMBER in group.muted_by

    page = await visit(api)
    assert (page["step"], page["is_join_request"]) == ("notice", False)
    await wait(15)
    await visit(api, "notice", answer="小程序")
    assert (await visit(api, "captcha", answer=await right_answer()))["success"]
    assert MEMBER not in group.muted_by


async def test_nothing_changes_without_a_notice(
    env: AppEnv, group: GatedGroup, api: Any
):
    await save_notice(api, join_notice_enabled=False)
    await apply(env, None)
    [text] = group.chats[MEMBER].values()
    assert "选择下方正确答案" in text and "须知" not in text
    await click(env)
    assert MEMBER in group.inside


# ---------------------------------------------------------------------- 设置


async def test_notice_settings_are_cleaned_and_returned(env: AppEnv, api: Any):
    response = await save_notice(
        api,
        join_notice_text="\n 正文 \n",
        join_notice_wrong_answers=" 群里 \n\n群里\n私聊管理员\n",
    )
    assert response.json()["message"] == "入群须知已保存并生效"
    system = (await api.get("/api/settings/system", headers=login(ADMIN))).json()
    assert {key: system[key] for key in NOTICE} == NOTICE | {
        "join_notice_text": "正文",
        "join_notice_wrong_answers": "群里\n私聊管理员",
    }


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"join_notice_text": " "}, "请先填写须知正文或链接"),
        ({"join_notice_text": "字" * 4001}, "不能超过 4000 字"),
        ({"join_notice_url": "example.com"}, "链接无效"),
        ({"join_notice_url": "javascript:alert(1)"}, "链接无效"),
        ({"join_notice_url": "https://["}, "链接无效"),
        ({"join_notice_url": "https://a.test/" + "a" * 1000}, "链接无效"),
        ({"join_notice_seconds": -1}, "0 到 300 秒"),
        ({"join_notice_seconds": 301}, "0 到 300 秒"),
        ({"join_notice_seconds": 241}, "至少要给答题留出 1 分钟"),
        ({"join_notice_question": ""}, "没有填写题目"),
        ({"join_notice_answer": ""}, "需要一个正确答案"),
        ({"join_notice_answer": "甲\n乙"}, "只能有一行"),
        ({"join_notice_wrong_answers": ""}, "至少一个错误答案"),
        ({"join_notice_wrong_answers": "群里\n小程序"}, "不能同时出现"),
        ({"join_notice_wrong_answers": "1\n2\n3\n4\n5\n6"}, "最多 5 个"),
        ({"join_notice_question": "问" * 101}, "不能超过 100 字"),
    ],
)
async def test_invalid_notice_is_rejected(
    env: AppEnv, api: Any, changes: dict[str, Any], message: str
):
    response = await save_notice(api, **changes)
    assert response.status_code == 400
    assert message in response.json()["detail"]
    assert JoinNotice.load() is None


async def test_reading_time_yields_to_a_shorter_time_limit(env: AppEnv, api: Any):
    """之后把验证时限改短，也要给新成员留出答题时间。"""
    assert (await save_notice(api, join_notice_seconds=240)).status_code == 200
    notice = JoinNotice.load()
    assert notice is not None
    assert [notice.wait_seconds(minutes) for minutes in (5, 2, 1)] == [240, 60, 0]


async def test_notice_settings_are_for_admins(env: AppEnv, api: Any):
    for method, url in (
        ("POST", "/api/settings/system/join_notice"),
        ("GET", "/api/settings/join_guard"),
        ("POST", "/api/settings/join_guard"),
    ):
        response = await api.request(method, url, json=NOTICE, headers=login(MEMBER))
        assert response.status_code == 403


# ------------------------------------------------------------- 审核 Bot 的设置


async def test_admin_can_allow_the_popup(
    env: AppEnv, api: Any, monkeypatch: pytest.MonkeyPatch
):
    state = JoinGuard(is_allowed=False, is_assigned=False)
    monkeypatch.setattr(
        env.telegram, "get_join_guard", AsyncMock(side_effect=lambda: state)
    )
    requests: list[httpx2.Request] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        nonlocal state
        requests.append(request)
        state = JoinGuard(is_allowed=True, is_assigned=False)
        return httpx2.Response(200, json={"ok": True, "result": True})

    fake_bot_api(monkeypatch, reply)
    url, headers = "/api/settings/join_guard", login(ADMIN)
    before = (await api.get(url, headers=headers)).json()
    assert before == {"is_allowed": False, "is_assigned": False}
    after = (await api.post(url, headers=headers)).json()
    assert after == {"is_allowed": True, "is_assigned": False}
    [request] = requests
    assert request.url.host == "api.telegram.org"
    assert request.url.path.endswith("/setMySettings")
    assert request.read() == b'{"supports_join_request_queries":true}'


def fake_bot_api(monkeypatch: pytest.MonkeyPatch, reply: Any) -> None:
    original = httpx2.AsyncClient
    monkeypatch.setattr(
        bot_api.httpx2,
        "AsyncClient",
        lambda **_: original(transport=httpx2.MockTransport(reply)),
    )


@pytest.mark.parametrize("failure", ["offline", "rejected", "garbage"])
async def test_bot_token_never_appears_in_errors(
    monkeypatch: pytest.MonkeyPatch, failure: str
):
    def reply(request: httpx2.Request) -> httpx2.Response:
        if failure == "offline":
            raise httpx2.ConnectError(f"failed: {request.url}", request=request)
        if failure == "garbage":
            return httpx2.Response(502, text="<html>")
        body = {"ok": False, "description": "Unauthorized"}
        return httpx2.Response(401, json=body)

    fake_bot_api(monkeypatch, reply)
    with pytest.raises(bot_api.BotApiError) as caught:
        await bot_api.allow_join_queries("123:SECRET")
    assert "SECRET" not in str(caught.value)
    assert (caught.value.__cause__ is None and caught.value.__suppress_context__) or (
        failure == "rejected"
    )
    assert ("Unauthorized" in str(caught.value)) == (failure == "rejected")


async def test_unreadable_guard_state_is_reported(
    env: AppEnv, api: Any, monkeypatch: pytest.MonkeyPatch
):
    broken = AsyncMock(side_effect=ConnectionError())
    monkeypatch.setattr(env.telegram, "get_join_guard", broken)
    response = await api.get("/api/settings/join_guard", headers=login(ADMIN))
    assert response.status_code == 503


# ---------------------------------------------------------- 发给 Telegram 的请求


class Wire:
    """记录 Telethon 实际发出的请求。"""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *replies: Any) -> None:
        self.wrapper = TelethonClientWarper(main.app)
        monkeypatch.setattr(self.wrapper, "_wait_until_online", AsyncMock())
        self.client = AsyncMock(side_effect=list(replies))
        self.client.get_input_entity = AsyncMock(side_effect=lambda value: value)
        monkeypatch.setattr(self.wrapper, "client", self.client)

    @property
    def requests(self) -> list[Any]:
        return [call.args[0] for call in self.client.await_args_list]


async def test_join_queries_are_answered_through_telegram(
    monkeypatch: pytest.MonkeyPatch,
):
    wire = Wire(monkeypatch, True, True, True, True)
    await wire.wrapper.show_join_page(QUERY, PAGE_URL)
    await wire.wrapper.leave_join_request_to_admins(QUERY)
    for approved in (True, False):
        assert await wire.wrapper.answer_join_request(
            MEMBER, approved=approved, query_id=QUERY
        )
    assert all(
        isinstance(request, SetJoinChatResultsRequest) and request.query_id == QUERY
        for request in wire.requests
    )
    page, queued, approval, refusal = [request.result for request in wire.requests]
    assert isinstance(page, t.JoinChatBotResultWebView) and page.url == PAGE_URL
    assert isinstance(queued, t.JoinChatBotResultQueued)
    assert isinstance(approval, t.JoinChatBotResultApproved)
    assert isinstance(refusal, t.JoinChatBotResultDeclined)


@pytest.mark.parametrize("reply", [errors.BadRequestError(None, "QUERY"), False])
async def test_expired_query_falls_back_to_the_request(
    monkeypatch: pytest.MonkeyPatch, reply: Any
):
    wire = Wire(monkeypatch, reply, None)
    assert await wire.wrapper.answer_join_request(MEMBER, approved=True, query_id=QUERY)
    fallback = wire.requests[1]
    assert isinstance(fallback, HideChatJoinRequestRequest) and fallback.approved


async def test_temporary_failure_is_not_mistaken_for_an_expired_query(
    monkeypatch: pytest.MonkeyPatch,
):
    wire = Wire(monkeypatch, errors.FloodWaitError(None, capture=30))
    with pytest.raises(errors.FloodWaitError):
        await wire.wrapper.answer_join_request(MEMBER, approved=True, query_id=QUERY)
    assert len(wire.requests) == 1


@pytest.mark.parametrize(
    ("allowed", "guard_id", "expected"),
    [(True, 777, (True, True)), (None, None, (False, False)), (True, 5, (True, False))],
)
async def test_guard_state_is_read_from_telegram(
    monkeypatch: pytest.MonkeyPatch, allowed: Any, guard_id: Any, expected: Any
):
    full = SimpleNamespace(full_chat=SimpleNamespace(guard_bot_id=guard_id))
    wire = Wire(monkeypatch, full)
    me = t.User(777, bot=True, bot_guard=allowed)
    wire.client.get_me = AsyncMock(return_value=me)
    assert await wire.wrapper.get_join_guard() == expected
