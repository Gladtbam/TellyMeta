"""程序启动、健康检查与退出。"""

import asyncio
import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import httpx2
import pytest
from fastapi import FastAPI

import bootstrap.lifespan
from core.config import get_settings
from core.database import async_session
from models.orm import ServerInstance
from repositories.config_repo import ConfigRepository
from services.notification_renderer import VerificationRejectAuditPayload
from services.verification_audit import get_rejection_digest
from tests.support import AppEnv, FakeTelegram

ROOT = Path(__file__).resolve().parent.parent
STARTUP_TIMEOUT_SECONDS = 60


@pytest.mark.usefixtures("live_env")
async def test_startup_loads_servers_and_shutdown_releases_them(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(bootstrap.lifespan, "TelethonClientWarper", FakeTelegram)
    kinds = ("emby", "jellyfin", "sonarr", "radarr", "qbittorrent")
    async with async_session() as session:
        session.add_all(
            ServerInstance(
                name=kind,
                server_type=kind,
                url="http://127.0.0.1:1",
                api_key="k",
                webhook_token=kind,
                path_mappings="{broken" if kind == "radarr" else None,
            )
            for kind in kinds
        )
        await session.commit()

    app = FastAPI()
    async with bootstrap.lifespan.lifespan(app):
        maps = ("media_clients", "sonarr_clients", "radarr_clients", "qb_clients")
        clients = [c for name in maps for c in getattr(app.state, name).values()]
        assert len(clients) == len(kinds), "路径映射损坏不应影响服务器加载"
        assert app.state.admin_ids == {42}, "首次启动时群组创建者成为管理员"
        assert app.state.scheduler.running
        assert app.state.scheduler.get_jobs()
        assert app.state.telethon_client.receiving

        digest = get_rejection_digest(app)
        async with async_session() as session:
            for user_id in (7, 8):
                await digest.add(VerificationRejectAuditPayload(user_id), session)

    sent = [str(kwargs) for _, _, kwargs in app.state.telethon_client.calls]
    assert sum("入群验证" in text for text in sent) == 2, "退出前发出留待合并的通知"
    assert all(client._client.is_closed for client in clients)
    assert not app.state.scheduler.running
    assert not app.state.telethon_client.connected
    assert not app.state.telethon_client.receiving


@pytest.mark.usefixtures("live_env")
async def test_chat_counts_survive_restart(monkeypatch: pytest.MonkeyPatch):
    """更新服务器不会清空上次结算以来的发言；再次重启也不会重复计入。"""
    monkeypatch.setattr(bootstrap.lifespan, "TelethonClientWarper", FakeTelegram)
    seen: list[dict[int, int]] = []
    for spoken in (3, 2, 0):
        app = FastAPI()
        async with bootstrap.lifespan.lifespan(app):
            counts = app.state.message_tracker.message_counts
            seen.append(dict(counts))
            if spoken:
                counts[7] = counts.get(7, 0) + spoken
            else:
                counts.clear()  # 已结算
    assert seen == [{}, {7: 3}, {7: 5}]
    app = FastAPI()
    async with bootstrap.lifespan.lifespan(app):
        assert not app.state.message_tracker.message_counts


@pytest.mark.parametrize("is_enabled", [True, False])
@pytest.mark.usefixtures("live_env")
async def test_restart_is_announced_when_chat_earns_points(
    monkeypatch: pytest.MonkeyPatch, is_enabled: bool
):
    """开启群聊发言积分时，停止前在主群说明；启动时不发送。"""
    monkeypatch.setattr(bootstrap.lifespan, "TelethonClientWarper", FakeTelegram)
    async with async_session() as session:
        await ConfigRepository(session).set_switch(
            ConfigRepository.KEY_ENABLE_POINTS_CHAT, is_enabled
        )
    app = FastAPI()
    async with bootstrap.lifespan.lifespan(app):
        telegram = app.state.telethon_client
        await asyncio.sleep(0.1)
        assert not [c for c in telegram.calls if c[0] == "send_message"]

    sent = [kwargs for name, _, kwargs in telegram.calls if name == "send_message"]
    assert len(sent) == is_enabled
    if is_enabled:
        assert sent[0]["chat_id"] == get_settings().telegram_chat_id
        assert "即将重启" in sent[0]["message"]


@pytest.mark.usefixtures("live_env")
async def test_failed_announcement_does_not_stop_shutdown(
    monkeypatch: pytest.MonkeyPatch,
):
    """通知发不出去时不再重试，照常退出并保存发言条数。"""
    monkeypatch.setattr(bootstrap.lifespan, "TelethonClientWarper", FakeTelegram)
    async with async_session() as session:
        await ConfigRepository(session).set_switch(
            ConfigRepository.KEY_ENABLE_POINTS_CHAT, True
        )
    app = FastAPI()
    started = 0.0
    async with bootstrap.lifespan.lifespan(app):
        telegram = app.state.telethon_client
        telegram.send_message = AsyncMock(side_effect=ConnectionError)
        app.state.message_tracker.message_counts[7] = 3
        started = time.monotonic()
    assert time.monotonic() - started < 3
    telegram.send_message.assert_awaited_once()
    saved = ConfigRepository.get_state(ConfigRepository.KEY_MESSAGE_COUNTS)
    assert saved == '{"7": 3}'


@pytest.mark.usefixtures("live_env")
async def test_broken_recovery_does_not_stop_startup(monkeypatch: pytest.MonkeyPatch):
    """某一项功能的数据有问题时，程序仍要能启动，后面的恢复步骤也要执行。"""
    monkeypatch.setattr(bootstrap.lifespan, "TelethonClientWarper", FakeTelegram)
    recovered: list[str] = []

    async def fail(_: FastAPI) -> None:
        raise RuntimeError("坏数据")

    async def recover(_: FastAPI) -> None:
        recovered.append("giveaways")

    monkeypatch.setattr(bootstrap.lifespan, "recover_active_game_rounds", fail)
    monkeypatch.setattr(bootstrap.lifespan, "recover_giveaways", recover)
    app = FastAPI()
    async with bootstrap.lifespan.lifespan(app):
        assert recovered == ["giveaways"]
        assert app.state.telethon_client.receiving


async def test_health_reports_broken_parts(
    api: httpx2.AsyncClient, live_env: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    async def status() -> int:
        response = await api.get("/healthz")
        assert set(response.json()) == {"status"}, "公开接口不能包含故障细节"
        return response.status_code

    assert await status() == 200

    live_env.telegram.connected = False
    assert await status() == 503
    live_env.telegram.connected = True

    live_env.scheduler.running = False
    assert await status() == 503
    live_env.scheduler.running = True

    async def unavailable() -> bool:
        return False

    with monkeypatch.context() as patch:
        patch.setattr("routes.health._is_database_available", unavailable)
        assert await status() == 503
    assert await status() == 200


@contextmanager
def running_server(directory: Path) -> Iterator[tuple[subprocess.Popen[str], str]]:
    """启动完整程序并等待健康检查通过，返回进程与访问地址。"""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = os.environ | {
        "DATA_DIR": str(directory / "data"),
        "LOG_DIR": str(directory / "logs"),
        "PORT": str(port),
        "LOG_LEVEL": "INFO",
    }
    output = directory / "output.log"
    with output.open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            [sys.executable, "-m", "tests.smoke_server"],
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            text=True,
        )
    url = f"http://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + STARTUP_TIMEOUT_SECONDS
        while True:
            try:
                if httpx2.get(f"{url}/healthz", trust_env=False).status_code == 200:
                    break
            except httpx2.TransportError:
                pass
            exited = process.poll() is not None
            if exited or time.monotonic() > deadline:
                pytest.fail(f"程序未能启动:\n{output.read_text(encoding='utf-8')}")
            time.sleep(0.2)
        yield process, url
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()


def test_process_starts_stops_and_restarts(tmp_path: Path):
    """空数据目录首次启动，以及使用已有数据再次启动，都应正常工作并干净退出。"""
    for _ in range(2):
        with running_server(tmp_path) as (process, url):
            assert httpx2.get(f"{url}/docs", trust_env=False).status_code == 404
            process.send_signal(signal.SIGTERM)
            assert process.wait(timeout=30) in (0, -signal.SIGTERM)
    assert (tmp_path / "data" / "tellymeta.db").exists()
    # 第二次启动没有任何异常，日志应当只有寥寥几行，否则真正的问题会被淹没
    lines = (tmp_path / "output.log").read_text(encoding="utf-8").splitlines()
    assert any("Application startup complete" in line for line in lines)
    assert len(lines) < 30, "\n".join(lines)
