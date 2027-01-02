"""脑筋急转弯：题库、选题顺序、答案判断与抢答。"""

from collections import Counter
from typing import Any

import httpx2
import pytest
from telethon.extensions import markdown
from telethon.tl.types import MessageEntityTextUrl

from models.orm import GameRoundStatus, GameType
from repositories.config_repo import ConfigRepository
from services.games.library import normalize_title
from services.games.riddle_rules import (
    MAX_CUSTOM_RIDDLES,
    could_be_answer,
    is_riddle_answer,
    list_builtin_riddles,
    parse_riddles,
)
from tests.games import ADMIN, FIRST, SECOND, Player
from tests.support import AppEnv, login

URL = "/api/settings/system/riddles"


def use_riddles(*lines: str) -> None:
    ConfigRepository.cache["riddle:use_builtin"] = "false"
    ConfigRepository.cache["riddle:custom"] = "\n".join(lines)


# ------------------------------------------------------------------ 题库


def test_builtin_riddles_are_well_formed():
    riddles = list_builtin_riddles()
    assert len(riddles) >= 100
    questions = Counter(normalize_title(riddle.question) for riddle in riddles)
    assert max(questions.values()) == 1, "题目重复"
    for question, answers in riddles:
        assert question.endswith(("？", "。")), question
        assert len(answers[0]) <= 8, "公布的答案要简短"
        for answer in answers:
            assert could_be_answer(f"应该是{answer}吧"), answer
            assert is_riddle_answer(answer, answers)


@pytest.mark.parametrize(
    ("text", "is_right"),
    [
        ("影子", True),
        ("影子！", True),
        ("是影子吗", True),
        ("应该是影子吧？", True),
        ("答案是影子", True),
        ("不是影子", False),
        ("影子武士", False),
        ("这部电影里的影子", False),
        ("是吧", False),
        ("？？", False),
        ("", False),
    ],
)
def test_answers_ignore_filler_words_but_not_other_text(text: str, is_right: bool):
    assert is_riddle_answer(text, ["影子", "影"]) == is_right


def test_answers_made_of_filler_words_still_work():
    """“答案”“的”这类字本身就是答案时，不能因为去掉语气词而答不对。"""
    assert is_riddle_answer("答案", ["答案"])
    assert is_riddle_answer("是答案", ["答案"])
    assert is_riddle_answer("因为", ["因为"])
    assert not is_riddle_answer("是", ["因为"])


@pytest.mark.parametrize(
    ("line", "problem"),
    [
        ("没有答案", "第 2 行要写成"),
        ("只有题目|", "第 2 行要写成"),
        ("|只有答案", "第 2 行要写成"),
        ("答案只有标点|？", "第 2 行要写成"),
        (f"{'长' * 201}|答案", "超过 200 个字符"),
        (f"题目|{'长' * 31}", "超过 30 个字符"),
    ],
)
def test_mistakes_name_the_line(line: str, problem: str):
    with pytest.raises(ValueError, match=problem):
        parse_riddles(f"题目|答案\n{line}")


def test_bank_accepts_what_people_type():
    riddles = parse_riddles(
        "\n 题目一｜答案 ｜ 别的答案 \n\n题目二|甲|甲||乙\n题目一|后来的\n"
    )
    assert [tuple(riddle) for riddle in riddles] == [
        ("题目一", ["答案", "别的答案"]),
        ("题目二", ["甲", "乙"]),
    ]
    with pytest.raises(ValueError, match=f"最多添加 {MAX_CUSTOM_RIDDLES} 题"):
        parse_riddles("\n".join(f"题目{n}|答案" for n in range(MAX_CUSTOM_RIDDLES + 1)))


# ------------------------------------------------------------------ 选题


async def ask(player: Player, rounds: int) -> list[str]:
    questions = []
    for _ in range(rounds):
        questions.append((await player.start(GameType.RIDDLE))["question"])
        await player.time_out()
    return questions


async def test_every_riddle_is_asked_before_any_repeats(games: AppEnv):
    """全部出过一轮后，从最久没出的开始。"""
    use_riddles(*(f"题目{number}|答案" for number in range(6)))
    questions = await ask(Player(games, highest=True), 12)
    assert len(set(questions[:6])) == 6
    assert questions[6:] == questions[:6]


async def test_new_riddles_come_first(games: AppEnv):
    use_riddles("旧题一|答案", "旧题二|答案")
    player = Player(games, highest=True)
    await ask(player, 2)
    use_riddles("旧题一|答案", "新题|答案", "旧题二|答案")
    assert await ask(player, 1) == ["新题"]


async def test_no_riddles_left(games: AppEnv):
    """没有可以出的题时，指定这种玩法会说明，随机开局则换成其他玩法。"""
    use_riddles()
    player = Player(games, highest=True)
    options: dict[str, Any] = {
        "trigger_source": "manual",
        "topic_id": None,
        "triggered_by_user_id": ADMIN,
    }
    started, message, _ = await player.run("start_round", GameType.RIDDLE, **options)
    assert not started and "暂不可用" in message
    for name in GameType:
        if name not in (GameType.RIDDLE, GameType.CHEST):
            ConfigRepository.cache[f"game:{name}_enabled"] = "false"
    started, _, round_obj = await player.run("start_round", None, **options)
    assert started and round_obj.game_type == GameType.CHEST


