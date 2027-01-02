"""主群的指令与消息名单：真实的 Telethon 客户端按注册顺序分发消息。"""

from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from sqlalchemy import delete, select
from telethon import TelegramClient, errors, events
from telethon.sessions import MemorySession
from telethon.tl.types import (
    Channel,
    Chat,
    ChatPhotoEmpty,
    InlineButtonTypeUrl,
    KeyboardInlineButton,
    KeyboardInlineButtonRow,
    Message,
    MessageEntityBold,
    MessageEntityTextUrl,
    MessageFwdHeader,
    MessageMediaContact,
    MessageMediaPhoto,
    MessageMediaPoll,
    MessageMediaWebPage,
    MessageReplyHeader,
    PeerChannel,
    PeerChat,
    PeerUser,
    Poll,
    PollAnswer,
    PollResults,
    ReplyInlineMarkup,
    TextWithEntities,
    UpdateEditMessage,
    UpdateNewMessage,
    User,
    WebPageEmpty,
)

from bot import moderation
from core.database import async_session
from core.telegram_manager import TelethonClientWarper
from core.time_utils import utc_now
from models.orm import BotConfiguration, ScoreRecord, TelegramUser
from repositories.config_repo import ConfigRepository
from services.games.common import get_or_create_chat_drop_state
from services.group_filter import current_rules
from services.score_service import MessageTrackingState
from services.word_lists import MAX_ENTRIES
from tests.support import AppEnv, login

ADMIN, MEMBER, OTHER = 1, 9, 10
GROUP = 1001  # 主群为 -1001
LINKED = 2002  # 频道
LISTS = (
    "command_blacklist",
    "command_whitelist",
    "unscored_messages",
    "blocked_messages",
    "blocked_keywords",
)


class Group:
    """主群：成员发言后，由 Bot 的全部处理器依次处理。"""

    def __init__(self, env: AppEnv, api: httpx2.AsyncClient) -> None:
        self.env = env
        self.api = api
        self.last_id = 0
        self.deleted: list[int] = []
        self.notices: list[tuple[str, int | None]] = []
        self.delete_error: Exception | None = None
        self.client: Any = TelegramClient(MemorySession(), 1, "hash")
        self.client._mb_entity_cache.self_id = 777
        self.client.send_message = self._send
        self.client.delete_messages = self._delete
        for func, builder in TelethonClientWarper._handlers:
            self.client.add_event_handler(partial(func, env.app), builder)

    async def _send(self, _chat: Any, text: str, **options: Any) -> SimpleNamespace:
        self.notices.append((text, options.get("reply_to")))
        return SimpleNamespace(delete=AsyncMock())

    async def _delete(self, _chat: Any, ids: list[int], **_: Any) -> None:
        if self.delete_error:
            raise self.delete_error
        self.deleted += ids

    async def configure(self, mode: str = "off", **lists: str) -> httpx2.Response:
        fields = {"command_filter_mode": mode, **dict.fromkeys(LISTS, ""), **lists}
        return await self.api.post(
            "/api/settings/system/group_filter", json=fields, headers=login(ADMIN)
        )

    async def say(
        self,
        text: str,
        *,
        sender: Any = MEMBER,
        edit: int | None = None,
        chat: Any = None,
        sent_at: datetime | None = None,
        **fields: Any,
    ) -> bool:
        """发送或编辑一条消息，返回消息是否被删除。"""
        if edit is None:
            self.last_id += 1
        message_id = edit or self.last_id
        peer = PeerUser(sender) if isinstance(sender, int) else sender
        message = Message(
            id=message_id,
            peer_id=chat or PeerChat(GROUP),
            from_id=peer,
            date=sent_at or utc_now(),
            message=text,
            **fields,
        )
        kind = UpdateNewMessage if edit is None else UpdateEditMessage
        update: Any = kind(message, pts=0, pts_count=0)
        now = utc_now()
        known = [
            *(User(uid, first_name=f"u{uid}", access_hash=1) for uid in (1, 9, 10)),
            Chat(GROUP, "group", ChatPhotoEmpty(), 3, now, 1),
            Channel(LINKED, "channel", ChatPhotoEmpty(), now, access_hash=1),
        ]
        update._entities = {
            ident: entity
            for entity in known
            for ident in (entity.id, -entity.id, -1000000000000 - entity.id)
        }
        self.deleted.clear()
        await self.client._dispatch_update(update)
        return message_id in self.deleted

    async def scores(self, text: str, **fields: Any) -> bool:
        """成员发言后，返回是否计入发言积分；同一人连续发言只计一次，因此先换人发言。"""
        counts = self.env.app.state.message_tracker.message_counts
        await self.say("大家好呀", sender=OTHER)
        before = counts.get(MEMBER, 0)
        await self.say(text, **fields)
        return counts.get(MEMBER, 0) > before

    async def warnings(self, user_id: int = MEMBER) -> int:
        async with async_session() as session:
            user = await session.get(TelegramUser, user_id)
            return user.warning_count if user else 0


