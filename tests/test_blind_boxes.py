"""盲盒：群里请求、扣分开盒、概率、发放失败退回、重启恢复与界面权限。"""

import asyncio
import json
from collections import Counter
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx2
import pytest
from pydantic import ValidationError
from sqlalchemy import NullPool, update
from sqlalchemy.ext.asyncio import create_async_engine
from telethon import errors

from bot.giveaways import blind_box_handler, blind_box_open_handler
from core.database import async_session
from core.time_utils import local_day_start_utc, utc_now
from jobs.giveaways import clean_blind_box, recover_giveaways
from models.blind_boxes import DEFAULT_BLIND_BOX_CONFIG, BlindBoxConfigDto
from models.orm import (
    ActiveCode,
    BlindBox,
    BoxPrizeKind,
    BoxStatus,
    MediaUser,
    ScoreReason,
    ScoreRecord,
    ServerInstance,
    TelegramUser,
)
from repositories.config_repo import ConfigRepository
from repositories.settings_schema import GAMES
from services.bot_commands import OWN_COMMANDS, describe_commands
from services.giveaways import blind_boxes
from services.giveaways.blind_boxes import BlindBoxService, draw
from services.giveaways.prizes import INTERRUPTED, UNAVAILABLE
from services.result import Result
from services.reward_service import CommunityRewardService
from services.server_service import ServerService
from services.settings_service import SettingsServices
from tests.deployment import Deployment
from tests.giveaways import (
    ADMIN,
    MEMBERS,
    Dms,
    cards,
    click,
    fetch,
    fetch_all,
    scores,
)
from tests.support import AppEnv, login

EMPTY = {"kind": "empty"}
POINTS = {"kind": "points", "min_amount": 30, "max_amount": 30}
EXTEND = {"kind": "extend", "min_amount": 7, "max_amount": 7}
API = "/api/miniapp/blind_boxes"


def build_config(*prizes: dict[str, Any], **changes: Any) -> BlindBoxConfigDto:
    blank = {"weight": 1, "min_amount": 0, "max_amount": 0, "server_id": None}
    fixed = {"enabled": True, "points_mode": "fixed"}
    config = DEFAULT_BLIND_BOX_CONFIG.model_dump() | fixed | changes
    if prizes:
        config["prizes"] = [blank | prize for prize in prizes]
    return BlindBoxConfigDto.model_validate(config)


async def configure(env: AppEnv, *prizes: dict[str, Any], **changes: Any) -> Result:
    async with async_session() as session:
        return await SettingsServices(env.app, session).update_blind_box_config(
            build_config(*prizes, **changes)
        )


def always(monkeypatch: pytest.MonkeyPatch, kind: str) -> None:
    """固定开出指定的内容；真实抽取由概率测试覆盖。"""
    monkeypatch.setattr(
        blind_boxes,
        "draw",
        lambda options: draw([item for item in options if item.prize.kind == kind]),
    )


async def request(env: AppEnv, user_id: int = 100, topic_id: int | None = None) -> Any:
    async with async_session() as session:
        refusal = await BlindBoxService(env.app, session).request(
            user_id, topic_id=topic_id
        )
    await env.settle()
    return refusal


async def open_box(env: AppEnv, box_id: int = 1, user_id: int = 100) -> Result:
    async with async_session() as session:
        result = await BlindBoxService(env.app, session).open(box_id, user_id)
    await env.settle()
    return result


async def play(env: AppEnv, user_id: int = 100) -> Result:
    """请求并打开一个盲盒。"""
    assert await request(env, user_id) is None
    return await open_box(env, len(await fetch_all(BlindBox)), user_id)


async def set_box(box_id: int = 1, **values: Any) -> None:
    async with async_session() as session:
        await session.execute(
            update(BlindBox).where(BlindBox.id == box_id).values(**values)
        )
        await session.commit()


async def records(user_id: int = 100) -> list[tuple[str, int]]:
    return [
        (record.reason, record.delta)
        for record in await fetch_all(ScoreRecord)
        if record.user_id == user_id
    ]


def deleted(env: AppEnv) -> list[int]:
    return [
        message_id
        for call, args, _ in env.telegram.calls
        if call == "delete_messages"
        for message_id in args[1]
    ]


# 请求与打开


async def test_disabled_by_default(group: AppEnv):
    config = ConfigRepository.get_blind_box_config()
    assert not config.enabled
    assert await request(group) == "盲盒没有开放。"
    async with async_session() as session:
        await ConfigRepository.load_all_to_cache(session)
    assert ConfigRepository.get_blind_box_config() == config

    await configure(group)
    async with async_session() as session:
        await ConfigRepository(session).set_settings(
            ConfigRepository.KEY_ENABLE_POINTS, "false"
        )
    assert await request(group) == "盲盒没有开放。"
    assert await fetch_all(BlindBox) == []


