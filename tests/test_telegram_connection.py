"""Telegram 断线与自动重连：真实 Telethon 客户端连接本机模拟服务器。"""

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import FastAPI
from telethon import events

import core.telegram_manager as telegram_manager
from core.telegram_manager import TelethonClientWarper
from tests.fake_mtproto import FakeMTProtoServer

_BOT_ID = 123


async def _wait_for(condition: Callable[[], bool]) -> None:
    async with asyncio.timeout(10):
        while not condition():  # noqa: ASYNC110 - 状态由 Telethon 内部改变，无事件可等
            await asyncio.sleep(0.01)


@dataclass
class Bot:
    """已连接到模拟服务器、正在自动保持在线的 Bot。"""

    server: FakeMTProtoServer
    telegram: TelethonClientWarper
    worker: asyncio.Task[None]
    received: list[str]

    @property
    def is_online(self) -> bool:
        return self.telegram._online.is_set() and self.telegram.client.is_connected()

    async def lose_network(self) -> None:
        """断网并等到 Telethon 放弃自行重连。"""
        await self.server.stop()
        await _wait_for(lambda: not self.is_online)

    async def assert_working(self) -> None:
        """既能发出请求，也能收到消息。"""
        await _wait_for(lambda: self.is_online)
        async with asyncio.timeout(5):
            await self.telegram.get_user_name(_BOT_ID)
        text = f"message {time.monotonic_ns()}"
        self.server.deliver(text)
        await _wait_for(lambda: text in self.received)


@pytest.fixture
async def bot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Bot]:
    monkeypatch.setattr(telegram_manager, "DATA_DIR", tmp_path)
    monkeypatch.setattr(telegram_manager, "_RECONNECT_MIN_DELAY_SECONDS", 0.05)
    monkeypatch.setattr(telegram_manager, "_RECONNECT_MAX_DELAY_SECONDS", 0.2)
    received: list[str] = []

    async def on_message(_app: FastAPI, event: events.NewMessage.Event) -> None:
        received.append(event.raw_text)

    monkeypatch.setattr(
        TelethonClientWarper, "_handlers", [(on_message, events.NewMessage())]
    )
    server = FakeMTProtoServer()
    await server.start()
    server.create_session(tmp_path / "telegram")
    telegram = TelethonClientWarper(FastAPI())
    # Telethon 默认每次重试间隔 1 秒、共约 30 次，缩短以免测试空等
    monkeypatch.setattr(telegram.client._sender, "_delay", 0.005)
    async with asyncio.timeout(10):
        await telegram.connect()
    telegram.start_receiving()
    worker = asyncio.create_task(telegram.keep_connected())
    yield Bot(server, telegram, worker, received)
    async with asyncio.timeout(10):
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker
        await telegram.disconnect()
        await server.stop()


async def test_reconnects_after_long_outage(bot: Bot) -> None:
    await bot.assert_working()
    for _ in range(2):
        await bot.lose_network()
        assert not await bot.telegram.is_connected()
        # 多次重连失败后仍须继续尝试
        await asyncio.sleep(0.5)
        assert not bot.worker.done()

        await bot.server.start()
        await bot.assert_working()
        assert await bot.telegram.is_connected()
    assert bot.server.logins == 0, "会话仍有效时不应重新登录"


async def test_missed_messages_are_requested_after_reconnect(bot: Bot) -> None:
    await bot.assert_working()
    await bot.lose_network()
    bot.server.requests.clear()
    await bot.server.start()
    await _wait_for(lambda: "GetDifferenceRequest" in bot.server.requests)


async def test_requests_made_while_offline_complete_after_reconnect(bot: Bot) -> None:
    """断线期间发出的请求不能永远卡住，否则通知的并发名额会被占满。"""
    await bot.assert_working()
    await bot.server.stop()
    # Telethon 自行重连期间与放弃之后各发出一个请求
    early = asyncio.create_task(bot.telegram.get_user_name(_BOT_ID))
    await _wait_for(lambda: not bot.is_online)
    late = asyncio.create_task(bot.telegram.get_user_name(_BOT_ID))
    await asyncio.sleep(0.2)
    assert not late.done()

    await bot.server.start()
    async with asyncio.timeout(10):
        results = await asyncio.gather(early, late, return_exceptions=True)
    assert not isinstance(results[1], BaseException)
    # 恰好在断开瞬间已发出的请求允许报连接错误，由调用方重试
    assert not isinstance(results[0], BaseException) or isinstance(
        results[0], ConnectionError
    )