@pytest.fixture
async def group(
    env: AppEnv, api: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[Group]:
    await env.add_user(ADMIN, is_admin=True)
    await env.add_user(MEMBER, OTHER, score=100)
    env.app.state.message_tracker = MessageTrackingState()
    monkeypatch.setattr("bot.system.asyncio.sleep", AsyncMock())
    async with async_session() as session:
        await ConfigRepository(session).set_settings(
            "points:message_interval_seconds", "0"
        )
    yield Group(env, api)
    await env.settle()


async def test_nothing_is_restricted_by_default(group: Group):
    for text in ("/play@music_bot", "加微信", "hello"):
        assert not await group.say(text)
    # 未知指令仍按原来的方式提示并清理
    assert await group.say("/play")
    assert "未知命令" in group.notices[-1][0]
    assert await group.warnings() == 0


async def test_forbidden_command_is_removed_and_warned(group: Group):
    assert (await group.configure("blacklist", command_blacklist="/Play")).is_success
    assert await group.say("/play song name")
    assert await group.warnings() == 1
    [(notice, _)] = group.notices
    assert "tg://user?id=9" in notice and "禁用的指令" in notice
    assert "当前警告次数: **1**" in notice and "当前积分: **99**" in notice
    # 提示中不能出现可以点击的指令
    assert "/play" not in notice
    async with async_session() as session:
        [record] = await session.scalars(select(ScoreRecord))
        assert (record.reason, record.delta) == ("warning", -1)
        assert record.detail == "禁用指令 /play"


@pytest.mark.parametrize(
    ("entry", "blocked", "allowed"),
    [
        ("play", ["/play", "/PLAY@any_bot x", "/play,"], ["/player", "play", "/home/play"]),
        ("play@music_bot", ["/play@Music_Bot"], ["/play@other_bot", "/skip@music_bot"]),
        ("@music_bot", ["/play@music_bot", "/skip@music_bot"], ["/play@other_bot"]),
        ("点歌", ["/点歌 晴天"], ["点歌", "/点歌单"]),
    ],
)  # fmt: skip
async def test_command_entries(
    group: Group, entry: str, blocked: list[str], allowed: list[str]
):
    await group.configure("blacklist", command_blacklist=entry)
    for text in blocked:
        await group.say(text)
    assert await group.warnings() == len(blocked)
    for text in allowed:
        await group.say(text)
    assert await group.warnings() == len(blocked)

    # 同样的名单改作白名单后，结果相反
    await group.configure("whitelist", command_whitelist=entry)
    for text in blocked:
        await group.say(text)
    assert await group.warnings() == len(blocked)


async def test_whitelist_forbids_everything_else(group: Group):
    await group.configure("whitelist", command_whitelist="play")
    assert not await group.say("/play@music_bot")
    assert await group.say("/skip@music_bot")
    assert await group.say("/unknown")
    assert await group.warnings() == 2
    # 不是指令的消息不受影响
    assert not await group.say("/usr/bin/env")
    assert not await group.say("看看 /skip")
    assert await group.warnings() == 2


async def test_own_commands_survive_the_whitelist(group: Group):
    """注册过的每一个指令都要登记，否则启用白名单后正常使用也会被警告。"""
    await group.configure("whitelist")
    texts = [f"/{name}" for name in moderation.OWN_COMMANDS]
    texts += ["/change 5", "/drop quiz", "/bind global ops_alert", "/checkin@test_bot"]
    registered = {
        func.__name__
        for func, builder in TelethonClientWarper._handlers
        if type(builder) is events.NewMessage and builder.pattern
        if any(builder.pattern(text) for text in texts)
    }
    expected = {
        func.__name__
        for func, builder in TelethonClientWarper._handlers
        if type(builder) is events.NewMessage and builder.pattern
    }
    assert registered == expected
    rules = current_rules()
    for text in texts:
        assert not rules.check(
            text, own_commands=moderation.OWN_COMMANDS, bot_name="@test_bot"
        ), text
    # 发给其他 Bot 的同名指令仍受限制
    assert await group.say("/checkin@other_bot")


async def test_forbidden_own_command_does_not_run(
    group: Group, monkeypatch: pytest.MonkeyPatch
):
    checkin = AsyncMock()
    monkeypatch.setattr("bot.user.UserService.perform_checkin", checkin)
    await group.configure("blacklist", command_blacklist="checkin")
    assert await group.say("/checkin")
    group.delete_error = errors.ChatAdminRequiredError(None)
    await group.say("/checkin")  # 没有删除权限时同样不能执行
    checkin.assert_not_awaited()
    assert await group.warnings() == 2


@pytest.mark.parametrize("command", ["info", "drop", "chat_id"])
async def test_filter_runs_before_every_other_handler(group: Group, command: str):
    """无论指令写在哪个模块，都只能看到警告，不能再有指令本身的回复。"""
    await group.say(f"/{command}")
    assert group.notices and not any("警告" in text for text, _ in group.notices)
    group.notices.clear()
    await group.configure("blacklist", command_blacklist=command)
    assert await group.say(f"/{command}")
    assert len(group.notices) == 1 and "警告" in group.notices[0][0]


@pytest.mark.parametrize(
    "text",
    [
        "加微信领福利",
        "快来加 微 信",
        "加\u200b微\u2060信",
        "FREE  Money now",
        "ｆｒｅｅ money",
        "看 T.ME/Spam",
        "/checkin 加微信",
    ],
)
async def test_forbidden_content(group: Group, text: str):
    await group.configure(blocked_keywords="加微信\nfree money\nt.me/spam")
    assert await group.say(text)
    assert await group.warnings() == 1
    assert "禁止的内容" in group.notices[0][0]
    assert not any(word in group.notices[0][0].lower() for word in ("微信", "money"))


async def test_similar_content_is_allowed(group: Group):
    await group.configure(blocked_keywords="加微信\nfree money")
    for text in ("微信加我", "freemoney", "free\u3000of money"):
        assert not await group.say(text)
    assert await group.warnings() == 0


@pytest.mark.parametrize(
    "text",
    ["签到", "签到！", " 签 到 ~", "签到👍", "签到❤️", "签到签到", "签到，签到。", "Good Morning", "。。。", "👍👍👍", "1", "１"],
)  # fmt: skip
async def test_whole_message_is_forbidden(group: Group, text: str):
    await group.configure(blocked_messages="签到\ngood morning!\n。\n👍\n1")
    assert await group.say(text)
    assert await group.warnings() == 1
    async with async_session() as session:
        [record] = await session.scalars(select(ScoreRecord))
        assert record.detail.startswith("禁用消息「")


@pytest.mark.parametrize(
    "text",
    ["怎么签到", "怎么签到？", "签到有什么用", "今天签到了吗", "签到 冒泡", "好的。", "收到👍", "11", "10", "😀", "", "/签到", "/checkin", "/checkin@test_bot"],
)  # fmt: skip
async def test_talking_about_it_is_allowed(group: Group, text: str):
    """名单里的字只是消息的一部分时不算违规；指令由指令名单管理。"""
    await group.configure(blocked_messages="签到\n。\n👍\n1\ncheckin")
    await group.say(text)
    assert await group.warnings() == 0


async def test_picture_is_not_a_meaningless_message(group: Group):
    await group.configure(blocked_messages="签到")
    assert not await group.say("签到", media=MessageMediaPhoto())
    await group.configure(blocked_keywords="签到")
    assert await group.say("签到", media=MessageMediaPhoto())


async def test_link_preview_is_not_an_attachment(group: Group):
    """只发一条链接时，Telegram 会附上预览，仍然算整条消息。"""
    preview = MessageMediaWebPage(WebPageEmpty(1))
    await group.configure(blocked_messages="https://t.me/spam")
    assert await group.say("https://t.me/spam", media=preview)
    await group.configure(unscored_messages="https://t.me/spam")
    assert not await group.scores("https://t.me/spam", media=preview)


async def test_meaningless_messages_score_nothing_by_default(group: Group):
    for text in ("冒泡", "冒个泡", "好", "签到", "观看度", "签到！", "好好好"):
        assert not await group.scores(text), text
        assert not group.deleted
    for text in ("怎么签到", "好的", "签到 冒泡", "观看度怎么算"):
        assert await group.scores(text), text
    assert await group.scores("签到", media=MessageMediaPhoto())
    assert await group.warnings() == 0


async def test_unscored_messages_can_be_changed(group: Group):
    await group.configure(unscored_messages="打卡")
    assert not await group.scores("打卡")
    assert await group.scores("签到")

    # 清空后全部计分，重启也不会恢复默认名单
    await group.configure()
    ConfigRepository.cache.clear()
    async with async_session() as session:
        await ConfigRepository.load_all_to_cache(session)
    assert await group.scores("打卡")
    assert await group.scores("签到")


async def test_upgrade_keeps_the_former_list(group: Group):
    """旧版本的数据库没有这一项，启动时补上原来写在代码里的名单。"""
    ConfigRepository.cache.clear()
    async with async_session() as session:
        await session.execute(
            delete(BotConfiguration).where(
                BotConfiguration.key == "moderation:unscored_messages"
            )
        )
        await session.commit()
        await ConfigRepository.load_all_to_cache(session)
        saved = await session.get(BotConfiguration, "moderation:unscored_messages")
    assert saved is not None
    assert saved.value.splitlines() == ["冒泡", "冒个泡", "好", "签到", "观看度"]


async def test_unscored_messages_do_not_advance_the_games(group: Group):
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_CHAT_DROP_GAMES] = "true"
    bucket = get_or_create_chat_drop_state(group.env.app).get_topic_bucket(None)
    await group.configure(unscored_messages="打卡")
    await group.say("打卡")
    assert bucket.last_counted_user_id is None
    await group.say("打卡了吗")
    assert bucket.last_counted_user_id == MEMBER


