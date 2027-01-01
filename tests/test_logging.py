"""日志：例行内容默认不写，警告与错误必须保留，且不泄露密钥。"""

import contextlib
import logging
from collections.abc import Callable, Iterator

import httpx2
import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from loguru import logger
from pydantic import BaseModel, ValidationError

from clients.base_client import BaseClient
from clients.tmdb_client import TmdbClient
from core.config import get_settings
from core.log_setup import setup_logging

Logs = Callable[[], list[str]]


@pytest.fixture
def configure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> Iterator[Callable[[str], Logs]]:
    """按指定级别配置日志，返回的函数读取此后写出的内容。"""

    def start(level: str) -> Logs:
        monkeypatch.setattr(get_settings(), "log_level", level)
        setup_logging()
        capsys.readouterr()

        def read() -> list[str]:
            return capsys.readouterr().err.splitlines()

        return read

    yield start
    monkeypatch.undo()
    with capsys.disabled():
        setup_logging()


def write_access(path: str, status: int, method: str = "GET") -> None:
    """与 Uvicorn 写访问记录的方式相同。"""
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", method, path, "1.1", status
    )


def run_scheduled_job() -> None:
    scheduler = BackgroundScheduler()
    scheduler.add_job(print, "interval", hours=1, id="routine")
    scheduler.start()
    scheduler.remove_job("routine")
    scheduler.shutdown()


def test_library_routine_is_written_only_when_debugging(
    configure: Callable[[str], Logs],
):
    logs = configure("INFO")
    run_scheduled_job()
    assert logs() == []
    logging.getLogger("apscheduler.executors.default").warning("错过执行时间")
    logging.getLogger("asyncio").error("任务异常")
    logging.getLogger("telethon.client.users").info("Sleeping for 30s")
    assert len(logs()) == 3, "警告、错误与限流等待都要保留"

    logs = configure("DEBUG")
    run_scheduled_job()
    assert any("routine" in line for line in logs())


def test_access_log_keeps_only_server_errors(configure: Callable[[str], Logs]):
    logs = configure("INFO")
    write_access("/webapp/", 200)
    write_access("/wp-login.php", 404)
    write_access("/api/me/", 401)
    write_access("/api/me/", 500)
    (line,) = logs()
    assert '/api/me/ HTTP/1.1" 500' in line

    logs = configure("DEBUG")
    write_access("/webapp/", 200)
    assert len(logs()) == 1


@pytest.mark.parametrize("level", ["INFO", "DEBUG"])
def test_webhook_token_is_not_logged(configure: Callable[[str], Logs], level: str):
    logs = configure(level)
    for method in ("GET", "POST", "PUT"):
        for status in (200, 405, 500):
            write_access("/webhook/emby?token=SECRET", status, method)
    write_access("/healthz", 503)
    assert logs() == []


def test_library_logs_name_their_source(configure: Callable[[str], Logs]):
    logs = configure("INFO")
    logging.getLogger("telethon.network").warning("连接断开 {0} %d%%", 50)
    (line,) = logs()
    assert "telethon.network" in line and "连接断开 {0} 50%" in line


class Server:
    """可以随时断线、恢复或返回指定状态码的服务器。"""

    def __init__(self) -> None:
        self.status = 200
        self.is_down = False

    def handle(self, _request: httpx2.Request) -> httpx2.Response:
        if self.is_down:
            raise httpx2.ConnectError("refused")
        return httpx2.Response(self.status, json={"id": "SECRET"})

    def connect(self) -> httpx2.AsyncClient:
        transport = httpx2.MockTransport(self.handle)
        return httpx2.AsyncClient(base_url="http://x.test", transport=transport)


@pytest.fixture
def records() -> Iterator[list[tuple[str, str]]]:
    """INFO 及以上的日志，格式为 ``(级别, 内容)``。"""
    result: list[tuple[str, str]] = []
    sink = logger.add(
        lambda m: result.append((m.record["level"].name, m.record["message"])),
        level="INFO",
    )
    yield result
    logger.remove(sink)


async def test_outage_is_logged_once(records: list[tuple[str, str]]):
    """服务器离线时每次心跳都会失败，同样的错误只写一次；恢复后再断线要重新写。"""
    server = Server()
    client = BaseClient(server.connect())
    client.server_name = "客厅 Emby"  # type: ignore[attr-defined]

    async def call(path: str) -> None:
        with contextlib.suppress(httpx2.HTTPError):
            await client._request("GET", path, raw=True)

    for _ in range(2):
        records.clear()
        server.is_down = True
        for _ in range(5):
            await call("/Sessions")
        await call("/Users")
        assert [level for level, _ in records] == ["ERROR", "ERROR"]
        assert all("客厅 Emby" in text and "refused" in text for _, text in records)
        assert "/Sessions" in records[0][1] and "/Users" in records[1][1]

        records.clear()
        server.is_down = False
        await call("/Sessions")
        await call("/Sessions")
        assert [level for level, _ in records] == ["INFO"]


async def test_endpoint_errors_are_always_logged(records: list[tuple[str, str]]):
    """服务器在线但接口报错时，每次都要写，不能当作离线期间的重复。"""
    server = Server()
    server.status = 500
    client = BaseClient(server.connect())
    for _ in range(3):
        with pytest.raises(httpx2.HTTPStatusError):
            await client._request("POST", "/a", raw=True)
    assert [level for level, _ in records] == ["ERROR"] * 3


async def test_missing_metadata_is_not_an_error(records: list[tuple[str, str]]):
    server = Server()
    client = TmdbClient(server.connect(), "k")
    server.status = 404
    assert await client.get_movie_details(1) is None
    assert records == []
    server.status = 401
    with pytest.raises(httpx2.HTTPStatusError):
        await client.get_movie_details(1)
    assert records and all("TMDB" in text for _, text in records)


async def test_unrecognized_response_hides_content(records: list[tuple[str, str]]):
    class Reply(BaseModel):
        id: int

    client = BaseClient(Server().connect())
    with pytest.raises(ValidationError):
        await client._request("GET", "/a", response_model=Reply)
    ((level, text),) = records
    assert level == "ERROR" and "id" in text and "SECRET" not in text
