"""在小程序中进行的影视排序与海报翻牌。"""

import asyncio
import base64
import io
from collections import Counter
from datetime import timedelta
from typing import Any

import httpx2
import pytest
from PIL import Image

from core.time_utils import utc_now
from models.orm import GameRoundStatus, GameType
from repositories.config_repo import ConfigRepository
from services.games import follow
from services.games.common import get_or_create_chat_drop_state
from services.games.memory_board import MemoryBoard
from tests.games import ADMIN, FIRST, FOURTH, SECOND, THIRD, Player, add_library
from tests.support import AppEnv, login

API = "/api/miniapp/games"


def picture(shade: int) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (300, 450), (shade, shade, shade)).save(buffer, "JPEG")
    return buffer.getvalue()


def read_shade(data_url: str) -> int:
    """取出图片的灰度，用来认出是哪一部的海报。"""
    raw = base64.b64decode(data_url.removeprefix("data:image/jpeg;base64,"))
    with Image.open(io.BytesIO(raw)) as image:
        assert image.size == (240, 360)
        return round(image.convert("L").getpixel((100, 100)) / 10) * 10  # type: ignore[operator]


@pytest.fixture
async def player(games: AppEnv, monkeypatch: pytest.MonkeyPatch) -> Player:
    monkeypatch.setattr(follow, "_REFRESH_INTERVAL_SECONDS", 0.0)
    await games.add_user(FIRST, SECOND, THIRD, FOURTH)
    shelf = await add_library(games, 电影=12)
    shelf.images = {
        str(film["Id"]): picture(index * 20)
        for index, film in enumerate(shelf.libraries["电影"])
    }
    return Player(games, highest=True)


# ------------------------------------------------------------------ 影视排序


async def submit(player: Player, user_id: int, order: list[int]) -> tuple[bool, str]:
    is_right, message, _ = await player.run(
        "submit_order",
        round_id=player.round_id,
        user_id=user_id,
        username=f"u{user_id}",
        order=order,
    )
    return is_right, message


async def look(player: Player, user_id: int) -> dict[str, Any]:
    return await player.run("get_order_view", player.round_id, user_id)


async def test_order_winners_are_paid_by_speed(player: Player):
    ConfigRepository.cache["game:order_max_winners"] = "3"
    answer = (await player.start(GameType.ORDER))["answer"]
    player.now += timedelta(seconds=30)
    for user_id in (FIRST, SECOND, THIRD):
        is_right, message = await submit(player, user_id, answer)
        assert is_right, message
    assert await player.awards() == {FIRST: 10, SECOND: 10, THIRD: 7}
    state = await player.state()
    assert state["status"] == GameRoundStatus.SETTLED, "名额满了就结束"
    years = [film["year"] for film in state["films"]]
    assert [years[index] for index in state["answer"]] == sorted(years)
    places = [player.card.index(str(year)) for year in sorted(years)]
    assert places == sorted(places), "结果中按从早到晚列出"
    assert not (await submit(player, FOURTH, answer))[0]


async def test_order_attempts_are_limited(player: Player):
    answer = (await player.start(GameType.ORDER))["answer"]
    player.now += timedelta(seconds=30)
    wrong = answer[::-1]
    assert "还可以提交 1 次" in (await submit(player, FIRST, wrong))[1]
    for broken in (answer[:-1], [*answer, 0], [answer[0]] * len(answer), [99] * 4):
        assert "都排好" in (await submit(player, FIRST, broken))[1]
    assert (await look(player, FIRST))["attempts_left"] == 1
    player.now += timedelta(seconds=30)
    assert "已用完" in (await submit(player, FIRST, wrong))[1]
    assert "已用完" in (await submit(player, FIRST, answer))[1]
    assert await player.awards() == {}
    assert (await look(player, SECOND))["attempts_left"] == 2


async def test_order_too_fast_does_not_use_an_attempt(player: Player):
    answer = (await player.start(GameType.ORDER))["answer"]
    player.now += timedelta(seconds=30)
    await look(player, FIRST)
    player.now += timedelta(seconds=4)
    assert "太快" in (await submit(player, FIRST, answer))[1]
    assert (await look(player, FIRST))["attempts_left"] == 2
    player.now += timedelta(seconds=2)
    assert (await submit(player, FIRST, answer))[0]