async def test_points_are_charged_only_when_opened(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    await configure(group, POINTS, EMPTY)
    always(monkeypatch, "points")
    assert await request(group, topic_id=7) is None
    assert await scores(100) == [100]
    [(text, buttons)] = cards(group, "send_message")
    assert "请求了一个盲盒" in text
    assert "20 积分" in text
    assert buttons[0][0].type.data == b"blind_box:1"
    assert group.telegram.calls[0][2]["reply_to"] == 7

    result = await open_box(group)
    assert (result.success, result.message) == (True, "🎉 开出 30 积分")
    assert await scores(100) == [110]
    assert await records() == [("blind_box", -20), ("blind_box_prize", 30)]
    [(text, buttons)] = cards(group, "edit_message")
    assert "打开了盲盒" in text
    assert "开出 30 积分" in text
    assert buttons is None

    again = await open_box(group)
    assert not again.success
    assert "已经失效" in again.message
    assert await scores(100) == [110]


async def test_only_the_requester_can_open(group: AppEnv):
    await configure(group, POINTS)
    assert await request(group) is None
    refused = await open_box(group, user_id=101)
    assert "别人的盲盒" in refused.message
    assert (await fetch(BlindBox)).status == BoxStatus.WAITING
    assert await scores(100, 101) == [100, 100]


async def test_empty_and_penalty(group: AppEnv, monkeypatch: pytest.MonkeyPatch):
    penalty = {"kind": "penalty", "min_amount": 95, "max_amount": 95}
    await configure(group, POINTS, EMPTY, penalty)
    always(monkeypatch, "empty")
    assert "空盒" in (await play(group)).message
    assert await scores(100) == [80]
    # 扣分最多扣到 0
    always(monkeypatch, "penalty")
    assert "扣 95 积分" in (await play(group)).message
    assert await scores(100) == [0]


async def test_not_enough_points(group: AppEnv):
    await configure(group, POINTS, price=101)
    assert "需要 101 积分，您有 100 积分" in await request(group)
    await configure(group, POINTS, price=60)
    assert await request(group) is None
    async with async_session() as session:
        await session.execute(
            update(TelegramUser).where(TelegramUser.id == 100).values(score=59)
        )
        await session.commit()
    assert "积分不足" in (await open_box(group)).message
    assert await scores(100) == [59]
    assert (await fetch(BlindBox)).status == BoxStatus.WAITING


async def test_changed_price_requires_a_new_request(group: AppEnv):
    """内容总是按最新的设置，因此提高价格后不能再按卡片上的旧价格打开。"""
    await configure(group, POINTS, price=20)
    assert await request(group) is None
    await configure(group, POINTS, price=90)
    refused = await open_box(group)
    assert "已改为 90 积分" in refused.message
    assert await scores(100) == [100]
    assert await fetch_all(BlindBox) == []
    assert deleted(group) == [1]
    assert await request(group) is None
    assert (await open_box(group, 1)).success
    assert await scores(100) == [40]


async def test_daily_limit(group: AppEnv):
    await configure(group, POINTS, daily_limit=2)
    assert (await play(group)).success
    assert await request(group) is None
    assert "先打开它" in await request(group)
    assert (await open_box(group, 2)).success
    assert "每天最多开 2 次" in await request(group)
    # 别人不受影响，昨天开的不计入
    assert (await play(group, 101)).success
    await set_box(1, opened_at=local_day_start_utc() - timedelta(seconds=1))
    assert (await play(group)).success

    await set_box(1, opened_at=utc_now())
    await configure(group, POINTS, daily_limit=0)
    assert (await play(group)).success


async def test_limit_is_checked_again_when_opening(group: AppEnv):
    await configure(group, POINTS, daily_limit=1)
    assert await request(group) is None
    await set_box(1, created_at=utc_now() - timedelta(minutes=6))
    assert await request(group) is None
    await set_box(1, created_at=utc_now())
    assert (await open_box(group, 1)).success
    refused = await open_box(group, 2)
    assert "每天最多开 1 次" in refused.message
    assert await scores(100) == [110]


async def test_unopened_boxes_expire(group: AppEnv):
    await configure(group, POINTS)
    assert await request(group) is None
    message_id = (await fetch(BlindBox)).message_id
    assert set(group.scheduler.jobs) == {"blind_box_1"}
    await set_box(created_at=utc_now() - timedelta(minutes=5))
    assert "已经失效" in (await open_box(group)).message
    await clean_blind_box(group.app, 1)
    assert await fetch_all(BlindBox) == []
    assert deleted(group) == [message_id]
    assert await scores(100) == [100]


async def test_results_are_removed_from_the_group(group: AppEnv):
    await configure(group, POINTS, keep_minutes=5)
    await play(group)
    message_id = (await fetch(BlindBox)).message_id
    # 还没到时间，或设置为一直保留时不删除
    await clean_blind_box(group.app, 1)
    await set_box(opened_at=utc_now() - timedelta(minutes=5))
    await configure(group, POINTS, keep_minutes=0)
    await clean_blind_box(group.app, 1)
    assert deleted(group) == []
    await configure(group, POINTS, keep_minutes=5)
    await clean_blind_box(group.app, 1)
    assert deleted(group) == [message_id]
    box = await fetch(BlindBox)
    assert (box.status, box.message_id) == (BoxStatus.OPENED, None)


async def test_failed_card_is_not_kept(group: AppEnv, monkeypatch: pytest.MonkeyPatch):
    await configure(group, POINTS)
    monkeypatch.setattr(blind_boxes, "send_to_group", AsyncMock(return_value=None))
    assert "没能发出" in await request(group)
    assert await fetch_all(BlindBox) == []


async def test_card_problems_do_not_undo_the_result(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    await configure(group, POINTS)
    assert await request(group) is None
    failure = AsyncMock(side_effect=errors.MessageIdInvalidError(None))
    monkeypatch.setattr(group.telegram, "edit_message", failure, raising=False)
    assert (await open_box(group)).success
    failure.assert_awaited_once()
    assert await scores(100) == [110]


async def test_closing_stops_opening(group: AppEnv):
    await configure(group, POINTS)
    assert await request(group) is None
    await configure(group, POINTS, enabled=False)
    assert (await open_box(group)).message == "盲盒已经关闭。"
    assert await scores(100) == [100]


# 概率


def options(*prizes: dict[str, Any]) -> list[Any]:
    return [blind_boxes._Option(item, "") for item in build_config(*prizes).prizes]


def test_draw_follows_the_weights():
    pool = options(
        {"kind": "points", "weight": 60, "min_amount": 1, "max_amount": 3},
        {"kind": "empty", "weight": 30},
        {"kind": "penalty", "weight": 10, "min_amount": 5, "max_amount": 5},
    )
    results = [draw(pool) for _ in range(20_000)]
    counts = Counter(result.kind for result in results)
    for kind, share in (("points", 0.6), ("empty", 0.3), ("penalty", 0.1)):
        assert counts[BoxPrizeKind(kind)] / len(results) == pytest.approx(
            share, abs=0.02
        )
    amounts = Counter(result.amount for result in results if result.kind == "points")
    assert set(amounts) == {1, 2, 3}
    assert min(amounts.values()) > 3000


async def test_odds_shown_match_what_can_be_won(
    group: AppEnv, api: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    server_id, _ = await group.add_media_server("emby", name="主服")
    await group.add_account(101, server_id, "m")
    code = {"kind": "signup_code", "weight": 1, "server_id": server_id}
    await configure(
        group,
        POINTS | {"weight": 2},
        EXTEND | {"weight": 4},
        code,
        EMPTY | {"weight": 1},
        show_odds=True,
    )

    async def odds(user_id: int) -> list[tuple[str, float, str]]:
        page = await api.get(API, headers=login(user_id))
        return [tuple(item.values()) for item in page.json()["odds"]]

    assert await odds(100) == [
        ("30 积分", 50.0, ""),
        ("延长有效期 7 天", 0.0, "需要有媒体账号"),
        ("主服 注册码", 25.0, ""),
        ("空盒", 25.0, ""),
    ]
    assert [percent for _, percent, _ in await odds(101)] == [25.0, 50.0, 12.5, 12.5]

    seen: list[set[str]] = []
    real = blind_boxes.draw

    def spy(pool: Any) -> Any:
        seen.append({item.prize.kind for item in pool})
        return real(pool)

    monkeypatch.setattr(blind_boxes, "draw", spy)
    await play(group, 100)
    await play(group, 101)
    assert seen == [
        {"points", "signup_code", "empty"},
        {"points", "extend", "signup_code", "empty"},
    ]

    async with async_session() as session:
        await session.execute(update(ServerInstance).values(is_enabled=False))
        await session.commit()
    assert "主服 注册码" not in [label for label, _, _ in await odds(100)]


async def test_contents_are_private_unless_published(
    group: AppEnv, api: httpx2.AsyncClient
):
    async def read(user_id: int) -> tuple[list[str], str, bool]:
        page = (await api.get(API, headers=login(user_id))).json()
        labels = [item["label"] for item in page["odds"]]
        return labels, page["risk"], page["is_odds_public"]

    penalty = {"kind": "penalty", "min_amount": 2, "max_amount": 9}
    everything = ["30 积分", "空盒", "扣 2～9 积分"]
    risk = "可能开出空盒，也可能倒扣积分。"

    await configure(group, POINTS, EMPTY, penalty)
    assert await read(100) == ([], risk, False)
    assert await read(ADMIN) == (everything, risk, False)
    # 成员的整个响应里都不能带出内容
    raw = (await api.get(API, headers=login(100))).text
    assert "30 积分" not in raw and "percent" not in raw
    assert await request(group) is None
    card = cards(group, "send_message")[-1][0]
    assert risk in card and "内容和概率" not in card and "30 积分" not in card

    await configure(group, POINTS, EMPTY, penalty, show_odds=True)
    assert await read(100) == (everything, risk, True)
    assert await request(group, 101) is None
    assert f"{risk}内容和概率见小程序「盲盒」。" in cards(group, "send_message")[-1][0]


@pytest.mark.parametrize(
    ("blanks", "risk"),
    [
        ((), ""),
        ((EMPTY,), "可能开出空盒。"),
        (({"kind": "penalty", "min_amount": 1, "max_amount": 1},), "可能倒扣积分。"),
    ],
)
async def test_risk_is_always_shown(
    group: AppEnv, api: httpx2.AsyncClient, blanks: tuple[dict[str, Any]], risk: str
):
    await configure(group, POINTS, *blanks)
    page = (await api.get(API, headers=login(100))).json()
    assert page["risk"] == risk
    assert await request(group) is None
    assert cards(group, "send_message")[-1][0].endswith(
        f"5 分钟内有效。\n{risk}".rstrip()
    )


async def test_settings_saved_before_the_switch_existed(group: AppEnv):
    saved = build_config(POINTS, price=77).model_dump()
    del saved["show_odds"], saved["points_mode"]
    async with async_session() as session:
        await ConfigRepository(session).set_settings(
            ConfigRepository.KEY_BLIND_BOX, json.dumps(saved)
        )
    config = ConfigRepository.get_blind_box_config()
    assert (config.enabled, config.price, config.show_odds) == (True, 77, False)
    # 以前填写的都是积分，不能当成百分比
    assert config.in_points(1000) == config


async def test_prizes_are_valued_at_exchange_prices(
    group: AppEnv, api: httpx2.AsyncClient
):
    async def read() -> dict[str, Any]:
        path = "/api/settings/system/blind_box/values"
        assert (await api.get(path, headers=login(100))).status_code == 403
        return (await api.get(path, headers=login(ADMIN))).json()

    async def change(server_id: int, **values: Any) -> None:
        async with async_session() as session:
            await session.execute(
                update(ServerInstance)
                .where(ServerInstance.id == server_id)
                .values(**values)
            )
            await session.commit()

    async def save(key: str, value: str) -> None:
        async with async_session() as session:
            await ConfigRepository(session).set_settings(key, value)

    await configure(group, POINTS, price=5)
    await save("points:renew_mode", "fixed")
    await save("points:renew_fixed", "120")
    assert await read() == {
        "code": 120,
        "extend": [],
        "traffic": [],
        "recommended": DEFAULT_BLIND_BOX_CONFIG.model_dump(),
    }

    limited = {"enable_traffic": True, "traffic_quota_bytes": 10**12}
    monthly, _ = await group.add_media_server("emby", name="月付")
    quarterly, _ = await group.add_media_server("jellyfin", name="季付")
    disabled, _ = await group.add_media_server("emby", name="停用")
    await change(
        monthly,
        registration_expiry_months=1,
        traffic_pack_points_mode="fixed",
        traffic_pack_points_fixed=35,
        **limited,
    )
    await change(
        quarterly,
        registration_expiry_months=3,
        traffic_pack_points_mode="ratio",
        traffic_pack_points_ratio=0.5,
        **limited,
    )
    await change(disabled, is_enabled=False, **limited)
    await save("traffic:enable", "true")
    values = await read()
    assert values["extend"] == pytest.approx([4, 120 / 90])
    assert values["traffic"] == [35, 60]

    # 不限流量的服务器不发流量包；限时折扣不影响估算
    await change(monthly, traffic_quota_bytes=0)
    await save("points:discount_enabled", "true")
    await save("points:discount_rate", "0.5")
    end_at = int((utc_now() + timedelta(hours=1)).timestamp())
    await save("points:discount_end_at", str(end_at))
    for scope in ("renew", "generate_code", "traffic_pack"):
        await save(f"points:discount_apply_{scope}", "true")
    assert ConfigRepository.get_points_discount_snapshot().active
    values = await read()
    assert (values["code"], values["traffic"]) == (120, [60])

    # 没有续期价格时无法换算
    await save("points:renew_fixed", "0")
    values = await read()
    assert (values["code"], values["extend"]) == (0, [])


# 按续期价格的比例


async def set_renew_score(value: int) -> None:
    async with async_session() as session:
        repo = ConfigRepository(session)
        await repo.set_settings("points:renew_mode", "fixed")
        await repo.set_settings("points:renew_fixed", str(value))


def test_defaults_follow_the_renewal_price():
    def read(renew_score: int) -> tuple[int, list[tuple[int, int]]]:
        config = DEFAULT_BLIND_BOX_CONFIG.in_points(renew_score)
        return config.price, [
            (prize.min_amount, prize.max_amount) for prize in config.prizes
        ]

    small = [(20, 20), (21, 30), (40, 60), (10, 19)]
    big = [(200, 200), (210, 300), (400, 600), (100, 190)]
    assert read(100) == (20, [*small, (0, 0), (5, 10)])
    assert read(1000) == (200, [*big, (0, 0), (50, 100)])
    # 很低时不会变成 0 分，空盒仍然没有数量
    assert read(3) == (1, [(1, 1)] * 4 + [(0, 0), (1, 1)])
    # 其他奖品的数量不是积分，不能跟着变
    other = build_config(POINTS, EXTEND, points_mode="ratio").in_points(1000)
    assert [prize.max_amount for prize in other.prizes] == [300, 7]


@pytest.mark.parametrize("renew_score", [*range(100, 301), 555, 999, 1000])
def test_defaults_are_worth_opening(renew_score: int):
    """默认配置回本的概率最高，其次是赚，亏最低；平均不亏，也不会多发太多积分。"""
    config = DEFAULT_BLIND_BOX_CONFIG.in_points(renew_score)
    total = sum(prize.weight for prize in config.prizes)
    average = win = even = lose = 0.0
    for prize in config.prizes:
        share = prize.weight / total
        sign = {"points": 1, "penalty": -1}.get(prize.kind, 0)
        gains = [
            sign * amount for amount in range(prize.min_amount, prize.max_amount + 1)
        ]
        average += share * sum(gains) / len(gains)
        win += share * sum(gain > config.price for gain in gains) / len(gains)
        even += share * sum(gain == config.price for gain in gains) / len(gains)
        lose += share * sum(gain < config.price for gain in gains) / len(gains)
    assert even > win > lose
    assert config.price <= average <= config.price * 1.05


async def test_price_and_prizes_scale_together(
    group: AppEnv, api: httpx2.AsyncClient, monkeypatch: pytest.MonkeyPatch
):
    always(monkeypatch, "points")
    await configure(group, POINTS, EMPTY, points_mode="ratio", show_odds=True)

    async def read() -> tuple[int, str]:
        page = (await api.get(API, headers=login(100))).json()
        return page["price"], page["odds"][0]["label"]

    await set_renew_score(100)
    assert await read() == (20, "30 积分")
    await set_renew_score(250)
    assert await read() == (50, "75 积分")
    assert await request(group) is None
    assert "打开需要 50 积分" in cards(group, "send_message")[-1][0]
    assert (await open_box(group)).success
    box = await fetch(BlindBox)
    assert (box.price, box.label, await scores(100)) == (50, "75 积分", [125])

    # 积分不足按折算后的价格判断
    await set_renew_score(1000)
    assert "打开需要 200 积分，您有 125 积分" in str(await request(group))


async def test_price_follows_members_points(group: AppEnv, api: httpx2.AsyncClient):
    """续期价格取成员积分的中位数时，积分普遍变多，盲盒也一起变贵。"""
    await configure(group, POINTS, points_mode="ratio")

    async def read() -> int:
        return (await api.get(API, headers=login(100))).json()["price"]

    assert await read() == 20
    async with async_session() as session:
        await session.execute(update(TelegramUser).values(score=600))
        await session.commit()
    assert await read() == 120


@pytest.mark.parametrize(
    ("renew_score", "is_accepted"), [(1040, True), (960, True), (1100, False)]
)
async def test_small_price_changes_keep_the_card(
    group: AppEnv,
    monkeypatch: pytest.MonkeyPatch,
    renew_score: int,
    is_accepted: bool,
):
    always(monkeypatch, "points")
    async with async_session() as session:
        await session.execute(update(TelegramUser).values(score=500))
        await session.commit()
    await set_renew_score(1000)
    await configure(group, POINTS, points_mode="ratio")
    assert await request(group) is None
    await set_renew_score(renew_score)
    result = await open_box(group)
    assert result.success is is_accepted
    if is_accepted:  # 扣除的是卡片上写明的价格
        assert await scores(100) == [500 - 200 + renew_score * 30 // 100]
    else:
        assert "已改为 220 积分" in result.message
        assert await scores(100) == [500]


async def test_percentages_are_checked(group: AppEnv):
    for changes in (
        {"price": 1001},
        {"prizes": [POINTS | {"weight": 1, "max_amount": 1001, "server_id": None}]},
    ):
        with pytest.raises(ValidationError, match="1000%"):
            build_config(points_mode="ratio", **changes)
    assert build_config(price=1001).price == 1001

    await set_renew_score(0)
    refused = await configure(group, POINTS, points_mode="ratio")
    assert not refused.success and "续期现在不需要积分" in refused.message
    assert (await configure(group, POINTS, points_mode="ratio", enabled=False)).success
    assert (await configure(group, POINTS)).success


async def test_nothing_to_win(group: AppEnv):
    penalty = {"kind": "penalty", "min_amount": 1, "max_amount": 1}
    for prizes in ((EXTEND,), (EXTEND, EMPTY, penalty)):
        await configure(group, *prizes)
        assert "没有您能开出的奖品" in await request(group)
    assert await fetch_all(BlindBox) == []

    # 请求之后才失去媒体账号的，同样不能只剩下空盒还扣积分
    await configure(group, POINTS, EMPTY)
    assert await request(group) is None
    await configure(group, EXTEND, EMPTY)
    assert "没有您能开出的奖品" in (await open_box(group)).message
    assert await scores(100) == [100]


@pytest.mark.parametrize(
    "prizes",
    [
        [],
        [EMPTY],
        [EMPTY, {"kind": "penalty", "min_amount": 1, "max_amount": 1}],
        [POINTS | {"weight": 0}],
        [POINTS | {"min_amount": 31}],
        [POINTS | {"min_amount": 0}],
        [EXTEND | {"max_amount": 366}],
        [{"kind": "signup_code"}],
        [{"kind": "custom"}],
    ],
)
def test_invalid_contents_are_refused(prizes: list[dict[str, Any]]):
    blank = {"weight": 1, "min_amount": 0, "max_amount": 0, "server_id": None}
    config = DEFAULT_BLIND_BOX_CONFIG.model_dump()
    config["prizes"] = [blank | prize for prize in prizes]
    with pytest.raises(ValidationError):
        BlindBoxConfigDto.model_validate(config)


# 发放奖品


async def test_codes_are_sent_privately(
    group: AppEnv, dms: Dms, api: httpx2.AsyncClient
):
    server_id, _ = await group.add_media_server("emby", name="主服")
    await configure(group, {"kind": "renew_code", "server_id": server_id})
    result = await play(group)
    [code] = await fetch_all(ActiveCode)
    assert (code.type, code.server_id) == ("renew", server_id)
    assert "主服 续期码" in result.message
    assert code.code in dms[100][0]
    public = str(group.telegram.calls) + result.message
    assert code.code not in public

    path = f"{API}/1/code"
    assert (await api.get(path, headers=login(100))).json()["code"] == code.code
    for user_id in (101, ADMIN):
        assert (await api.get(path, headers=login(user_id))).status_code == 400
    page = await api.get(API, headers=login(100))
    assert page.json()["items"][0]["has_code"] is True
    assert code.code not in page.text


async def test_refused_opening_creates_no_code(group: AppEnv):
    server_id, _ = await group.add_media_server("emby")
    await configure(
        group, {"kind": "renew_code", "server_id": server_id}, daily_limit=1
    )
    assert await request(group) is None
    await set_box(1, created_at=utc_now() - timedelta(minutes=6))
    assert await request(group) is None
    assert (await open_box(group, 2)).success
    await set_box(1, created_at=utc_now())
    assert not (await open_box(group, 1)).success
    assert len(await fetch_all(ActiveCode)) == 1


async def test_account_prize(group: AppEnv):
    server_id, _ = await group.add_media_server("emby")
    await group.add_account(100, server_id, "m")
    before = (await fetch_all(MediaUser))[0].expires_at
    await configure(group, EXTEND)
    result = await play(group)
    assert result.message == "🎉 开出 延长有效期 7 天"
    assert (await fetch_all(MediaUser))[0].expires_at - before == timedelta(days=7)
    box = await fetch(BlindBox)
    assert box.status == BoxStatus.OPENED
    assert box.detail
    assert await scores(100) == [80]


async def test_undelivered_prize_is_refunded(
    group: AppEnv, monkeypatch: pytest.MonkeyPatch
):
    server_id, _ = await group.add_media_server("emby")
    await group.add_account(100, server_id, "m")
    await configure(group, EXTEND, daily_limit=1)
    monkeypatch.setattr(
        CommunityRewardService, "grant_extend", AsyncMock(return_value=None)
    )
    result = await play(group)
    assert "已退回 20 积分" in result.message
    box = await fetch(BlindBox)
    assert (box.status, box.detail) == (BoxStatus.REFUNDED, UNAVAILABLE)
    assert await scores(100) == [100]
    assert await records() == [("blind_box", -20), ("blind_box", 20)]
    # 退回的不占用当天次数
    assert await request(group) is None


async def test_interrupted_prize_waits_for_an_admin(
    group: AppEnv,
    dms: Dms,
    api: httpx2.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
):
    server_id, _ = await group.add_media_server("emby")
    await group.add_account(100, server_id, "m")
    before = (await fetch_all(MediaUser))[0].expires_at
    await configure(group, EXTEND)
    alerts = AsyncMock()
    monkeypatch.setattr(blind_boxes, "emit_notification_safely", alerts)
    with monkeypatch.context() as patch:
        failure = AsyncMock(side_effect=RuntimeError("断开"))
        patch.setattr(CommunityRewardService, "grant_extend", failure)
        assert "等待管理员核对" in (await play(group)).message
    alerts.assert_awaited_once()
    assert "'blind_box:1'" in str(alerts.await_args)
    # 不确定是否已经生效，因此既不退回也不自动重发
    assert await scores(100) == [80]
    mine = (await api.get(API, headers=login(100))).json()
    assert mine["failures"] == []
    assert (mine["items"][0]["status"], mine["items"][0]["detail"]) == ("failed", "")
    [failed] = (await api.get(API, headers=login(ADMIN))).json()["failures"]
    assert (failed["user_id"], failed["detail"]) == (100, INTERRUPTED)

    path = f"{API}/1/retry"
    assert (await api.post(path, headers=login(100))).status_code == 403
    assert (await api.post(path, headers=login(ADMIN))).status_code == 200
    assert (await fetch_all(MediaUser))[0].expires_at - before == timedelta(days=7)
    assert "开出 延长有效期 7 天" in cards(group, "edit_message")[-1][0]
    for action in ("retry", "delivered"):
        again = await api.post(f"{API}/1/{action}", headers=login(ADMIN))
        assert again.status_code == 400
    assert (await fetch_all(MediaUser))[0].expires_at - before == timedelta(days=7)


async def test_admin_can_confirm_delivery(group: AppEnv, api: httpx2.AsyncClient):
    await configure(group, POINTS)
    await play(group)
    await set_box(status=BoxStatus.FAILED, kind="extend", label="延长有效期 7 天")
    path = f"{API}/1/delivered"
    assert (await api.post(path, headers=login(100))).status_code == 403
    assert (await api.post(path, headers=login(ADMIN))).status_code == 200
    assert (await fetch(BlindBox)).status == BoxStatus.OPENED
    assert await scores(100) == [110]


async def test_restart(group: AppEnv, monkeypatch: pytest.MonkeyPatch):
    await configure(group, POINTS, keep_minutes=5)
    alerts = AsyncMock()
    monkeypatch.setattr(blind_boxes, "emit_notification_safely", alerts)
    await play(group, 100)
    await play(group, 101)
    assert await request(group, 102) is None
    await set_box(1, status=BoxStatus.DELIVERING, kind="extend")
    group.scheduler.jobs.clear()
    await recover_giveaways(group.app)
    await group.settle()
    failed = await fetch(BlindBox)
    assert (failed.status, failed.detail) == (BoxStatus.FAILED, INTERRUPTED)
    alerts.assert_awaited_once()
    jobs = set(group.scheduler.jobs)
    assert jobs == {"blind_box_1", "blind_box_2", "blind_box_3"}
    assert "等待管理员核对" in str(cards(group, "edit_message"))
    # 卡片一直保留时，更新过的不再每次启动都编辑一遍
    await configure(group, POINTS, keep_minutes=0)
    for _ in range(2):
        group.telegram.calls.clear()
        await recover_giveaways(group.app)
        await group.settle()
    assert [args[1] for call, args, _ in group.telegram.calls] == [failed.message_id], (
        "只有等待核对的还会变化"
    )
    # 再次重启不重复提醒
    await recover_giveaways(group.app)
    await group.settle()
    alerts.assert_awaited_once()


# 指令、按钮与小程序


def message(chat_id: int = -1001, sender_id: int = 100) -> Any:
    reply = SimpleNamespace(delete=AsyncMock())
    return SimpleNamespace(
        chat_id=chat_id,
        sender_id=sender_id,
        message=SimpleNamespace(reply_to=None),
        reply=AsyncMock(return_value=reply),
        respond=AsyncMock(return_value=reply),
    )


async def test_command(group: AppEnv, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("bot.utils._delayed_delete", AsyncMock())

    async def say(**fields: Any) -> str:
        event = message(**fields)
        await blind_box_handler(group.app, event)
        await group.settle()
        return str(event.reply.await_args or event.respond.await_args or "")

    assert "box" in OWN_COMMANDS
    assert "盲盒没有开放" in await say()
    assert "/box" not in describe_commands(is_admin=False)
    await configure(group, POINTS)
    assert "/box - 花积分开盲盒" in describe_commands(is_admin=False)
    assert "请在群组内发送" in await say(chat_id=100)
    assert "个人身份" in await say(sender_id=-1001)
    assert await fetch_all(BlindBox) == []
    assert await say() == ""
    assert "先打开它" in await say()
    assert "别人的盲盒" in await click(blind_box_open_handler, group, 101)
    assert "开出 30 积分" in await click(blind_box_open_handler, group, 100)
    assert "已经失效" in await click(blind_box_open_handler, group, 100, 9)


async def test_card_escapes_names(group: AppEnv, monkeypatch: pytest.MonkeyPatch):
    await configure(group, POINTS)
    name = AsyncMock(return_value="**[x](https://a.test)`")
    monkeypatch.setattr(blind_boxes, "get_member_name", name)
    await play(group)
    for call in ("send_message", "edit_message"):
        [(text, _)] = cards(group, call)
        assert "[x](https" not in text


async def test_page_and_entry(group: AppEnv, api: httpx2.AsyncClient):
    async def shows(user_id: int) -> bool:
        me = await api.get("/api/miniapp/me", headers=login(user_id))
        return me.json()["show_blind_boxes"]

    assert not await shows(100)
    await configure(group, POINTS, price=30, daily_limit=1)
    assert await shows(100)
    await play(group)
    page = (await api.get(API, headers=login(100))).json()
    assert page["refusal"] == "每天最多开 1 次，请明天再来。"
    assert (page["price"], page["opened_today"], page["score"]) == (30, 1, 100)
    [item] = page["items"]
    assert (item["label"], item["price"], item["status"]) == ("30 积分", 30, "opened")
    assert (await api.get(API, headers=login(101))).json()["items"] == []
    # 关闭后仍能查看打开过的盲盒
    await configure(group, POINTS, enabled=False)
    assert await shows(100)
    assert not await shows(101)


async def test_settings_are_saved(group: AppEnv, api: httpx2.AsyncClient):
    path = "/api/settings/system"
    current = (await api.get(path, headers=login(ADMIN))).json()["blind_box"]
    assert current == DEFAULT_BLIND_BOX_CONFIG.model_dump()
    server_id, _ = await group.add_media_server("emby")
    changed = build_config(
        POINTS, {"kind": "signup_code", "server_id": server_id}, price=5
    ).model_dump()
    refused = await api.post(f"{path}/blind_box", json=changed, headers=login(100))
    assert refused.status_code == 403
    saved = await api.post(f"{path}/blind_box", json=changed, headers=login(ADMIN))
    assert saved.status_code == 200, saved.text
    current = (await api.get(path, headers=login(ADMIN))).json()["blind_box"]
    assert current == changed

    async def turn_traffic(state: str) -> None:
        async with async_session() as session:
            await ConfigRepository(session).set_settings("traffic:enable", state)

    # 关闭流量统计后不能放流量包，已经放进去的也不再开出
    traffic = {"kind": "traffic", "min_amount": 50, "max_amount": 50}
    with_traffic = build_config(POINTS, traffic, show_odds=True).model_dump()
    await turn_traffic("false")
    refused = await api.post(
        f"{path}/blind_box", json=with_traffic, headers=login(ADMIN)
    )
    assert "流量统计已关闭" in refused.text
    await turn_traffic("true")
    saved = await api.post(f"{path}/blind_box", json=with_traffic, headers=login(ADMIN))
    assert saved.status_code == 200
    odds = (await api.get(API, headers=login(100))).json()["odds"]
    assert [(item["label"], item["percent"]) for item in odds] == [
        ("30 积分", 100.0),
        ("流量包 0.5 份", 0.0),
    ]
    await turn_traffic("false")
    odds = (await api.get(API, headers=login(100))).json()["odds"]
    assert [item["label"] for item in odds] == ["30 积分"]

    changed["prizes"][1]["server_id"] = 99
    refused = await api.post(f"{path}/blind_box", json=changed, headers=login(ADMIN))
    assert refused.status_code == 400
    assert "媒体服务器" in refused.text


async def test_concurrent_clicks_on_every_database(
    deployment: Deployment, monkeypatch: pytest.MonkeyPatch
):
    """连续点击与同时打开多个盲盒时，不会多扣、多发或突破每日上限。"""
    deployment.alembic("upgrade", "head")
    url = deployment.database_url or (
        f"sqlite+aiosqlite:///{deployment.directory / 'tellymeta.db'}"
    )
    engine = create_async_engine(url, poolclass=NullPool)
    async_session.configure(bind=engine)
    config = build_config(POINTS, daily_limit=2)
    monkeypatch.setattr(ConfigRepository, "get_blind_box_config", lambda: config)
    app: Any = SimpleNamespace(state=SimpleNamespace(admin_ids=set()))
    users = MEMBERS[:4]
    try:
        async with async_session() as session:
            session.add_all(TelegramUser(id=uid, score=100) for uid in users)
            await session.commit()
            session.add_all(
                BlindBox(
                    user_id=uid,
                    name="n",
                    price=20,
                    status=BoxStatus.WAITING,
                    chat_id=1,
                    created_at=utc_now(),
                )
                for uid in users
                for _ in range(3)
            )
            await session.commit()
        boxes = [(box.id, box.user_id) for box in await fetch_all(BlindBox)]

        async def press(box_id: int, user_id: int) -> bool:
            async with async_session() as session:
                return (
                    await BlindBoxService(app, session).open(box_id, user_id)
                ).success

        results = await asyncio.gather(*(press(*box) for box in boxes * 3))
        assert results.count(True) == 2 * len(users)
        assert await scores(*users) == [120] * len(users)
        reasons = Counter(
            (record.user_id, record.reason) for record in await fetch_all(ScoreRecord)
        )
        assert set(reasons.values()) == {2}
        assert {reason for _, reason in reasons} == {
            ScoreReason.BLIND_BOX,
            ScoreReason.BLIND_BOX_PRIZE,
        }
        opened = Counter(box.status for box in await fetch_all(BlindBox))
        assert opened == {BoxStatus.OPENED: 8, BoxStatus.WAITING: 4}
    finally:
        await engine.dispose()


async def test_deleting_a_server_removes_its_prizes(group: AppEnv):
    """SQLite 会重用编号，留着的话会开出之后添加的服务器的激活码。"""
    server_id, _ = await group.add_media_server("emby")
    other_id, _ = await group.add_media_server("jellyfin")
    code = {"kind": "signup_code", "server_id": server_id}
    other = {"kind": "renew_code", "server_id": other_id}

    async def remove(target: int) -> None:
        async with async_session() as session:
            repo = ConfigRepository(session)
            await repo.save_group(GAMES, {"quiz_server_ids": [server_id, other_id]})
            assert (
                await ServerService(group.app, session).delete_server(target)
            ).success

    await configure(group, code, other, EMPTY)
    await remove(server_id)
    config = ConfigRepository.get_blind_box_config()
    assert config.enabled
    assert [prize.server_id for prize in config.prizes] == [other_id, None]
    assert ConfigRepository.read_group(GAMES)["quiz_server_ids"] == [other_id]

    await configure(group, other, EMPTY)
    await remove(other_id)
    assert ConfigRepository.get_blind_box_config() == DEFAULT_BLIND_BOX_CONFIG
