"""测试环境：在导入应用之前隔离全部配置，并提供公用夹具。

SQLite 始终测试；设置 ``TEST_POSTGRES_URL``（``postgresql+psycopg://`` 开头，
账号需要有建库权限）后同时测试 PostgreSQL。
"""

import os
import sys
import tempfile
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from core.config import Settings

_RUNTIME_DIR = tempfile.TemporaryDirectory(prefix="tellymeta-tests-")

_TEST_SETTINGS = {
    "log_level": "WARNING",
    "data_dir": f"{_RUNTIME_DIR.name}/data",
    "log_dir": f"{_RUNTIME_DIR.name}/logs",
    "telegram_api_id": "1",
    "telegram_api_hash": "test-hash",
    "telegram_bot_token": "123:test-token",
    "telegram_bot_name": "@test_bot",
    "telegram_chat_id": "-1001",
    "telegram_webapp_url": "https://bot.example.test",
}


def _isolate_settings() -> None:
    """用测试值覆盖全部配置项，避免读到开发者本机 ``.env`` 中的真实数据库与凭据。"""
    for key in [key for key in os.environ if key.lower() in Settings.model_fields]:
        del os.environ[key]
    for name, field in Settings.model_fields.items():
        os.environ[name.upper()] = _TEST_SETTINGS.get(name, str(field.default))


# 应用在导入时就会读取配置并创建数据库引擎，因此必须先隔离配置再导入
_isolate_settings()

import httpx2  # noqa: E402
from sqlalchemy import create_engine, make_url, text  # noqa: E402

import main  # noqa: E402
from bot import membership, moderation  # noqa: E402
from core import media_utils  # noqa: E402
from core.database import async_engine, async_session  # noqa: E402
from repositories.config_repo import ConfigRepository  # noqa: E402
from services import notification_service, verification_service  # noqa: E402
from services.giveaways import common  # noqa: E402
from services.notification_renderer import NotificationRenderer  # noqa: E402
from services.notification_service import NotificationService  # noqa: E402
from tests.deployment import Deployment  # noqa: E402
from tests.games import save_points_only  # noqa: E402
from tests.giveaways import ADMIN, MEMBERS, SENDER, Dms  # noqa: E402
from tests.support import AppEnv, SentNotification, open_app_env  # noqa: E402


@pytest.fixture(autouse=True)
def _reset_shared_state() -> Iterator[None]:
    """还原进程级共享状态，避免用例之间相互影响。"""
    cache = dict(ConfigRepository.cache)
    app_state = main.app.state
    yield
    ConfigRepository.cache.clear()
    media_utils._ACCOUNT_LOCKS.clear()  # 锁绑定在上一个用例的事件循环上
    membership._handled_notices.clear()
    moderation._handled.clear()
    moderation._notice_until.clear()
    verification_service._recently_admitted.clear()
    ConfigRepository.cache.update(cache)
    main.app.state = app_state
    async_session.configure(bind=async_engine)


@pytest.fixture
async def live_env(tmp_path: Path) -> AsyncIterator[AppEnv]:
    """独立数据库与模拟外部服务的应用环境，通知会真实走完投递流程。"""
    async with open_app_env(tmp_path) as env:
        yield env


@pytest.fixture
async def env(live_env: AppEnv, monkeypatch: pytest.MonkeyPatch) -> AppEnv:
    """与 ``live_env`` 相同，但只记录通知内容而不投递；仍会渲染一次，确保模板可用。"""
    original = notification_service.emit_notification_safely

    async def capture(_app: Any, payload: Any, **kwargs: Any) -> bool:
        NotificationRenderer.render(payload)
        user_id = kwargs.get("user_id")
        live_env.notifications.append(SentNotification(payload, user_id))
        return True

    for module in list(sys.modules.values()):
        if getattr(module, "emit_notification_safely", None) is original:
            monkeypatch.setattr(module, "emit_notification_safely", capture)
    return live_env


@pytest.fixture
async def api(live_env: AppEnv) -> AsyncIterator[httpx2.AsyncClient]:
    """指向完整应用的 HTTP 客户端，与 ``env``、``live_env`` 共用数据库。"""
    main.app.state = live_env.app.state
    transport = httpx2.ASGITransport(app=main.app)
    async with httpx2.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


POSTGRES_URL = os.environ.get("TEST_POSTGRES_URL", "")


@pytest.fixture
def sqlite(tmp_path: Path) -> Deployment:
    return Deployment(tmp_path)


@pytest.fixture(
    params=[
        "sqlite",
        pytest.param(
            "postgresql",
            marks=pytest.mark.skipif(
                not POSTGRES_URL, reason="未设置 TEST_POSTGRES_URL"
            ),
        ),
    ]
)
def new_deployment(
    request: pytest.FixtureRequest, tmp_path: Path
) -> Iterator[Callable[[], Deployment]]:
    """依次以每种数据库运行用例，返回创建空白部署的函数。"""
    databases: list[str] = []

    def create() -> Deployment:
        name = f"tellymeta_test_{uuid.uuid4().hex[:12]}"
        directory = tmp_path / name
        directory.mkdir()
        if request.param == "sqlite":
            return Deployment(directory)
        with server.connect() as connection:
            connection.execute(text(f'CREATE DATABASE "{name}"'))
        databases.append(name)
        url = make_url(POSTGRES_URL).set(database=name)
        return Deployment(directory, url.render_as_string(hide_password=False))

    if request.param == "sqlite":
        yield create
        return
    server = create_engine(POSTGRES_URL, isolation_level="AUTOCOMMIT")
    try:
        yield create
    finally:
        with server.connect() as connection:
            for name in databases:
                connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        server.dispose()


@pytest.fixture
def deployment(new_deployment: Callable[[], Deployment]) -> Deployment:
    return new_deployment()


@pytest.fixture
def instant_cards(monkeypatch: pytest.MonkeyPatch) -> None:
    """更新群里的卡片时不等待。"""
    monkeypatch.setattr(common, "CARD_INTERVAL", 0.0)


@pytest.fixture
def dms(monkeypatch: pytest.MonkeyPatch) -> Dms:
    """记录 Bot 私聊发出的内容。"""
    sent: Dms = {}

    async def deliver(_self: Any, *, user_id: int, message: str, **_: Any) -> Any:
        sent.setdefault(user_id, []).append(message)
        return True, None

    monkeypatch.setattr(NotificationService, "deliver_direct_dm", deliver)
    return sent


@pytest.fixture
async def group(env: AppEnv, instant_cards: None) -> AppEnv:
    """有一名管理员、一名发送者与十名成员的群。"""
    env.app.state.admin_ids = {ADMIN}
    await env.add_user(ADMIN, SENDER, *MEMBERS, score=100)
    return env


@pytest.fixture
async def games(env: AppEnv, api: httpx2.AsyncClient) -> AppEnv:
    """开启小游戏，奖励只有 5 ~ 10 积分。"""
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_CHAT_DROP_GAMES] = "true"
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_POINTS] = "true"
    await save_points_only(api, 5, 10)
    return env
