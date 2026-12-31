"""账号注册与外部验证码。"""

import asyncio
import hashlib
import json
from typing import Any
from urllib.parse import unquote

import httpx2
import pytest
from sqlalchemy import select

from core.database import async_session
from models.orm import ServerInstance, UsedVerification
from services.accounts import external_verification, registration
from tests.support import MEDIA_KINDS, NORMAL_LIBRARY, NSFW_LIBRARY, AppEnv, login

QUERY_PREFIX = "https://example.com/verify?code="
PATH_PREFIX = "https://example.com/invite/"

# 都指向同一个验证码 ABC 的不同写法，全部不能再次使用
CODE_VARIANTS = [
    "abc", "ABC", " ABC ", "%41BC", "ABC&x=1", "ABC?x=1", "ABC#f", "ABC%20", "ABC+",
    "ABC%00", "ABC%E2%80%8B", "ABC%26x=1", ";ABC", "ABC;x", "ABC%3Bx", "/ABC", "ABC/",
    "ABC//", "ABC/.", "./ABC", "ＡＢＣ", "ABC%FF", "ABC%09", "ABC%0a",
    "https://example.com/verify?code=ABC",
    "HTTPS://EXAMPLE.COM/verify?code=ABC",
    "https://example.com/verify?code=ABC&u=2",
    "https://example.com/verify?code=ABC#z",
    "https://example.com/invite/ABC",
    "https://example.com/invite//ABC",
    "https://example.com/invite/ABC?z",
    "https://example.com/invite/./ABC",
]  # fmt: skip


class VerifySite:
    """宽松的外部验证网站：忽略大小写与多余参数，且从不作废用过的验证码。"""

    def __init__(self) -> None:
        self.requests = 0

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        self.requests += 1
        url = request.url
        code = url.params.get("code") or url.path.rstrip("/").rsplit("/", 1)[-1]
        code = code.strip().split(";")[0].lower()
        return httpx2.Response(200 if code in ("abc", "def", "张三") else 404)