async def test_order_answer_stays_hidden_until_it_is_over(
    player: Player, api: httpx2.AsyncClient
):
    """年份和顺序只给已经排对的人；其他人要等到结束。"""
    state = await player.start(GameType.ORDER)
    years = {film["year"] for film in state["films"]}
    url = f"{API}/order/{player.round_id}"
    response = await api.get(url, headers=login(FIRST))
    body = response.json()
    assert body["answer"] is None and {f["year"] for f in body["films"]} == {None}
    texts = str([body | {"films": [f | {"poster": ""} for f in body["films"]]}])
    assert not any(str(year) in texts for year in years)
    assert not any(str(year) in player.card for year in years)
    assert len({read_shade(film["poster"]) for film in body["films"]}) == 4

    player.now += timedelta(seconds=30)
    await submit(player, SECOND, state["answer"])
    assert (await api.get(url, headers=login(FIRST))).json()["answer"] is None
    won = (await api.get(url, headers=login(SECOND))).json()
    assert won["answer"] == state["answer"] and won["already_won"]

    await player.run("cancel_active_round", ADMIN)
    over = (await api.get(url, headers=login(FIRST))).json()
    assert over["answer"] == state["answer"] and over["films"][0]["poster"]


async def test_order_films_do_not_repeat(player: Player):
    """12 部影片、每局 4 部：连续三局都不重复。"""
    titles: list[str] = []
    for _ in range(3):
        state = await player.start(GameType.ORDER)
        titles += [film["title"] for film in state["films"]]
        await player.time_out()
    assert len(set(titles)) == 12
    assert "无人排对" in player.card


async def test_order_needs_films_with_different_years(games: AppEnv):
    shelf = await add_library(games, 电影=8)
    for index, film in enumerate(shelf.libraries["电影"]):
        film["ProductionYear"] = [2001, 2002, 2003, 0][index % 4]
    player = Player(games, highest=True)
    with pytest.raises(AssertionError, match="暂不可用"):
        await player.start(GameType.ORDER)
    shelf.libraries["电影"][3]["ProductionYear"] = 2004
    state = await player.start(GameType.ORDER)
    assert sorted(f["year"] for f in state["films"]) == [2001, 2002, 2003, 2004]


async def test_order_through_the_mini_app(player: Player, api: httpx2.AsyncClient):
    ConfigRepository.cache["game:order_min_solve_seconds"] = "1"
    answer = (await player.start(GameType.ORDER))["answer"]
    url = f"{API}/order/{player.round_id}"
    body = {"order": answer[::-1]}
    await api.get(url, headers=login(FIRST))
    early = await api.post(f"{url}/submit", json=body, headers=login(FIRST))
    assert early.status_code == 400 and "太快" in early.text
    await asyncio.sleep(1.1)
    wrong = await api.post(f"{url}/submit", json=body, headers=login(FIRST))
    assert wrong.status_code == 400 and "还可以提交 1 次" in wrong.text
    right = await api.post(
        f"{url}/submit", json={"order": answer}, headers=login(FIRST)
    )
    assert right.json()["rank"] == 1 and "积分" in right.json()["reward_summary"]
    assert (await api.get(f"{API}/order/99", headers=login(FIRST))).status_code == 404
    assert (await api.get(f"{API}/memory/1", headers=login(FIRST))).status_code == 404


# ------------------------------------------------------------------ 海报翻牌


def test_board_rules():
    now = utc_now()
    board = MemoryBoard("甲", [0, 2, 1, 3], now)
    assert board.flip(0, now) is None and board.list_shown() == [0]
    assert not board.can_flip(0), "同一张牌不能和自己配对"
    assert board.flip(1, now) is False
    assert board.list_shown() == [] and board.steps == 1
    assert board.flip(2, now) is None and board.flip(0, now) is True
    assert not board.can_flip(0) and not board.can_flip(4) and not board.can_flip(-1)
    board.flip(1, now)
    assert board.finished_at is None
    board.flip(3, now + timedelta(seconds=7.26))
    assert (board.steps, board.seconds) == (3, 7.3)


async def flip(player: Player, user_id: int, index: int) -> dict[str, Any]:
    refusal, result = await player.run("flip_card", player.round_id, user_id, index)
    assert result is not None, refusal
    return result


