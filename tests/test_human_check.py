"""真人验证：入群与抢注册名额时核验 Turnstile 令牌，并可以请管理员代为批准。"""

import functools
import json
import re
import time
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs

import httpx2
import pytest
from telethon import events

from bot.membership import join_review_handler
from clients import turnstile_client
from clients.turnstile_client import verify_turnstile
from core.database import async_session
from core.time_utils import utc_now
from models.orm import RegistrationMode
from repositories import settings_schema as schema
from repositories.config_repo import ConfigRepository
from repositories.verification_repo import VerificationRepository
from services import human_check, verification_service
from services.captcha import draw_captcha, pick_answer
from services.verification_service import (
    VerificationService,
    kick_unverified_user,
    recover_verifications,
)
from tests.deployment import Deployment
from tests.support import AppEnv, login
from tests.test_join_notice import PAGE_URL, page_button, save_notice, visit, wait
from tests.test_join_requests import GatedGroup, apply, failures, group, is_pending
from tests.test_verification import (
    ADMIN,
    GROUP,
    MEMBER,
    click,
    join,
    leave,
    open_bot,
)

__all__ = ["group"]

SITE, SECRET = "0x4AAAAsite", "0x4AAAAsecret"
URL = "/api/settings/system/human_check"


@pytest.fixture(autouse=True)
def forget_requests() -> None:
    verification_service._helped_at.clear()