@pytest.fixture
def site(monkeypatch: pytest.MonkeyPatch) -> VerifySite:
    fake = VerifySite()

    class Client(httpx2.AsyncClient):
        def __init__(self, **kwargs: object) -> None:
            super().__init__(transport=httpx2.MockTransport(fake.handle), **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(external_verification, "AsyncClient", Client)
    monkeypatch.setattr(
        external_verification.ExternalVerification,
        "_is_safe_url",
        staticmethod(lambda _url: True),
    )
    return fake


async def register(env: AppEnv, user_id: int, server_id: int, code: str):
    return await env.account_call(
        "register",
        user_id,
        f"u{user_id}",
        server_id,
        verification_input=code,
        emit_receipt=False,
    )


async def used_codes() -> list[tuple[int, int]]:
    async with async_session() as session:
        rows = (await session.execute(select(UsedVerification))).scalars()
        return sorted((row.server_id, row.user_id) for row in rows)


@pytest.mark.parametrize("kind", MEDIA_KINDS)
@pytest.mark.parametrize("nsfw", [True, False])
@pytest.mark.parametrize("use_template", [True, False])
async def test_register_applies_policy(
    env: AppEnv, kind: str, nsfw: bool, use_template: bool
):
    """新账号可用、不是管理员，且只能看到允许的媒体库。"""
    template = {"enabled": True, "enable_content_downloading": False, "is_hidden": True}
    server_id, media = await env.add_media_server(
        kind,
        registration_mode="open",
        nsfw_enabled=nsfw,
        nsfw_library_ids=NSFW_LIBRARY,
        default_user_policy=json.dumps(template) if use_template else None,
    )
    await env.add_user(9)

    result = await env.account_call("register", 9, "nine", server_id)

    assert result.success, result.message
    (user,) = media.users.values()
    policy = user["Policy"]
    assert not policy["IsDisabled"]
    assert not policy["IsAdministrator"]
    assert policy["AuthenticationProviderId"] == "auth"
    assert policy["EnableAllFolders"] is nsfw
    if not nsfw:
        folders = [folder.replace("-", "") for folder in policy["EnabledFolders"]]
        assert folders == [NORMAL_LIBRARY]
    assert (policy.get("EnableContentDownloading") is False) == use_template


@pytest.mark.parametrize("prefix", [QUERY_PREFIX, PATH_PREFIX])
async def test_code_variants_cannot_be_reused(
    env: AppEnv, site: VerifySite, prefix: str
):
    server_id, media = await env.add_media_server(
        "emby", registration_mode="external", registration_external_url=prefix
    )
    await env.add_user(*range(1, 60))
    assert (await register(env, 1, server_id, "ABC")).success

    for user_id, variant in enumerate(CODE_VARIANTS, start=2):
        result = await register(env, user_id, server_id, variant)
        assert not result.success, variant
    assert len(media.users) == 1
    assert await used_codes() == [(server_id, 1)]

    assert (await register(env, 50, server_id, "DEF")).success
    assert (await register(env, 51, server_id, "张三")).success
    encoded = unquote("%E5%BC%A0%E4%B8%89")
    assert not (await register(env, 52, server_id, encoded)).success
    assert "404" in (await register(env, 53, server_id, "nope")).message
    # 用户主页的其他格式与子页面仍是同一个人
    for variant in ("abc.json", "abc/summary", "abc.rss"):
        assert not (await register(env, 55, server_id, variant)).success
    assert "需要验证" in (await register(env, 54, server_id, "")).message
    assert len(await used_codes()) == 3


async def test_concurrent_registration_uses_code_once(env: AppEnv, site: VerifySite):
    server_id, media = await env.add_media_server(
        "emby", registration_mode="external", registration_external_url=QUERY_PREFIX
    )
    media.delay = 0.01
    await env.add_user(*range(1, 31))

    results = await asyncio.gather(
        *(register(env, user_id, server_id, "ABC") for user_id in range(1, 31))
    )

    assert sum(result.success for result in results) == 1
    assert len(media.users) == 1
    assert len(await used_codes()) == 1


async def test_code_is_returned_when_registration_fails(env: AppEnv, site: VerifySite):
    server_id, media = await env.add_media_server(
        "emby", registration_mode="external", registration_external_url=QUERY_PREFIX
    )
    await env.add_user(1, 2)

    media.fail_policy = True
    assert not (await register(env, 1, server_id, "ABC")).success
    assert not media.users
    media.fail_policy, media.down = False, True
    assert not (await register(env, 1, server_id, "ABC")).success
    assert await used_codes() == []

    media.down = False
    assert (await register(env, 2, server_id, "ABC")).success
    requests = site.requests
    assert "已经在" in (await register(env, 2, server_id, "DEF")).message
    assert site.requests == requests, "已有账号时不应消耗新的验证码"


@pytest.mark.parametrize(
    ("prefix", "saved"),
    [
        (QUERY_PREFIX, "example.com/verify?code=abc"),
        (PATH_PREFIX, "example.com/invite/abc?"),
        ("https://example.com/verify.php?code=", "example.com/verify.php?code=abc"),
        ("https://example.com/v/007?code=", "example.com/v/007?code=abc"),
    ],
)
async def test_codes_used_before_upgrade_stay_used(
    env: AppEnv, site: VerifySite, prefix: str, saved: str
):
    """已保存的指纹由旧版本计算，升级后不能失效。"""
    server_id, _ = await env.add_media_server(
        "emby", registration_mode="external", registration_external_url=prefix
    )
    await env.add_user(1, 2)
    async with async_session() as session:
        fingerprint = hashlib.sha256(saved.encode()).hexdigest()
        session.add(
            UsedVerification(
                server_id=server_id, verification_hash=fingerprint, user_id=1
            )
        )
        await session.commit()
    result = await register(env, 2, server_id, "ABC")
    assert not result.success and "已被使用" in result.message
    assert (await register(env, 2, server_id, "DEF")).success


async def test_codes_used_before_upgrade_with_suffix(env: AppEnv, site: VerifySite):
    """旧版本把 ABC.json 与 ABC 当作两个验证码，分别保存。"""
    server_id, _ = await env.add_media_server(
        "emby", registration_mode="external", registration_external_url=PATH_PREFIX
    )
    await env.add_user(1, 2)
    async with async_session() as session:
        fingerprint = hashlib.sha256(b"example.com/invite/abc.json?").hexdigest()
        session.add(
            UsedVerification(
                server_id=server_id, verification_hash=fingerprint, user_id=1
            )
        )
        await session.commit()
    result = await register(env, 2, server_id, "ABC.json")
    assert not result.success and "已被使用" in result.message


async def test_numeric_codes_ignore_leading_zeros():
    hash_of = external_verification.ExternalVerification._hash_verification_url
    for prefix in (QUERY_PREFIX, PATH_PREFIX):
        assert hash_of(f"{prefix}0123") == hash_of(f"{prefix}123")
        assert hash_of(f"{prefix}0") != hash_of(f"{prefix}00a")
        assert hash_of(f"{prefix}john.doe") != hash_of(f"{prefix}john")


@pytest.mark.parametrize("kind", MEDIA_KINDS)
@pytest.mark.parametrize("cleanup_fails", [False, True])
async def test_unconfirmed_account_is_not_left_behind(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch, kind: str, cleanup_fails: bool
):
    """创建请求超时但服务器实际已建好账号时，必须删除或停用，不能留下可用的账号。"""
    monkeypatch.setattr(registration, "_CREATED_LOOKUP_INTERVAL_SECONDS", 0)
    server_id, media = await env.add_media_server(kind, registration_mode="open")
    await env.add_user(9)
    media.lost_replies = {"/Users/New"}
    if cleanup_fails:

        async def refuse(*_args: object) -> None:
            raise httpx2.ReadTimeout("no reply")

        monkeypatch.setattr(
            env.app.state.media_clients[server_id], "delete_user", refuse
        )

    result = await env.account_call("register", 9, "nine", server_id)

    assert not result.success
    assert await env.find_account(9, server_id) is None
    if cleanup_fails:
        (user,) = media.users.values()
        assert user["Policy"]["IsDisabled"]
        assert "联系管理员核对" in result.message
        return
    assert not media.users
    media.lost_replies = set()
    assert (await env.account_call("register", 9, "nine", server_id)).success


@pytest.mark.parametrize("kind", MEDIA_KINDS)
async def test_simultaneous_registrations_keep_the_account(env: AppEnv, kind: str):
    """同时点击注册与兑换注册码时，后一次失败不能删除前一次建好的账号。"""
    server_id, media = await env.add_media_server(kind, registration_mode="open")
    media.delay = 0.01
    await env.add_user(9)
    results = await asyncio.gather(
        env.account_call("register", 9, "nine", server_id),
        env.account_call("register", 9, "nine", server_id, True),
    )
    assert sorted(result.success for result in results) == [False, True]
    assert any("已经在" in result.message for result in results)
    account = await env.find_account(9, server_id)
    assert account is not None and media.has_user(account.media_id)


async def test_account_without_password_is_not_left_behind(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    """账号已建好但设置密码被拒绝，且当场清理失败时，之后仍要删除。"""
    server_id, media = await env.add_media_server("emby", registration_mode="open")
    await env.add_user(9)
    client = env.app.state.media_clients[server_id]
    original, failures = client.delete_user, [httpx2.ReadTimeout("no reply")]

    async def refuse_password(media_id: str) -> str:
        request = httpx2.Request("POST", f"http://media.test/Users/{media_id}/Password")
        response = httpx2.Response(403, request=request)
        raise httpx2.HTTPStatusError("denied", request=request, response=response)

    async def delete(media_id: str) -> object:
        if failures:
            raise failures.pop()
        return await original(media_id)

    monkeypatch.setattr(client, "post_password", refuse_password)
    monkeypatch.setattr(client, "delete_user", delete)
    assert not (await env.account_call("register", 9, "nine", server_id)).success
    assert not failures and not media.users


async def test_account_created_by_someone_else_is_left_alone(
    env: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    """检查用户名之后、创建之前，媒体服务器管理员手动建了同名账号。"""
    server_id, media = await env.add_media_server("emby", registration_mode="open")
    await env.add_user(9)
    client = env.app.state.media_clients[server_id]
    original = client.create

    async def create(name: str) -> object:
        media.add_user("Nine")
        return await original(name)

    monkeypatch.setattr(client, "create", create)
    assert not (await env.account_call("register", 9, "nine", server_id)).success
    (user,) = media.users.values()
    assert not user["Policy"]["IsDisabled"]


async def test_existing_media_account_is_left_alone(env: AppEnv):
    """用户名与服务器上已有的账号相同时拒绝注册，退还积分，且不能动那个账号。"""
    server_id, media = await env.add_media_server("emby", registration_mode="count")
    async with async_session() as session:
        server = await session.get(ServerInstance, server_id)
        assert server is not None
        server.registration_count_limit = 1
        await session.commit()
    media_id = media.add_user("Nine")
    media.lost_replies = {"/Users/New"}
    await env.add_user(9)

    result = await env.account_call("register", 9, "nine", server_id)

    assert result.message == "用户名 nine 已被使用，请换一个。"
    assert media.can_login(media_id)
    async with async_session() as session:
        server = await session.get(ServerInstance, server_id)
        assert server is not None and server.registration_count_limit == 1


async def test_codes_are_scoped_to_server_and_site(env: AppEnv, site: VerifySite):
    first, _ = await env.add_media_server(
        "emby",
        registration_mode="external",
        registration_external_url=f"{QUERY_PREFIX}|https://other.org/v?code=",
    )
    second, _ = await env.add_media_server(
        "jellyfin", registration_mode="external", registration_external_url=QUERY_PREFIX
    )
    await env.add_user(1, 2, 3)

    assert (await register(env, 1, first, "ABC")).success
    assert (await register(env, 1, second, "ABC")).success
    assert (await register(env, 2, first, "https://other.org/v?code=ABC")).success
    assert not (await register(env, 3, second, "ABC")).success

    async with async_session() as session:
        await session.delete(await session.get(ServerInstance, second))
        await session.commit()
    assert await used_codes() == [(first, 1), (first, 2)]


async def test_other_modes_ignore_external_site(env: AppEnv, site: VerifySite):
    await env.add_user(1, 2, 3)
    opened, _ = await env.add_media_server("emby", registration_mode="open")
    closed, _ = await env.add_media_server("emby", registration_mode="close")
    external, _ = await env.add_media_server(
        "emby", registration_mode="external", registration_external_url=QUERY_PREFIX
    )

    assert (await register(env, 1, opened, "anything")).success
    assert not (await register(env, 1, closed, "ABC")).success
    with_code = await env.account_call(
        "register", 2, "u2", external, True, emit_receipt=False
    )
    assert with_code.success
    assert site.requests == 0
    assert await used_codes() == []


async def test_custom_verification_expression(env: AppEnv, site: VerifySite):
    server_id, _ = await env.add_media_server(
        "emby",
        registration_mode="external",
        registration_external_url=QUERY_PREFIX,
        registration_external_parser="response.status_code == 200",
    )
    await env.add_user(1, 2)
    assert (await register(env, 1, server_id, "ABC")).success
    assert not (await register(env, 2, server_id, "ABC")).success


@pytest.mark.parametrize(
    ("kind", "right", "wrong"),
    [("emby", "Emby", "Jellyfin"), ("jellyfin", "Jellyfin", "Emby")],
)
async def test_login_messages_say_which_player_type_to_pick(
    env: AppEnv, kind: str, right: str, wrong: str
):
    """名称和域名都看不出类型时，用户在第三方播放器中很容易选错。"""
    server_id, _ = await env.add_media_server(
        kind,
        name="影音站",
        url="https://media.example.com",
        registration_mode="open",
    )
    await env.add_user(9)

    registered = await env.account_call("register", 9, "nine", server_id)
    reset = await env.account_call("forget_password", 9, server_id)

    for result in (registered, reset):
        assert result.success, result.message
        assert f"类型: **{right}**" in result.message
        assert f"请选 **{right}**，不要选 {wrong}" in result.message
        for line in (
            "服务器: `影音站`",
            "地址: `https://media.example.com`",
            "用户名: `nine`",
        ):
            assert line in result.message
        assert "\n    " not in result.message, "模板缩进不应出现在消息中"


async def test_one_member_cannot_use_up_the_quota(env: AppEnv, api: httpx2.AsyncClient):
    """每次开放注册，每人只能占用一个名额；重新开放后可以再次注册。"""
    server_id, media = await env.add_media_server(
        "emby", registration_mode="count", registration_count_limit=2
    )
    await env.add_user(1, 2, 9)

    async def signup(user_id: int) -> str:
        result = await env.account_call("register", user_id, f"n{user_id}", server_id)
        return "ok" if result.success else result.message

    assert await signup(9) == "ok"
    assert (await env.account_call("delete_account", 9, server_id)).success
    assert await signup(9) == "本次开放注册，您已经用过一个名额。"

    # 创建失败时名额与资格都要退还
    media.down = True
    assert await signup(1) != "ok"
    media.down = False
    media.fail_policy = True
    assert await signup(1) != "ok"
    media.fail_policy = False
    assert await signup(1) == "ok"
    assert await signup(2) in {
        "该服务器注册名额已满。",
        "该服务器当前未开放注册。",
    } or (await env.find_account(2, server_id) is None)

    async def save(**fields: Any) -> None:
        response = await api.patch(
            f"/api/settings/servers/{server_id}", json=fields, headers=login(1)
        )
        assert response.json()["success"], response.text

    await save(registration_mode="count", registration_count_limit=1)
    assert await signup(9) == "ok"
    assert (await env.account_call("delete_account", 9, server_id)).success
    await save(registration_count_limit=0)
    assert await signup(9) != "ok"
    await save(registration_mode="count", registration_count_limit=5)
    assert await signup(9) == "ok"