async def finish(
    player: Player, user_id: int, *, mistakes: int = 0, seconds: int = 0
) -> None:
    """按图片配对翻完；先故意翻错几次。"""
    assert not await player.run("start_memory", player.round_id, user_id, f"u{user_id}")
    boards = get_or_create_chat_drop_state(player.env.app).memory_boards
    faces = boards[user_id].faces
    places = {face: index for index, face in enumerate(faces)}
    for _ in range(mistakes):
        for face in (0, 2):
            await flip(player, user_id, places[face])
    started, player.now = player.now, player.now + timedelta(seconds=seconds)
    for pair in range(len(faces) // 2):
        first = await flip(player, user_id, places[2 * pair])
        second = await flip(player, user_id, places[2 * pair + 1])
        assert first["is_match"] is None and second["is_match"] is True
        assert read_shade(first["image"]) == read_shade(second["image"])
        assert first["image"] != second["image"], "不能靠比较文件找出成对的牌"
        assert second["is_finished"] == (pair == len(faces) // 2 - 1)
    player.now = started
    await player.env.settle()


async def test_memory_is_ranked_by_steps_then_time(player: Player):
    ConfigRepository.cache["game:memory_max_winners"] = "3"
    await player.start(GameType.MEMORY)
    await finish(player, FIRST, mistakes=3, seconds=10)
    await finish(player, SECOND, seconds=40)
    await finish(player, THIRD, seconds=20)
    await finish(player, FOURTH, mistakes=1, seconds=5)
    assert await player.awards() == {}, "截止时才公布名次"
    lines = [line for line in player.card.splitlines() if "步，" in line]
    assert ["u13" in lines[0], "u12" in lines[1], "u14" in lines[2]] == [True] * 3

    await player.time_out()
    assert await player.awards() == {THIRD: 10, SECOND: 10, FOURTH: 7}
    assert "10 积分" in player.card.splitlines()[2]
    view = await player.run("get_memory_view", player.round_id, FIRST)
    assert view["my_place"] == 4 and not view["already_won"]
    assert [result["steps"] for result in view["results"]] == [8, 8, 9, 11]


async def test_memory_boards_differ_and_stay_on_the_server(
    player: Player, api: httpx2.AsyncClient
):
    await player.start(GameType.MEMORY)
    url = f"{API}/memory/{player.round_id}"
    before = (await api.get(url, headers=login(FIRST))).json()
    assert before["cards"] == 16 and before["faces"] == {} and not before["is_started"]
    assert (
        "开始翻牌"
        in (await api.post(f"{url}/flip", json={"index": 0}, headers=login(FIRST))).text
    )
    for user_id in (FIRST, SECOND, FIRST):
        response = await api.post(f"{url}/start", headers=login(user_id))
        assert response.status_code == 204
    boards = get_or_create_chat_drop_state(player.env.app).memory_boards
    assert boards[FIRST].faces != boards[SECOND].faces

    flipped = await api.post(f"{url}/flip", json={"index": 5}, headers=login(FIRST))
    assert flipped.json()["is_match"] is None
    again = await api.post(f"{url}/start", headers=login(FIRST))
    assert again.status_code == 204
    view = (await api.get(url, headers=login(FIRST))).json()
    assert list(view["faces"]) == ["5"] and view["opened"] == 5, "重新打开后接着翻"
    assert view["faces"]["5"] == flipped.json()["image"]
    repeated = await api.post(f"{url}/flip", json={"index": 5}, headers=login(FIRST))
    assert repeated.status_code == 400
    other = (await api.get(url, headers=login(SECOND))).json()
    assert other["faces"] == {}


async def test_memory_flips_at_the_same_time(player: Player):
    """两次请求同时到达时依次处理，同一张牌不会配上自己。"""
    await player.start(GameType.MEMORY)
    await player.run("start_memory", player.round_id, FIRST, "x")
    results = await asyncio.gather(
        *(player.run("flip_card", player.round_id, FIRST, 3) for _ in range(4))
    )
    assert Counter(result is None for _, result in results) == {True: 3, False: 1}
    board = get_or_create_chat_drop_state(player.env.app).memory_boards[FIRST]
    assert board.opened == 3 and board.steps == 0


async def test_memory_places_go_to_the_next_person(player: Player):
    """当天次数已满的人不占名次。"""
    ConfigRepository.cache["game:daily_award_limit"] = "1"
    ConfigRepository.cache["game:memory_max_winners"] = "1"
    for expected in ({FIRST: 10}, {SECOND: 10}):
        await player.start(GameType.MEMORY)
        await finish(player, FIRST)
        await finish(player, SECOND, mistakes=1)
        view = await player.run("get_memory_view", player.round_id, FIRST)
        assert ("今日已获奖" in view["no_reward_reason"]) == (SECOND in expected)
        player.now += timedelta(minutes=10)
        await player.run("settle_or_expire_round", player.round_id)
        assert await player.awards() == expected


async def test_memory_results_survive_a_restart(player: Player):
    """重启后没法继续翻牌，已经翻完的人按现有成绩得奖。"""
    await player.start(GameType.MEMORY)
    await finish(player, FIRST)
    del player.env.app.state.chat_drop_state
    assert await player.run("recover_active_rounds") == 1
    assert await player.awards() == {FIRST: 10}
    assert (await player.state())["status"] == GameRoundStatus.SETTLED
    view = await player.run("get_memory_view", player.round_id, FIRST)
    assert view["already_won"] and view["faces"] == {} and view["is_finished"]


async def test_memory_without_results_is_cancelled_by_a_restart(player: Player):
    await player.start(GameType.MEMORY)
    await player.run("start_memory", player.round_id, FIRST, "x")
    await player.run("recover_active_rounds")
    assert (await player.state())["status"] == GameRoundStatus.CANCELLED
    assert "BOT服务重启，本局已自动结束" in player.card


async def test_memory_ends_on_time(player: Player):
    await player.start(GameType.MEMORY)
    await player.run("start_memory", player.round_id, FIRST, "x")
    player.now += timedelta(hours=1)
    refusal, _ = await player.run("flip_card", player.round_id, FIRST, 0)
    assert "已经结束" in refusal
    assert "已经结束" in await player.run("start_memory", player.round_id, SECOND, "x")
    view = await player.run("get_memory_view", player.round_id, FIRST)
    assert view["status"] == GameRoundStatus.EXPIRED
    assert "没有人翻完" in player.card


async def test_pictures_of_the_previous_round_are_dropped(player: Player):
    await player.start(GameType.MEMORY)
    await finish(player, FIRST)
    previous = player.round_id
    await player.time_out()
    state = get_or_create_chat_drop_state(player.env.app)
    assert state.posters and state.memory_boards, "结束后页面仍能显示"
    await player.start(GameType.ORDER)
    assert list(state.posters) == [player.round_id] and not state.memory_boards
    view = await player.run("get_memory_view", previous, FIRST)
    assert view["results"][0]["steps"] == 8 and view["faces"] == {}


async def test_admins_are_kept_out_when_configured(player: Player):
    ConfigRepository.cache["game:allow_admin_participate"] = "false"
    await player.start(GameType.MEMORY)
    assert "不参与" in await player.run("start_memory", player.round_id, ADMIN, "x")


@pytest.mark.parametrize("game", [GameType.ORDER, GameType.MEMORY])
async def test_too_few_films(games: AppEnv, game: GameType):
    await add_library(games, 电影=3)
    player = Player(games, highest=True)
    with pytest.raises(AssertionError, match="暂不可用"):
        await player.start(game)


@pytest.mark.parametrize("game", [GameType.ORDER, GameType.MEMORY, GameType.SUDOKU])
async def test_page_games_need_the_mini_app(
    player: Player, monkeypatch: pytest.MonkeyPatch, game: GameType
):
    monkeypatch.setattr("services.game_service.is_webapp_configured", lambda: False)
    with pytest.raises(AssertionError, match="telegram_webapp_url"):
        await player.start(game)
    for other in GameType:
        ConfigRepository.cache[f"game:{other}_enabled"] = str(other == game).lower()
    started, message, _ = await player.run(
        "start_round",
        None,
        trigger_source="manual",
        topic_id=None,
        triggered_by_user_id=ADMIN,
    )
    assert not started and "没有可用" in message, "随机掉落时也不会选中"