async def test_calls_fail_when_outage_lasts_too_long(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telegram_manager, "_ONLINE_WAIT_SECONDS", 0.1)
    await bot.lose_network()
    # Telethon 刚放弃重连、keep_connected 尚未察觉时发出的请求同样要等待
    bot.telegram._online.set()
    with pytest.raises(ConnectionError, match="正在自动重连"):
        await bot.telegram.send_message(_BOT_ID, "hello")


async def test_logs_in_again_when_session_is_revoked(bot: Bot) -> None:
    await bot.assert_working()
    bot.server.session_revoked = True
    await bot.telegram.client.catch_up()
    await _wait_for(lambda: bot.server.logins == 1)
    await bot.assert_working()


async def test_rejected_token_is_retried_slowly(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(telegram_manager, "_LOGIN_REJECTED_DELAY_SECONDS", 1.0)
    await bot.assert_working()
    bot.server.session_revoked = bot.server.token_revoked = True
    await bot.telegram.client.catch_up()
    await _wait_for(lambda: bot.server.logins == 1)
    await asyncio.sleep(0.5)
    assert bot.server.logins == 1
    assert not await bot.telegram.is_connected()

    bot.server.token_revoked = False
    await bot.assert_working()


async def test_reconnect_does_not_hang_on_silent_server(
    bot: Bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    """能建立连接但收不到响应时，重连须超时后重试。"""
    monkeypatch.setattr(telegram_manager, "_RECONNECT_TIMEOUT_SECONDS", 0.3)
    await bot.assert_working()
    await bot.lose_network()
    bot.server.silent = True
    await bot.server.start()
    await asyncio.sleep(0.8)
    assert not await bot.telegram.is_connected()

    bot.server.silent = False
    await bot.assert_working()


async def test_cancelled_request_does_not_stop_reconnecting(bot: Bot) -> None:
    """连接关闭时 Telethon 会取消未完成的请求，不能误当成停机而不再重连。"""
    await bot.assert_working()
    await bot.lose_network()
    bot.server.requests.clear()
    bot.server.unanswered.add("GetStateRequest")
    await bot.server.start()
    await _wait_for(lambda: "GetStateRequest" in bot.server.requests)
    await bot.telegram.client.disconnect()  # type: ignore[misc]
    await _wait_for(lambda: not bot.is_online)

    bot.server.unanswered.clear()
    await bot.assert_working()


async def test_short_interruption_is_handled_by_telethon(bot: Bot) -> None:
    await bot.assert_working()
    bot.server.drop_connections()
    await bot.assert_working()
    assert bot.telegram._online.is_set()


@pytest.mark.parametrize("online", [True, False])
async def test_stops_promptly(bot: Bot, online: bool) -> None:
    await bot.assert_working()
    if not online:
        await bot.lose_network()
    async with asyncio.timeout(3):
        bot.worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await bot.worker
        await bot.telegram.disconnect()
    assert not await bot.telegram.is_connected()
    connections = len(bot.server.requests)
    await asyncio.sleep(0.4)
    assert len(bot.server.requests) == connections, "停止后不应再次连接"


async def test_events_wait_for_the_program_and_stop_before_it(bot: Bot) -> None:
    """启动期间收到的消息等程序就绪后处理，停机后收到的不再处理。"""
    bot.telegram._ready.clear()
    bot.server.deliver("during startup")
    await asyncio.sleep(0.2)
    assert not bot.received
    bot.telegram.start_receiving()
    await _wait_for(lambda: bot.received == ["during startup"])

    bot.telegram.stop_receiving()
    bot.server.deliver("during shutdown")
    await asyncio.sleep(0.2)
    assert bot.received == ["during startup"]
