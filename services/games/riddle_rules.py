"""脑筋急转弯：题库、选题、判断答案与卡片。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from functools import lru_cache
from typing import Any, NamedTuple

from core.randomness import choice
from core.telegram_message import TelegramMessage
from models.orm import GameAwardRecord, GameRound
from services.games.card_parts import (
    Buttons,
    claim_buttons,
    deadline,
    first_winner_line,
)
from services.games.library import normalize_title
from services.games.riddle_bank import BUILTIN_RIDDLES

MAX_CUSTOM_RIDDLES = 500
MAX_QUESTION_LENGTH = 200
MAX_ANSWER_LENGTH = 30
MAX_ANSWERS = 20

_EXAMPLE = "什么东西越洗越脏？|水"
_SEPARATOR = re.compile(r"[|｜]")
# 作答时常带上的语气词，去掉后再比较
_OPENING = re.compile(r"^(?:我猜|应该|肯定|可能|难道|会不会|答案是|因为|就|是)+")
_ENDING = re.compile(r"(?:吗|吧|啊|呀|呢|嘛|了|啦|哦|的)+$")


class Riddle(NamedTuple):
    """一道题；第一个答案会在结束时公布。"""

    question: str
    answers: list[str]


def parse_riddles(raw: str) -> list[Riddle]:
    """解析题库，每行一题：``题目|答案|其他答案``；重复的题目只保留第一次。

    Raises:
        ValueError: 某一行的写法有误，或超出数量与长度限制；消息可直接展示给管理员。
    """
    riddles: dict[str, Riddle] = {}
    for number, line in enumerate(raw.splitlines(), start=1):
        if not line.strip():
            continue
        question, *answers = (part.strip() for part in _SEPARATOR.split(line))
        answers = list(dict.fromkeys(filter(normalize_title, answers)))
        if not question or not answers:
            raise ValueError(f"第 {number} 行要写成：题目|答案，例如：{_EXAMPLE}")
        if len(question) > MAX_QUESTION_LENGTH:
            raise ValueError(
                f"第 {number} 行的题目超过 {MAX_QUESTION_LENGTH} 个字符，请写短一些"
            )
        if len(answers) > MAX_ANSWERS:
            raise ValueError(f"第 {number} 行的答案超过 {MAX_ANSWERS} 个")
        if any(len(answer) > MAX_ANSWER_LENGTH for answer in answers):
            raise ValueError(
                f"第 {number} 行有答案超过 {MAX_ANSWER_LENGTH} 个字符，"
                "成员很难一字不差地答出来，请写短一些"
            )
        riddles.setdefault(question, Riddle(question, answers))
    if len(riddles) > MAX_CUSTOM_RIDDLES:
        raise ValueError(
            f"最多添加 {MAX_CUSTOM_RIDDLES} 题，当前 {len(riddles)} 题",
        )
    return list(riddles.values())


@lru_cache(maxsize=1)
def list_builtin_riddles() -> tuple[Riddle, ...]:
    """自带的全部题目。"""
    return tuple(parse_riddles(BUILTIN_RIDDLES))


def list_riddles(config: dict[str, Any]) -> list[Riddle]:
    """当前可以出的题：没有停用的自带题，加上管理员自己添加的。"""
    custom = parse_riddles(config["riddle_custom"])
    if not config["riddle_use_builtin"]:
        return custom
    skipped = {riddle.question for riddle in custom}
    skipped.update(config["riddle_disabled"].splitlines())
    return custom + [r for r in list_builtin_riddles() if r.question not in skipped]


def pick_riddle(riddles: Sequence[Riddle], recent: Sequence[str]) -> Riddle | None:
    """随机选一道没出过的题；全部出过时选最久没出的，没有题目时返回 ``None``。

    Args:
        riddles: 可以出的题。
        recent: 出过的题目，从新到旧。
    """
    last_asked = {question: age for age, question in reversed([*enumerate(recent)])}
    unasked = [riddle for riddle in riddles if riddle.question not in last_asked]
    if unasked:
        return choice(unasked)
    return max(riddles, key=lambda riddle: last_asked[riddle.question], default=None)


def _simplify(text: str) -> str:
    """去掉标点与语气词；整句都是语气词时保留原样。"""
    text = normalize_title(text)
    return _ENDING.sub("", _OPENING.sub("", text)) or text


def is_riddle_answer(text: str, answers: Sequence[str]) -> bool:
    """群内发言是否答对；不理会标点、大小写与“是……吧”之类的语气词。"""
    guesses = {normalize_title(text), _simplify(text)} - {""}
    return any(
        guesses & {normalize_title(answer), _simplify(answer)} for answer in answers
    )


def could_be_answer(text: str) -> bool:
    """较长的发言只是聊天，不占用作答次数。"""
    return len(text.strip()) <= MAX_ANSWER_LENGTH


def _mask_answer(answer: str) -> str:
    if len(answer) < 2:
        return "答案只有 1 个字"
    return f"{answer[0]}{'◯' * (len(answer) - 1)}（共 {len(answer)} 个字）"


def create_riddle(riddle: Riddle, *, max_attempts: int) -> dict[str, Any]:
    return {
        "question": riddle.question,
        "answers": riddle.answers,
        "stage": 1,
        "max_attempts": max_attempts,
        "attempts": {},
    }


def render_riddle_card(
    round_obj: GameRound,
    state: dict[str, Any],
    awards: Sequence[GameAwardRecord],
    *,
    ended_reason: str | None = None,
) -> tuple[str, Buttons | None]:
    """生成「脑筋急转弯」的卡片；过半时给出提示，结束后公布答案。"""
    answer = state["answers"][0]
    question = TelegramMessage.render_markdown(t"**{state['question']}**")
    if ended_reason is None:
        lines = ["🧠 **【限时小游戏 · 脑筋急转弯】**", question]
        if state["stage"] > 1:
            lines.append(
                TelegramMessage.render_markdown(t"💡 提示：{_mask_answer(answer)}")
            )
        lines += [
            "",
            f"直接在群里发送答案，每人可答 {state['max_attempts']} 次，截止 {deadline(round_obj)}。",
        ]
        return "\n".join(lines), None
    lines = [
        TelegramMessage.render_markdown(t"🧠 **【脑筋急转弯 · {ended_reason}】**"),
        question,
        TelegramMessage.render_markdown(t"答案：**{answer}**"),
        first_winner_line(state, awards, "答对"),
    ]
    return "\n".join(lines), claim_buttons(awards) or None
