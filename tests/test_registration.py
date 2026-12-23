"""账号注册与外部验证码。"""

import asyncio
import json
from urllib.parse import unquote

import httpx2
import pytest
from sqlalchemy import select

from core.database import async_session
from models.orm import ServerInstance, UsedVerification
from services.accounts import external_verification
from tests.support import MEDIA_KINDS, NORMAL_LIBRARY, NSFW_LIBRARY, AppEnv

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