async def test_blocked_beats_unscored(group: Group):
    await group.configure(unscored_messages="签到\n好", blocked_messages="签到")
    assert await group.say("签到")
    assert await group.warnings() == 1
    assert not await group.say("好")
    assert await group.warnings() == 1


async def test_unscored_messages_still_count_as_spam(group: Group):
    ConfigRepository.cache["points:spam_threshold"] = "3"
    for _ in range(4):
        await group.say("签到")
    assert await group.warnings() == 1


async def test_links_hidden_behind_text_are_checked(group: Group):
    await group.configure(blocked_keywords="t.me/spam")
    link = MessageEntityTextUrl(offset=0, length=2, url="https://t.me/spam?start=1")
    assert await group.say("点我", entities=[link])
    assert not await group.say(
        "点我", entities=[MessageEntityTextUrl(0, 2, "https://example.com")]
    )


async def test_formatting_does_not_hide_content(group: Group):
    """检查原始文字，而不是带有 Markdown 标记的文字。"""
    await group.configure(blocked_keywords="加微信")
    assert await group.say("加微信", entities=[MessageEntityBold(1, 1)])


async def test_editing_cannot_bypass_the_list(group: Group):
    await group.configure(blocked_keywords="加微信")
    assert not await group.say("你好")
    first = group.last_id
    assert await group.say("加微信", edit=first)
    assert await group.warnings() == 1
    # 同一条消息只警告一次
    await group.say("加微信！", edit=first)
    assert await group.warnings() == 1