# ------------------------------------------------------------------ 抢答


async def test_first_right_answer_wins(games: AppEnv):
    use_riddles("什么东西越洗越脏？|水|清水")
    player = Player(games, highest=True)
    await player.start(GameType.RIDDLE)
    assert "越洗越脏" in player.card and "清水" not in player.card
    await player.say(FIRST, "抹布")
    await player.say(SECOND, "是清水吧")
    await player.say(FIRST, "水")
    assert await player.awards() == {SECOND: 10}
    assert "答案：**水**" in player.card and "率先答对" in player.card


async def test_chatting_does_not_use_up_the_attempts(games: AppEnv):
    use_riddles("题目|水")
    ConfigRepository.cache["game:riddle_max_attempts"] = "2"
    player = Player(games, highest=True)
    await player.start(GameType.RIDDLE)
    for _ in range(5):
        assert await player.say(FIRST, "这是一句很长的聊天内容" * 4) is None
    assert await player.say(FIRST, "火") is None
    assert await player.say(FIRST, "木") is None
    notices = [await player.say(FIRST, text) for text in ("水", "水", "水")]
    assert "2 次作答机会已用完" in (notices[0] or "")
    assert notices[1:] == [None, None], "只提示一次，继续聊天时不再打扰"
    assert await player.awards() == {}
    await player.say(SECOND, "水")
    assert await player.awards() == {SECOND: 10}


async def test_hint_comes_halfway(games: AppEnv):
    use_riddles("题目|冤家路")
    player = Player(games, highest=True)
    await player.start(GameType.RIDDLE)
    hints = {
        name: when for name, when in games.scheduler.jobs.items() if "stage" in name
    }
    [when] = hints.values()
    assert abs((when - player.now).total_seconds() - 60) < 1
    await player.run("advance_stage", player.round_id, 2)
    assert "冤◯◯（共 3 个字）" in player.card and "冤家路" not in player.card


async def test_answer_is_revealed_when_time_is_up(games: AppEnv):
    use_riddles("题目|水")
    player = Player(games, highest=True)
    await player.start(GameType.RIDDLE)
    await player.time_out()
    assert (await player.state())["status"] == GameRoundStatus.EXPIRED
    assert "无人答对" in player.card and "答案：**水**" in player.card


async def test_special_characters_are_shown_as_typed(games: AppEnv):
    """题目中的星号、括号等不会被当作格式。"""
    question = "**5*5** [等于](http://a.b) 几？"
    use_riddles(f"{question}|25")
    player = Player(games, highest=True)
    await player.start(GameType.RIDDLE)
    text, entities = markdown.parse(player.card)
    assert question in text.replace("\u200b", "")  # 用不可见字符隔开格式符号
    assert not any(isinstance(entity, MessageEntityTextUrl) for entity in entities)


# ------------------------------------------------------------------ 设置


async def save(api: httpx2.AsyncClient, **values: Any) -> httpx2.Response:
    body = {"use_builtin": True, "custom": "", "disabled": []} | values
    return await api.post(URL, json=body, headers=login(ADMIN))


async def test_bank_is_edited_in_the_mini_app(games: AppEnv, api: httpx2.AsyncClient):
    builtin = list_builtin_riddles()
    bank = (await api.get(URL, headers=login(ADMIN))).json()
    assert bank["use_builtin"] and bank["custom"] == "" and bank["disabled"] == []
    assert [riddle["question"] for riddle in bank["builtin"]] == [
        riddle.question for riddle in builtin
    ]

    kept = builtin[0].question
    response = await save(
        api,
        custom=f"{kept}|改过的答案\n自己的题|答案",
        disabled=[riddle.question for riddle in builtin] + ["已经没有的题"],
    )
    assert "共有 2 题" in response.json()["message"]
    saved = (await api.get(URL, headers=login(ADMIN))).json()
    assert len(saved["disabled"]) == len(builtin)

    player = Player(games, highest=True)
    seen = {}
    for _ in range(2):
        state = await player.start(GameType.RIDDLE)
        seen[state["question"]] = state["answers"]
        await player.time_out()
    assert seen == {kept: ["改过的答案"], "自己的题": ["答案"]}


async def test_mistakes_are_not_saved(games: AppEnv, api: httpx2.AsyncClient):
    await save(api, custom="题目|答案")
    response = await save(api, custom="题目|答案\n写错了")
    assert "第 2 行" in response.text
    saved = (await api.get(URL, headers=login(ADMIN))).json()
    assert saved["custom"] == "题目|答案"


async def test_empty_bank_is_pointed_out(games: AppEnv, api: httpx2.AsyncClient):
    response = await save(api, use_builtin=False)
    assert response.is_success and "没有可以出的题" in response.json()["message"]


async def test_members_cannot_see_the_answers(games: AppEnv, api: httpx2.AsyncClient):
    await games.add_user(FIRST)
    assert (await api.get(URL, headers=login(FIRST))).status_code == 403
