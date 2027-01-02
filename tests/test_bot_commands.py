"""指令清单，以及由 Bot 自己维护的 Telegram 指令菜单。"""

import inspect
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from telethon import errors, events
from telethon.tl.functions.bots import ResetBotCommandsRequest, SetBotCommandsRequest
from telethon.tl.types import (
    BotCommandScopeChats,
    BotCommandScopeDefault,
    BotCommandScopePeer,
    BotCommandScopePeerUser,
    InputPeerChannel,
    InputPeerUser,
    InputUser,
    PeerUser,
)

import bootstrap.lifespan
import main
from bot.system import help_handler, unknown_command_handler
from core.database import async_session
from core.telegram_manager import TelethonClientWarper
from models.blind_boxes import DEFAULT_BLIND_BOX_CONFIG
from repositories.config_repo import ConfigRepository
from repositories.settings_schema import SWITCHES
from services.bot_commands import COMMANDS, command_pattern
from services.score_service import MessageTrackingState
from tests.support import AppEnv, FakeTelegram, login, wait_until
from tests.test_group_filter import LISTS, Group
from workers import command_menu
from workers.command_menu import CommandMenu

ADMIN = 42
POINTS = ConfigRepository.KEY_ENABLE_POINTS
MEMBER_COMMANDS = {"help", "checkin", "box"}
ADMIN_COMMANDS = {
    *("info", "warn", "change", "kick", "ban", "del", "settle", "drop", "bind")
}


class MenuBoard:
    """像 Telegram 一样保存各范围的菜单。"""

    def __init__(self, env: AppEnv, api: httpx2.AsyncClient) -> None:
        self.env = env
        self.api = api
        self.menus: dict[tuple[str, int | None], set[str]] = {}
        self.writes = 0
        self.failing: dict[int | None, Exception] = {}
        self.updater = CommandMenu(env.app)

    async def publish(
        self, commands: dict[str, str], place: str, user_id: int | None = None
    ) -> None:
        self.writes += 1
        if user_id in self.failing:
            raise self.failing[user_id]
        if commands:
            self.menus[place, user_id] = set(commands)
        else:
            self.menus.pop((place, user_id), None)

    async def update(self) -> int:
        """检查一次，返回提交的次数。"""
        before = self.writes
        await self.updater.update()
        return self.writes - before

    async def post(self, path: str, **fields: Any) -> None:
        response = await self.api.post(
            f"/api/settings/{path}", json=fields or None, headers=login(ADMIN)
        )
        assert response.status_code == 200 and response.json()["success"], response.text