async def test_old_message_is_not_punished_for_a_reaction(group: Group):
    assert not await group.say("加微信")
    await group.configure(blocked_keywords="加微信")
    assert not await group.say("加微信", edit=group.last_id, edit_hide=True)
    assert await group.warnings() == 0


async def test_whole_album_is_removed(group: Group):
    await group.configure(blocked_keywords="加微信")
    assert await group.say("加微信", grouped_id=5)
    assert await group.say("", grouped_id=5)
    assert not await group.say("", grouped_id=6)
    assert await group.warnings() == 1


async def test_who_is_exempt(group: Group):
    await group.configure("whitelist", blocked_keywords="加微信")
    for text in ("加微信", "/play@music_bot"):
        assert not await group.say(text, sender=ADMIN)
        # 匿名管理员
        assert not await group.say(text, sender=PeerChat(GROUP))
    # 关联频道自动转发到群里的帖子
    forward = MessageFwdHeader(
        date=utc_now(),
        from_id=PeerChannel(LINKED),
        saved_from_peer=PeerChannel(LINKED),
        saved_from_msg_id=3,
    )
    assert not await group.say("加微信", sender=PeerChannel(LINKED), fwd_from=forward)
    # 其他群和私聊不受限制
    assert not await group.say("加微信", chat=PeerChat(5))
    assert not await group.say("加微信", chat=PeerUser(MEMBER))
    assert group.notices == []


