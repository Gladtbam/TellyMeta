"""程序启动、健康检查与退出。"""

import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx2
import pytest
from fastapi import FastAPI

import bootstrap.lifespan
from core.database import async_session
from models.orm import ServerInstance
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

        digest = get_rejection_digest(app)
        async with async_session() as session:
            for user_id in (7, 8):
                await digest.add(VerificationRejectAuditPayload(user_id), session)

    sent = [str(kwargs) for _, _, kwargs in app.state.telethon_client.calls]
    assert sum("入群验证" in text for text in sent) == 2, "退出前发出留待合并的通知"
    assert all(client._client.is_closed for client in clients)
    assert not app.state.scheduler.running
    assert not app.state.telethon_client.connected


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