@pytest.fixture
async def board(
    env: AppEnv, api: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> MenuBoard:
    env.app.state.admin_ids = {ADMIN}
    await env.add_user(ADMIN, 9)
    async with async_session() as session:
        repo = ConfigRepository(session)
        for key in (POINTS, ConfigRepository.KEY_ENABLE_CHAT_DROP_GAMES):
            await repo.set_switch(key, True)
        await repo.set_settings(
            ConfigRepository.KEY_BLIND_BOX,
            DEFAULT_BLIND_BOX_CONFIG.model_copy(
                update={"enabled": True}
            ).model_dump_json(),
        )
    board = MenuBoard(env, api)
    monkeypatch.setattr(env.telegram, "set_command_menu", board.publish, raising=False)
    return board


async def test_each_audience_sees_what_it_can_use(board: MenuBoard):
    await board.update()
    assert board.menus == {
        ("private", None): {"start", "help"},
        ("other_groups", None): {"chat_id"},
        ("main_group", None): MEMBER_COMMANDS,
        ("main_group", ADMIN): MEMBER_COMMANDS | ADMIN_COMMANDS,
    }
    assert await board.update() == 0, "没有变化时不重复提交"


async def test_menu_follows_settings(board: MenuBoard):
    await board.update()
    await board.post("system/enable_points/toggle")
    assert await board.update() == 2, "只更新主群的两份"
    assert board.menus["main_group", None] == {"help"}
    assert board.menus["main_group", ADMIN] == {"help"} | ADMIN_COMMANDS - {
        *("change", "settle")
    }
    await board.post("system/enable_points/toggle")
    await board.update()
    assert board.menus["main_group", None] == MEMBER_COMMANDS


@pytest.mark.parametrize("entry", ["checkin", "checkin@test_bot"])
async def test_forbidden_commands_are_not_offered(board: MenuBoard, entry: str):
    """点选菜单中被禁用的指令会受到警告；管理员不受限制。"""
    fields = dict.fromkeys(LISTS, "") | {"command_blacklist": entry}
    await board.post(
        "system/group_filter",
        command_filter_mode="blacklist",
        **fields,
    )
    await board.update()
    assert board.menus["main_group", None] == MEMBER_COMMANDS - {"checkin"}
    assert "checkin" in board.menus["main_group", ADMIN]


async def test_menu_follows_admins(board: MenuBoard):
    await board.update()
    await board.post("admins/9/toggle")
    assert await board.update() == 1
    assert board.menus["main_group", 9] == board.menus["main_group", ADMIN]
    await board.post("admins/9/toggle")
    assert await board.update() == 1
    assert ("main_group", 9) not in board.menus, "撤销后不再显示管理员指令"
    assert await board.update() == 0


@pytest.mark.parametrize(
    ("error", "wait"),
    [
        (ValueError("找不到用户"), 600),
        (ConnectionError("断线"), 600),
        (errors.UserIdInvalidError(None), 600),
        (errors.FloodWaitError(None, capture=3000), 3000),
    ],
)
async def test_one_failure_does_not_stop_the_others(
    board: MenuBoard, monkeypatch: pytest.MonkeyPatch, error: Exception, wait: int
):
    now = 1000.0
    monkeypatch.setattr(command_menu.time, "monotonic", lambda: now)
    board.env.app.state.admin_ids = {7, ADMIN}
    board.failing = {7: error}
    assert await board.update() == 5
    assert ("main_group", ADMIN) in board.menus
    now += wait - 1
    assert await board.update() == 0, "没到重试时间"
    now += 2
    board.failing = {}
    assert await board.update() == 1
    assert ("main_group", 7) in board.menus


async def test_failed_removal_is_retried(
    board: MenuBoard, monkeypatch: pytest.MonkeyPatch
):
    now = 1000.0
    monkeypatch.setattr(command_menu.time, "monotonic", lambda: now)
    await board.update()
    board.env.app.state.admin_ids = set()
    board.failing = {ADMIN: ConnectionError()}
    await board.update()
    assert ("main_group", ADMIN) in board.menus
    board.failing = {}
    now += 601
    await board.update()
    assert ("main_group", ADMIN) not in board.menus


async def test_offline_bot_waits_for_connection(board: MenuBoard):
    board.env.telegram.connected = False
    assert await board.update() == 0
    board.env.telegram.connected = True
    assert await board.update() == 4


async def test_startup_publishes_the_menu(
    live_env: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(bootstrap.lifespan, "TelethonClientWarper", FakeTelegram)
    update = CommandMenu.update
    rounds: list[bool] = []

    async def fail_once(self: CommandMenu) -> None:
        rounds.append(True)
        if len(rounds) == 1:
            raise RuntimeError("意外错误")
        await update(self)

    monkeypatch.setattr(CommandMenu, "update", fail_once)
    monkeypatch.setattr(command_menu, "_CHECK_SECONDS", 0)
    async with bootstrap.lifespan.lifespan(main.app):
        telegram = main.app.state.telethon_client
        await wait_until(lambda: len(rounds) > 2)
    scopes = [
        args[1:] for name, args, _ in telegram.calls if name == "set_command_menu"
    ]
    assert sorted(scopes, key=str) == sorted(
        [
            ("private", None),
            ("other_groups", None),
            ("main_group", None),
            ("main_group", ADMIN),
        ],
        key=str,
    ), "出错一次后继续更新，且不重复提交"


@pytest.mark.parametrize(
    ("place", "user_id", "scope"),
    [
        ("private", None, BotCommandScopeDefault()),
        ("other_groups", None, BotCommandScopeChats()),
        ("main_group", None, BotCommandScopePeer(InputPeerChannel(1, 2))),
        (
            *("main_group", 7),
            BotCommandScopePeerUser(InputPeerChannel(1, 2), InputUser(7, 8)),
        ),
    ],
)
async def test_client_sends_the_menu(
    monkeypatch: pytest.MonkeyPatch, place: Any, user_id: int | None, scope: Any
):
    wrapper = TelethonClientWarper(main.app)
    monkeypatch.setattr(wrapper, "_wait_until_online", AsyncMock())
    client = AsyncMock()
    client.get_input_entity = AsyncMock(
        side_effect=lambda peer: (
            InputPeerUser(7, 8) if peer == 7 else InputPeerChannel(1, 2)
        )
    )
    monkeypatch.setattr(wrapper, "client", client)
    await wrapper.set_command_menu({"help": "帮助"}, place, user_id)
    await wrapper.set_command_menu({}, place, user_id)
    publish, remove = [call.args[0] for call in client.await_args_list]
    assert isinstance(publish, SetBotCommandsRequest)
    assert isinstance(remove, ResetBotCommandsRequest)
    assert publish.scope.to_dict() == remove.scope.to_dict() == scope.to_dict()
    assert publish.lang_code == remove.lang_code == ""
    [item] = publish.commands
    assert (item.command, item.description) == ("help", "帮助")
    assert bytes(publish) and bytes(remove)


def test_commands_meet_telegram_limits():
    for command in COMMANDS:
        assert re.fullmatch(r"[a-z0-9_]{1,32}", command.name)
        assert len(command.summary) <= 256
    assert len({command.name for command in COMMANDS}) == len(COMMANDS)


def test_commands_match_the_handlers():
    """登记的每条指令都有处理器，管理员指令也都标明；/cancel 只在上传字幕的对话中使用。"""
    handled: dict[str, bool] = {}
    for func, builder in TelethonClientWarper._handlers:
        if type(builder) is not events.NewMessage or not builder.pattern:
            continue
        if func is unknown_command_handler:
            continue
        for command in COMMANDS:
            texts = (
                f"/{command.name}{args}" for args in ("", " 5", " global ops_alert")
            )
            if any(builder.pattern(text) for text in texts):
                handled[command.name] = "@require_admin" in inspect.getsource(func)
    expected = {c.name: c.is_admin_only for c in COMMANDS if c.name != "cancel"}
    assert handled == expected


@pytest.mark.parametrize(
    ("text", "matches"),
    [
        ("/drop", True),
        ("/drop@test_bot", True),
        ("/drop@Test_Bot quiz", True),
        ("/DROP Quiz", True),
        ("/drop memory", True),
        ("/drop@other_bot", False),
        ("/drop nope", False),
        ("/dropx", False),
    ],
)
def test_menu_clicks_are_recognized(text: str, matches: bool):
    """从菜单点选时会带上 Bot 的用户名，大小写以 Telegram 中的为准。"""
    assert bool(re.match(command_pattern("drop"), text)) == matches


def test_unlisted_commands_cannot_be_registered():
    with pytest.raises(LookupError):
        command_pattern("nothing")


@pytest.fixture
async def chat(board: MenuBoard, monkeypatch: pytest.MonkeyPatch) -> Group:
    """能收到 Bot 全部答复的主群；1 是管理员，9 是普通成员。"""
    monkeypatch.setattr("bot.system.asyncio.sleep", AsyncMock())
    board.env.app.state.admin_ids = {1}
    board.env.app.state.message_tracker = MessageTrackingState()
    return Group(board.env, board.api)


WRONG = "后面不要写其他内容"


@pytest.mark.parametrize(
    ("text", "admin_reply", "member_reply"),
    [
        ("/change", "写上分数", ""),
        ("/change abc", "写上分数", ""),
        ("/change@Test_Bot 10 20", "写上分数", ""),
        ("/bind 1 wrong", "在话题中发送", ""),
        ("/drop nope", "`/drop memory` 海报翻牌", ""),
        ("/warn 刷屏", WRONG, ""),
        ("/checkin abc", WRONG, WRONG),
        ("/checkin\n大家好", WRONG, WRONG),
        ("/foo", "未知命令: /foo", "未知命令: /foo"),
        ("/foo@test_bot 123", "未知命令: /foo", "未知命令: /foo"),
        ("/checkin", "签到成功", "签到成功"),
    ],
)
async def test_every_command_gets_one_answer(
    chat: Group, text: str, admin_reply: str, member_reply: str
):
    """写错时说明用法并清理；没有权限的人只清理，不说明管理员指令的用法。"""
    for sender, reply in ((1, admin_reply), (9, member_reply)):
        chat.notices.clear()
        assert await chat.say(text, sender=sender), "指令消息应清理"
        answers = [notice for notice, _ in chat.notices]
        assert len(answers) == bool(reply) and reply in "".join(answers)


@pytest.mark.parametrize(
    ("text", "reply"),
    [
        ("/checkin", "签到积分功能暂不可用"),
        ("/checkin abc", "没有开启"),
        ("/box", "盲盒没有开放"),
        ("/settle", "暂不可用"),
        ("/change abc", "没有开启"),
        ("/drop", "未开启"),
        ("/drop nope", "没有开启"),
    ],
)
async def test_disabled_features_answer_once(
    chat: Group, board: MenuBoard, text: str, reply: str
):
    for key in ("enable_points", "enable_chat_drop_games"):
        async with async_session() as session:
            repo = ConfigRepository(session)
            await repo.set_switch(SWITCHES[key].key, False)
    assert await chat.say(text, sender=1)
    [(answer, _)] = chat.notices
    assert reply in answer and "未知命令" not in answer


@pytest.mark.parametrize(
    "text",
    ["/play 歌名", "/play@music_bot 歌名", "/checkin@other_bot abc", "/home/a.txt"],
)
async def test_messages_for_other_bots_are_left_alone(chat: Group, text: str):
    assert not await chat.say(text)
    assert not chat.notices


async def test_private_chat_explains_unknown_commands(chat: Group):
    await chat.say("/play 歌名", chat=PeerUser(9))
    assert "未知命令: /play" in chat.notices[0][0]
    chat.notices.clear()
    await chat.say("/start ref123", chat=PeerUser(9))
    [(answer, _)] = chat.notices
    assert answer.startswith("/start - "), "带参数打开 Bot 时同样显示帮助"


async def test_help_lists_what_the_sender_can_use(
    board: MenuBoard, monkeypatch: pytest.MonkeyPatch
):
    answer = AsyncMock()
    monkeypatch.setattr("bot.system.safe_respond", answer)

    async def ask(sender: int) -> dict[str, str]:
        """私聊发送 /help，返回列出的指令与说明。"""
        event = SimpleNamespace(sender_id=sender, is_private=True)
        await help_handler(board.env.app, event)  # type: ignore[arg-type]
        lines = answer.await_args_list[-1].args[1].splitlines()
        return dict(line.removeprefix("/").split(" - ", 1) for line in lines)

    member, admin = await ask(9), await ask(ADMIN)
    assert member.keys() == {"start", "chat_id"} | MEMBER_COMMANDS
    assert member["box"] == "花积分开盲盒"
    assert admin.keys() == member.keys() | ADMIN_COMMANDS
    assert {name for name, text in admin.items() if "[管理员]" in text} == (
        ADMIN_COMMANDS
    )
    await board.post("system/enable_points/toggle")
    assert (await ask(9)).keys() == {"start", "help", "chat_id"}
    assert admin.keys() - (await ask(ADMIN)).keys() == {
        *("checkin", "box", "change", "settle")
    }