async def test_channel_identity_is_removed_without_warning(group: Group):
    """换成频道身份发言不能绕过名单，但没有可以警告的成员。"""
    await group.configure(blocked_keywords="加微信")
    assert await group.say("加微信", sender=PeerChannel(LINKED))
    forwarded = MessageFwdHeader(date=utc_now(), from_id=PeerChannel(LINKED))
    assert await group.say("加微信", sender=PeerChannel(LINKED), fwd_from=forwarded)
    assert group.notices == []


async def test_notices_do_not_flood_the_group(
    group: Group, monkeypatch: pytest.MonkeyPatch
):
    await group.configure(blocked_keywords="加微信")
    for _ in range(5):
        assert await group.say("加微信")
    assert await group.say("加微信", sender=OTHER)
    assert (await group.warnings(), await group.warnings(OTHER)) == (5, 1)
    assert len(group.notices) == 2  # 每人只显示一条
    later = moderation.time.monotonic() + moderation._NOTICE_SECONDS + 1
    monkeypatch.setattr(moderation, "time", SimpleNamespace(monotonic=lambda: later))
    await group.say("加微信")
    assert len(group.notices) == 3
    assert "**6**" in group.notices[-1][0]


async def test_notice_is_sent_to_the_same_topic(group: Group):
    await group.configure(blocked_keywords="加微信")
    topic = MessageReplyHeader(forum_topic=True, reply_to_msg_id=66)
    assert await group.say("加微信", reply_to=topic)
    assert group.notices[0][1] == 66