@pytest.fixture
def verify(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Cloudflare 的核验结果：返回错误代码，空列表表示通过。"""
    fake = AsyncMock(return_value=[])
    monkeypatch.setattr(human_check, "verify_turnstile", fake)
    return fake


async def set_keys(site_key: str = SITE, secret_key: str = SECRET) -> None:
    async with async_session() as session:
        await ConfigRepository(session).save_group(
            schema.HUMAN_CHECK,
            {"turnstile_site_key": site_key, "turnstile_secret_key": secret_key},
        )


async def review(
    env: AppEnv, action: str, user_id: int = MEMBER, *, prompt_id: int = 0, by=ADMIN
) -> Any:
    """管理员点击通知或群内验证提示上的按钮。"""
    event = MagicMock(spec=events.CallbackQuery.Event, sender_id=by)
    event.pattern_match = re.match(
        rb"^join_(pass|deny|ban)_(\d+)$", f"join_{action}_{user_id}".encode()
    )
    event.chat_id = GROUP if prompt_id else ADMIN
    event.message_id = prompt_id or 7
    event.answer, event.edit = AsyncMock(), AsyncMock()
    event.get_message = AsyncMock(
        return_value=SimpleNamespace(message="求助", entities=[])
    )
    await join_review_handler(env.app, event)
    return event


def popup(event: Any) -> str:
    return event.answer.await_args.args[0]


# -------------------------------------------------------------------- 申请入群


async def test_applicant_is_admitted_after_the_check(
    env: AppEnv, group: GatedGroup, api: Any, verify: AsyncMock
):
    await set_keys()
    await apply(env)
    page = await visit(api)
    assert (page["step"], page["captcha"]) == ("captcha", None)
    assert page["human_check"] == {"site_key": SITE}

    verify.return_value = ["timeout-or-duplicate"]
    result = await visit(api, "human_check", token="old")
    assert not result["success"] and "请重新验证" in result["message"]
    # 令牌过期不算答错，重新验证即可
    assert await is_pending() and await failures() == 0 and not group.inside

    verify.return_value = []
    result = await visit(api, "human_check", token="good")
    assert result == {"success": True, "message": "验证成功！已批准您加入群组。"}
    assert group.inside == {MEMBER}
    verify.assert_awaited_with(SECRET, "good")
    assert not (await visit(api, "human_check", token="good"))["success"]


async def test_the_check_cannot_be_replaced_by_guessing(
    env: AppEnv, group: GatedGroup, api: Any, verify: AsyncMock
):
    await set_keys()
    await apply(env)
    [message_id] = group.chats[MEMBER]
    for answer in ("1", "20"):
        result = await visit(api, "captcha", answer=answer)
        assert not result["success"] and "在小程序中完成验证" in result["message"]
        await click(env, answer, message_id)
        assert "在小程序中完成验证" in list(group.chats[MEMBER].values())[-1]
    assert not (await visit(api, "human_check", token=""))["success"]
    assert await is_pending() and await failures() == 0 and not group.inside
    verify.assert_not_awaited()


async def test_notice_comes_before_the_check(
    env: AppEnv, group: GatedGroup, api: Any, verify: AsyncMock
):
    await set_keys()
    await save_notice(api)
    await apply(env)
    assert (await visit(api))["human_check"] is None
    for step in ("human_check", "help"):
        result = await visit(api, step, token="good")
        assert not result["success"] and "请先阅读入群须知" in result["message"]
    verify.assert_not_awaited()
    assert not env.notified("VerificationHelpPayload")

    await wait(15)
    page = await visit(api, "notice", answer="小程序")
    assert page["human_check"] == {"site_key": SITE}
    assert (await visit(api, "human_check", token="good"))["success"]


async def test_private_message_opens_the_page(
    env: AppEnv, group: GatedGroup, monkeypatch: pytest.MonkeyPatch
):
    await set_keys()
    sent: list[dict[str, Any]] = []
    send = group.send_message

    async def record(chat_id: int, text: str, **kwargs: Any) -> Any:
        sent.append(kwargs)
        return await send(chat_id, text, **kwargs)

    monkeypatch.setattr(group, "send_message", record)
    await apply(env)
    assert [page_button(kwargs) for kwargs in sent] == [PAGE_URL]
    [text] = group.chats[MEMBER].values()
    assert "完成真人验证" in text and "须知" not in text and "图中" not in text


@pytest.mark.parametrize("is_muted", [True, False])
async def test_member_can_speak_after_the_check(
    env: AppEnv, group: GatedGroup, api: Any, verify: AsyncMock, is_muted: bool
):
    await set_keys()
    group.inside.add(MEMBER)
    assert await join(env)
    await open_bot(env)
    assert MEMBER in group.muted_by
    if is_muted:
        async with async_session() as session:
            await VerificationService.mute_member(session, group, MEMBER)  # type: ignore[arg-type]
    result = await visit(api, "human_check", token="good")
    assert result["success"] is not is_muted
    assert (MEMBER in group.muted_by) is is_muted
    assert not await is_pending()


@pytest.mark.parametrize(
    ("problem", "message"),
    [
        (httpx2.ConnectError("offline"), "暂时无法核验"),
        (["invalid-input-secret"], "设置有误，请联系管理员"),
    ],
)
async def test_problems_do_not_end_the_verification(
    env: AppEnv,
    group: GatedGroup,
    api: Any,
    verify: AsyncMock,
    problem: Any,
    message: str,
):
    await set_keys()
    await apply(env)
    verify.side_effect = problem if isinstance(problem, Exception) else None
    verify.return_value = problem
    result = await visit(api, "human_check", token="good")
    assert not result["success"] and message in result["message"]
    assert await is_pending() and await failures() == 0


async def test_switching_back_to_the_image(
    env: AppEnv, group: GatedGroup, api: Any, verify: AsyncMock
):
    await set_keys()
    await apply(env)
    await set_keys("", "")
    result = await visit(api, "human_check", token="good")
    assert not result["success"] and "验证方式已更换" in result["message"]
    verify.assert_not_awaited()
    page = await visit(api)
    assert page["human_check"] is None and len(page["captcha"]["options"]) == 9


async def test_only_the_visitor_can_submit(env: AppEnv, group: GatedGroup, api: Any):
    await set_keys()
    await apply(env)
    for step in ("human_check", "help"):
        forged = {"X-Telegram-Init-Data": "user=%7B%22id%22%3A9%7D&hash=0"}
        url = f"/api/miniapp/join/{step}"
        response = await api.post(url, json={"token": "x"}, headers=forged)
        assert response.status_code == 401
        assert not (await visit(api, step, user_id=55, token="x"))["success"]
    body = {"token": "x" * 2049}
    url = "/api/miniapp/join/human_check"
    assert (await api.post(url, json=body, headers=login(MEMBER))).status_code == 422
    assert await is_pending()


# ------------------------------------------------------------------ 请管理员批准


async def test_admin_can_approve_someone_who_is_stuck(
    env: AppEnv, group: GatedGroup, api: Any
):
    await set_keys()
    await apply(env)
    for message in ("已通知管理员", "已经通知过管理员"):
        result = await visit(api, "help")
        assert result["success"] and message in result["message"]
    [notice] = env.notified("VerificationHelpPayload")
    assert (notice.payload.user_id, notice.payload.is_join_request) == (MEMBER, True)
    [row] = notice.payload.buttons
    assert [button.type.data.decode() for button in row] == [
        f"join_{action}_{MEMBER}" for action in ("pass", "deny", "ban")
    ]
    assert (await visit(api))["is_help_requested"]
    # 等待处理期间不按原来的时限移出
    due = env.scheduler.jobs[f"kick_{MEMBER}"] - utc_now()
    assert timedelta(hours=23) < due <= timedelta(hours=24)

    stranger = await review(env, "pass", by=55)
    assert "没有权限" in popup(stranger) and not group.inside

    event = await review(env, "pass")
    assert popup(event) == f"已让 user{MEMBER} 批准入群。"
    assert group.inside == {MEMBER} and not await is_pending()
    assert f"user{ADMIN}: 已让 user{MEMBER} 批准入群。" in event.edit.await_args.args[0]
    assert event.edit.await_args.kwargs["buttons"] is None
    assert group.left_in(MEMBER) == ["管理员已让您通过验证。已批准您加入群组。"]
    assert "已结束" in popup(await review(env, "pass"))


@pytest.mark.parametrize("action", ["deny", "ban"])
async def test_admin_can_refuse(env: AppEnv, group: GatedGroup, api: Any, action: str):
    await apply(env)
    await visit(api, "help")
    event = await review(env, action)
    event.edit.assert_awaited_once()
    assert not await is_pending() and not group.inside and not group.requests
    assert group.banned == ({MEMBER} if action == "ban" else set())


async def test_failed_approval_keeps_the_buttons(
    env: AppEnv, group: GatedGroup, api: Any
):
    await apply(env)
    await visit(api, "help")
    group.request_error = ConnectionError()
    event = await review(env, "pass")
    assert "没能让" in popup(event)
    event.edit.assert_not_awaited()
    assert await is_pending()
    assert (await visit(api))["is_help_requested"]
    group.request_error = None
    assert "批准入群" in popup(await review(env, "pass"))


async def test_waiting_for_an_admin_is_not_a_failure(
    env: AppEnv, group: GatedGroup, api: Any
):
    await apply(env)
    await visit(api)
    await visit(api, "help")
    assert await kick_unverified_user(MEMBER)
    assert await failures() == 0
    assert "管理员没有及时处理" in group.left_in(MEMBER)[0]


async def test_wrong_answer_still_counts_while_waiting(
    env: AppEnv, group: GatedGroup, api: Any
):
    await apply(env)
    await visit(api, "help")
    assert not (await visit(api, "captcha", answer="99999"))["success"]
    assert await failures() == 1 and not await is_pending()


async def test_scripts_cannot_flood_admins(env: AppEnv, group: GatedGroup, api: Any):
    """反复退出再申请，或用很多账号求助，都不会让管理员收到大量私聊。"""
    group.inside.add(MEMBER)
    await join(env)
    await open_bot(env)
    assert (await visit(api, "help"))["success"]
    await leave(env)
    await join(env)
    await open_bot(env)
    result = await visit(api, "help")
    assert not result["success"] and "直接联系群组管理员" in result["message"]
    assert len(env.notified("VerificationHelpPayload")) == 1

    for user_id in range(200, 212):
        await apply(env, user_id)
        await visit(api, "help", user_id=user_id)
    assert len(env.notified("VerificationHelpPayload")) == 11


async def test_undelivered_request_can_be_sent_again(
    env: AppEnv, group: GatedGroup, api: Any, monkeypatch: pytest.MonkeyPatch
):
    await apply(env)
    due = env.scheduler.jobs[f"kick_{MEMBER}"]
    with monkeypatch.context() as patch:
        broken = AsyncMock(return_value=False)
        patch.setattr(verification_service, "emit_notification_safely", broken)
        result = await visit(api, "help")
    assert not result["success"] and "直接联系群组管理员" in result["message"]
    assert not (await visit(api))["is_help_requested"]
    assert env.scheduler.jobs[f"kick_{MEMBER}"] == due
    assert (await visit(api, "help"))["success"]


async def test_restart_keeps_waiting_for_the_admin(
    env: AppEnv, group: GatedGroup, api: Any
):
    await apply(env)
    await visit(api, "help")
    env.scheduler.jobs.clear()
    await recover_verifications(env.app)
    due = env.scheduler.jobs[f"kick_{MEMBER}"] - utc_now()
    assert due > timedelta(hours=23)


@pytest.mark.parametrize("is_muted", [True, False])
async def test_prompt_in_the_group_can_approve(
    env: AppEnv, group: GatedGroup, is_muted: bool
):
    group.inside.add(MEMBER)
    await join(env)
    prompt_id = max(group.chats[GROUP])
    if is_muted:
        async with async_session() as session:
            await VerificationService.mute_member(session, group, MEMBER)  # type: ignore[arg-type]
    event = await review(env, "pass", prompt_id=prompt_id)
    event.edit.assert_not_awaited()
    # 其他管理员的禁言不会被顺带解除
    assert ("没有解除禁言" in popup(event)) is is_muted
    assert (MEMBER in group.muted_by) is is_muted
    assert not await is_pending()
    assert not [text for text in group.chats[GROUP].values() if "点击按钮" in text]


async def test_finished_prompt_removes_itself(env: AppEnv, group: GatedGroup):
    prompt_id = group.post(GROUP, "旧提示").id
    assert "已结束" in popup(await review(env, "pass", prompt_id=prompt_id))
    assert group.chats[GROUP] == {}


# ------------------------------------------------------------------ 抢注册名额


@pytest.mark.parametrize(
    ("mode", "fields"),
    [
        ("open", {}),
        ("count", {"registration_count_limit": 1}),
        (
            "time",
            {"registration_time_limit": str(int(time.time()) + 86400)},
        ),
    ],
)
async def test_free_signup_requires_the_check(
    env: AppEnv, api: Any, verify: AsyncMock, mode: str, fields: dict[str, Any]
):
    await set_keys()
    server_id, media = await env.add_media_server(
        "emby", registration_mode=mode, **fields
    )
    await env.add_user(9)

    async def signup(**body: Any) -> Any:
        url = f"/api/miniapp/signup/{server_id}"
        body = {"media_name": "nine"} | body
        return (await api.post(url, json=body, headers=login(9))).json()

    assert "请先完成真人验证" in (await signup())["message"]
    verify.return_value = ["invalid-input-response"]
    assert "请重新验证" in (await signup(human_check_token="bad"))["message"]
    assert not media.users

    verify.return_value = []
    # 用户名不可用时不浪费这次验证
    verify.reset_mock()
    assert not (await signup(media_name="!", human_check_token="good"))["success"]
    verify.assert_not_awaited()
    result = await signup(human_check_token="good")
    assert result["success"], result
    assert len(media.users) == 1
    verify.assert_awaited_once_with(SECRET, "good")


async def test_who_needs_the_check(env: AppEnv, api: Any, verify: AsyncMock):
    await env.add_user(9, score=1000)
    for mode in RegistrationMode:
        await env.add_media_server("emby", name=mode.value, registration_mode=mode)

    async def site_keys() -> dict[str, str]:
        info = (await api.get("/api/miniapp/me", headers=login(9))).json()
        servers = info["available_servers"]
        return {s["registration_mode"]: s["human_check_site_key"] for s in servers}

    assert set((await site_keys()).values()) == {""}
    await set_keys()
    shown = await site_keys()
    assert {mode for mode, key in shown.items() if key} == {"open", "count", "time"}


@pytest.mark.parametrize("by_code", [True, False])
async def test_codes_and_points_need_no_check(
    env: AppEnv, verify: AsyncMock, by_code: bool
):
    """花积分或使用管理员发的注册码时，不需要能连上 Cloudflare。"""
    await set_keys()
    mode = "open" if by_code else "default"
    server_id, _ = await env.add_media_server("emby", registration_mode=mode)
    await env.add_user(9, score=10_000)
    result = await env.account_call("register", 9, "nine", server_id, by_code)
    assert result.success, result.message
    verify.assert_not_awaited()


# ------------------------------------------------------------------------ 设置


async def test_keys_are_only_saved_after_passing_once(
    env: AppEnv, api: Any, verify: AsyncMock
):
    await env.add_user(1, is_admin=True)

    async def save(site: str, secret: str, token: str = "good") -> Any:
        body = {
            "turnstile_site_key": site,
            "turnstile_secret_key": secret,
            "token": token,
        }
        return await api.post(URL, json=body, headers=login(1))

    for site, secret, token, message in (
        (SITE, "", "good", "请填写"),
        ("", SECRET, "good", "请填写"),
        (SITE, "密钥", "good", "中文"),
        (SITE, "0x4 AA", "good", "空格"),
        (SITE, "x" * 201, "good", "过长"),
        (SITE, SECRET, "", "请先完成一次"),
    ):
        response = await save(site, secret, token)
        assert response.status_code == 400 and message in response.json()["message"]
    verify.assert_not_awaited()
    for problem, message in (
        (["invalid-input-secret"], "Secret Key"),
        (["invalid-input-response"], "不是同一组"),
    ):
        verify.return_value = problem
        assert message in (await save(SITE, SECRET)).json()["message"]
    verify.side_effect = httpx2.ConnectError("offline")
    assert "无法连接 Cloudflare" in (await save(SITE, SECRET)).json()["message"]
    assert human_check.HumanCheck.load() is None

    verify.side_effect, verify.return_value = None, []
    assert (await save(f" {SITE} ", f"{SECRET}\n")).json()["success"]
    verify.assert_awaited_with(SECRET, "good")
    assert human_check.HumanCheck.load() == human_check.HumanCheck(SITE, SECRET)
    system = await api.get("/api/settings/system", headers=login(1))
    assert system.json()["turnstile_site_key"] == SITE
    assert SECRET not in system.text

    assert "已停用" in (await save("", "", "")).json()["message"]
    assert human_check.HumanCheck.load() is None


async def test_only_admins_can_change_the_keys(env: AppEnv, api: Any):
    await env.add_user(9)
    body = {"turnstile_site_key": "", "turnstile_secret_key": ""}
    assert (await api.post(URL, json=body, headers=login(9))).status_code == 403


def test_secret_is_encrypted_in_the_database():
    key = schema.HUMAN_CHECK["turnstile_secret_key"].key
    assert key in ConfigRepository.SECRET_KEYS


# ---------------------------------------------------------------- Cloudflare 接口


@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (200, {"success": True, "error-codes": []}, []),
        (200, {"success": False, "error-codes": ["timeout-or-duplicate"]}, None),
        # 密钥错误时返回 400，仍带有错误代码
        (400, {"success": False, "error-codes": ["invalid-input-secret"]}, None),
        (200, {"success": "true"}, ["unknown"]),
        (200, {}, ["unknown"]),
    ],
)
async def test_replies_are_understood(
    monkeypatch: pytest.MonkeyPatch, status: int, body: Any, expected: Any
):
    forms: list[dict[str, list[str]]] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        forms.append(parse_qs(request.content.decode()))
        if len(forms) == 1:
            raise httpx2.ReadTimeout("slow")
        return httpx2.Response(status, text=json.dumps(body))

    monkeypatch.setattr(
        turnstile_client.httpx2,
        "AsyncClient",
        functools.partial(httpx2.AsyncClient, transport=httpx2.MockTransport(handle)),
    )
    problems = await verify_turnstile(SECRET, "token")
    assert problems == (body["error-codes"] if expected is None else expected)
    # 没收到结果时以相同的编号重试，否则令牌会被当作已经用过
    assert forms[0] == forms[1] and forms[0]["idempotency_key"]
    assert (forms[0]["secret"], forms[0]["response"]) == ([SECRET], ["token"])


async def test_unreadable_reply_is_not_a_pass(monkeypatch: pytest.MonkeyPatch):
    for text in ("<html>", "[]", "true"):
        transport = httpx2.MockTransport(
            lambda _request, text=text: httpx2.Response(200, text=text)
        )
        client = functools.partial(httpx2.AsyncClient, transport=transport)
        with monkeypatch.context() as patch:
            patch.setattr(turnstile_client.httpx2, "AsyncClient", client)
            with pytest.raises(ValueError):
                await verify_turnstile(SECRET, "token")


# ------------------------------------------------------------------ 图片验证码


async def test_image_is_the_same_every_time(
    env: AppEnv, group: GatedGroup, api: Any, monkeypatch: pytest.MonkeyPatch
):
    """同一道题每次画得不一样的话，对照几张图片就能去掉干扰。"""
    await apply(env)
    first = (await visit(api))["captcha"]
    assert (await visit(api))["captcha"] == first
    monkeypatch.setattr(verification_service.settings, "telegram_bot_token", "x")
    async with async_session() as session:
        pending = await VerificationRepository(session).get(MEMBER)
        assert pending is not None
        _, image = await VerificationService(env.app, session).issue_captcha(pending)
    assert image.getvalue() not in first["image"].encode()


def test_every_answer_can_be_drawn():
    from random import Random

    answers = {pick_answer() for _ in range(3000)}
    assert min(answers) >= 1 and len(answers) > 50
    images = {draw_captcha(answer, Random(1)).getvalue() for answer in answers}
    assert len(images) == len(answers)


# ------------------------------------------------------------------ 升级与回退


def test_upgrade_and_downgrade(deployment: Deployment):
    deployment.alembic("upgrade", "b5d8f1a4c7e2")
    deployment.query(
        "INSERT INTO pending_verifications (id, captcha_answer, scheduler_job_id,"
        " is_join_request, is_notice_read)"
        " VALUES (9, '12', 'kick_9', :yes, :no)",
        yes=True,
        no=False,
    )
    deployment.alembic("upgrade", "head")
    columns = "id, captcha_answer, is_join_request"
    [row] = deployment.query(
        f"SELECT {columns}, is_help_requested FROM pending_verifications"
    )
    assert (row[0], row[1], bool(row[2]), bool(row[3])) == (9, "12", True, False)
    insert = (
        "INSERT INTO behavior_signs (user_id, kind, samples_json, updated_at)"
        " VALUES (7000000000, 'checkin_time', '[]', CURRENT_TIMESTAMP)"
    )
    deployment.query(insert)
    deployment.alembic("downgrade", "b5d8f1a4c7e2")
    [row] = deployment.query(f"SELECT {columns} FROM pending_verifications")
    assert (row[0], row[1], bool(row[2])) == (9, "12", True)
    deployment.alembic("upgrade", "head")
    assert not deployment.query("SELECT * FROM behavior_signs")
