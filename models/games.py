"""小程序中小游戏页面与题库设置的接口数据。"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field


class GameWinnerDto(BaseModel):
    """获奖名单中的一人"""

    rank: int
    user_id: int
    user_name: str
    elapsed_seconds: float | None = None
    reward_summary: str


class GameRoundViewDto(BaseModel):
    """各玩法页面都要显示的内容"""

    round_id: int
    status: str
    remaining_seconds: int
    max_winners: int
    already_won: bool = False
    my_reward_summary: str | None = None
    my_pending_claim: bool = False
    # 进行中但本人不能获奖时的原因，例如当天次数已满；为空表示可以获奖
    no_reward_reason: str = ""
    winners: list[GameWinnerDto] = Field(default_factory=list)


class GameSubmitResponseDto(BaseModel):
    """答对并获奖"""

    success: bool = True
    message: str
    rank: int
    elapsed_seconds: float
    reward_summary: str
    pending_claim: bool = False


class SudokuRoundViewDto(GameRoundViewDto):
    """数独的题面与榜单，不包含答案"""

    difficulty: str
    difficulty_label: str
    puzzle: str


class SudokuSubmitDto(BaseModel):
    """提交 81 格数独终盘"""

    model_config = ConfigDict(extra="forbid")

    grid: str = Field(..., min_length=81, max_length=81)


class OrderFilmDto(BaseModel):
    """影视排序中的一部；年份在本局结束或本人排对后才有"""

    title: str
    kind: str
    year: int | None = None
    poster: str | None = None


class OrderRoundViewDto(GameRoundViewDto):
    """影视排序的题目与榜单；正确顺序与年份同时公布"""

    attempts_left: int
    films: list[OrderFilmDto]
    answer: list[int] | None = None


class OrderSubmitDto(BaseModel):
    """提交的顺序：从最早到最晚，各部影视在题目中的位置"""

    model_config = ConfigDict(extra="forbid")

    order: list[Annotated[int, Field(ge=0)]] = Field(..., min_length=1, max_length=20)


class MemoryResultDto(BaseModel):
    """翻牌的一份成绩"""

    user_id: int
    name: str
    steps: int
    seconds: float


class MemoryRoundViewDto(GameRoundViewDto):
    """海报翻牌的牌面与排名；``faces`` 只包含本人已经翻开的牌"""

    cards: int
    is_started: bool
    is_finished: bool
    faces: dict[int, str]
    opened: int | None = None
    steps: int
    elapsed_seconds: int
    my_place: int | None = None
    results: list[MemoryResultDto]


class MemoryFlipDto(BaseModel):
    """翻开的位置"""

    model_config = ConfigDict(extra="forbid")

    index: int = Field(..., ge=0, le=100)


class MemoryFlipResponseDto(BaseModel):
    """翻开后的图片；``is_match`` 在翻开第一张时为空"""

    image: str
    is_match: bool | None = None
    steps: int
    is_finished: bool


class RiddleDto(BaseModel):
    """一道自带的脑筋急转弯"""

    question: str
    answers: list[str]


class RiddleBankUpdateDto(BaseModel):
    """题库设置；自己添加的每行一题：题目|答案|其他答案"""

    model_config = ConfigDict(extra="forbid")

    use_builtin: bool
    custom: str = Field(..., max_length=200_000)
    disabled: list[str] = Field(..., max_length=1000)


class RiddleBankResponse(RiddleBankUpdateDto):
    """题库设置与全部自带题"""

    builtin: list[RiddleDto]