async def test_removed_message_earns_nothing(group: Group):
    await group.configure(blocked_keywords="加微信")
    ConfigRepository.cache[ConfigRepository.KEY_ENABLE_POINTS_CHAT] = "true"
    counts = group.env.app.state.message_tracker.message_counts
    await group.say("加微信")
    assert counts == {}
    await group.say("你好")
    assert counts == {MEMBER: 1}


@pytest.mark.parametrize(
    "switch", [ConfigRepository.KEY_ENABLE_POINTS, ConfigRepository.KEY_ENABLE_POINTS_WARN]
)  # fmt: skip
async def test_warning_without_penalty(group: Group, switch: str):
    ConfigRepository.cache[switch] = "false"
    await group.configure(blocked_keywords="加微信")
    assert await group.say("加微信")
    assert await group.warnings() == 1
    assert "积分" not in group.notices[0][0]
    async with async_session() as session:
        user = await session.get(TelegramUser, MEMBER)
        assert user is not None and user.score == 100


async def test_lists_are_cleaned_when_saved(group: Group, api: httpx2.AsyncClient):
    saved = await group.configure(
        "blacklist",
        command_blacklist="/Play, play\nskip@Bot，@Music_bot",
        command_whitelist="help",
        unscored_messages=" 好 \n好！\n\n冒泡",
        blocked_messages="签到\n\n 签到！\n。\n",
        blocked_keywords="  加微信 \n\n加 微 信\n\u200b\nFree money, now\n",
    )
    assert saved.json()["success"]
    config = (await api.get("/api/settings/system", headers=login(ADMIN))).json()
    assert config["command_filter_mode"] == "blacklist"
    assert config["command_blacklist"] == "play\nskip@bot\n@music_bot"
    assert config["command_whitelist"] == "help"
    assert config["unscored_messages"] == "好\n冒泡"
    assert config["blocked_messages"] == "签到\n。"
    assert config["blocked_keywords"] == "加微信\nFree money, now"


@pytest.mark.parametrize(
    ("lists", "problem"),
    [
        ({"command_blacklist": "play\nhttps://x.y"}, "无法识别的指令：https://x.y"),
        ({"command_whitelist": "@"}, "无法识别的指令"),
        ({"blocked_keywords": "长" * 101}, "最多 100 个字符"),
        ({"blocked_messages": "长" * 101}, "最多 100 个字符"),
        ({"unscored_messages": "长" * 101}, "最多 100 个字符"),
        (
            {"blocked_keywords": "\n".join(map(str, range(MAX_ENTRIES + 1)))},
            "最多 500 条",
        ),
    ],
)
async def test_invalid_lists_change_nothing(
    group: Group, lists: dict[str, str], problem: str
):
    await group.configure("blacklist", command_blacklist="skip")
    rejected = await group.configure("whitelist", **lists)
    assert rejected.status_code == 400 and problem in rejected.json()["detail"]
    config = ConfigRepository.get_group_filter_config()
    assert config["command_filter_mode"] == "blacklist"
    assert config["command_blacklist"] == "skip"


async def test_only_admins_can_change_the_lists(group: Group):
    fields = {"command_filter_mode": "off", **dict.fromkeys(LISTS, "")}
    response = await group.api.post(
        "/api/settings/system/group_filter", json=fields, headers=login(MEMBER)
    )
    assert response.status_code == 403


@pytest.mark.parametrize(
    ("name", "shown"),
    [("小明", "小明"), ("[小]`明`**x**", "［小］'明'*\u200b*x*\u200b*"), (False, "9"), ("  ", "9")],
)  # fmt: skip
async def test_warnings_show_the_name(
    group: Group, monkeypatch: pytest.MonkeyPatch, name: Any, shown: str
):
    """群里的提示显示昵称而不是 ID；查不到昵称时才用 ID 代替。"""
    telegram = group.env.app.state.telethon_client
    monkeypatch.setattr(telegram, "get_user_name", AsyncMock(return_value=name))
    target = SimpleNamespace(sender_id=MEMBER, sender=None, action=None)
    monkeypatch.setattr(telegram.client, "get_messages", AsyncMock(return_value=target))
    reply = MessageReplyHeader(reply_to_msg_id=1)
    link = f"[{shown}](tg://user?id=9)"

    await group.say("/warn", sender=ADMIN, reply_to=reply)
    assert f"用户 {link} 已被警告，当前警告次数: **1**" in group.notices[-1][0]
    await group.say("/change 5", sender=ADMIN, reply_to=reply)
    assert f"用户 {link} 的积分已修改" in group.notices[-1][0]

    await group.configure(blocked_messages="签到")
    await group.say("签到")
    assert f"用户 {link} 由于发送本群禁止的内容" in group.notices[-1][0]
    ConfigRepository.cache["points:spam_threshold"] = "1"
    await group.say("你好")
    await group.say("你好")
    assert f"用户 {link} 由于刷屏行为" in group.notices[-1][0]
    assert await group.warnings() == 3


async def test_spam_warning_still_works(group: Group):
    ConfigRepository.cache["points:spam_threshold"] = "3"
    for index in range(4):
        await group.say(f"消息 {index}")
    assert await group.warnings() == 1
    assert "刷屏行为" in group.notices[-1][0]


def test_long_messages_are_checked_quickly():
    """名单和消息都达到上限时，也不能让 Bot 停顿。"""
    entries = "\n".join(f"关键词{index}" for index in range(MAX_ENTRIES))
    ConfigRepository.cache["moderation:blocked_keywords"] = entries
    ConfigRepository.cache["moderation:blocked_messages"] = entries
    ConfigRepository.cache["moderation:unscored_messages"] = entries
    rules = current_rules()
    started = utc_now()
    for text in ("字 " * 2048, " " * 4096, "a" * 4096, "/" + "a" * 4095):
        assert not rules.check(text, own_commands=(), bot_name="")
        assert not rules.is_unscored(text)
    assert utc_now() - started < timedelta(seconds=0.5)


async def test_content_outside_the_text_is_checked(group: Group):
    """投票、内联 Bot 的按钮与名片同样会显示在群里。"""
    await group.configure(blocked_keywords="加微信\nt.me/spam")

    def styled(text: str) -> TextWithEntities:
        return TextWithEntities(text, [])

    def poll(question: str, *answers: str) -> MessageMediaPoll:
        options = [
            PollAnswer(styled(a), str(i).encode()) for i, a in enumerate(answers)
        ]
        content = Poll(1, styled(question), options, hash=0)  # type: ignore[arg-type]
        return MessageMediaPoll(content, PollResults())

    def button(text: str, url: str) -> ReplyInlineMarkup:
        link = KeyboardInlineButton(text=text, type=InlineButtonTypeUrl(url=url))
        return ReplyInlineMarkup([KeyboardInlineButtonRow([link])])

    def contact(name: str, vcard: str = "") -> MessageMediaContact:
        return MessageMediaContact("1", name, "", vcard, 5)

    assert await group.say("", media=poll("加微信领福利", "好", "不好"))
    assert await group.say("", media=poll("今晚看什么", "电影", "加 微 信"))
    assert await group.say("点我", reply_markup=button("进群", "https://t.me/spam"))
    assert await group.say("点我", reply_markup=button("加微信", "https://a.test"))
    assert await group.say("", media=contact("加微信"))
    assert await group.say("", media=contact("小明", "URL:https://t.me/spam"))
    assert await group.warnings() == 6

    assert not await group.say("", media=poll("今晚看什么", "电影", "剧集"))
    assert not await group.say("点我", reply_markup=button("官网", "https://a.test"))
    assert not await group.say("", media=contact("小明"))
