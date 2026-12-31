"""盲盒的设置与接口数据。"""

from __future__ import annotations

from typing import Self

from pydantic import AwareDatetime, BaseModel, Field, model_validator

from models.giveaways import AMOUNT_LIMITS, CODE_PRIZES, MAX_POINTS
from models.orm import BoxPrizeKind, BoxStatus

_LIMITS = AMOUNT_LIMITS | {BoxPrizeKind.PENALTY: (1, MAX_POINTS, "扣除的积分")}
_BLANKS = frozenset({BoxPrizeKind.EMPTY, BoxPrizeKind.PENALTY})


class BoxPrizeDto(BaseModel):
    """盲盒里的一种内容；数量在范围内随机"""

    kind: BoxPrizeKind
    # 权重除以全部权重之和就是概率
    weight: int = Field(ge=1, le=10_000)
    min_amount: int
    max_amount: int
    server_id: int | None

    @model_validator(mode="after")
    def _check_content(self) -> Self:
        if limits := _LIMITS.get(self.kind):
            low, high, unit = limits
            if not low <= self.min_amount <= self.max_amount <= high:
                raise ValueError(
                    f"{unit}必须在 {low} 到 {high} 之间，且最少不能大于最多"
                )
        if self.kind in CODE_PRIZES and self.server_id is None:
            raise ValueError("请选择激活码所属的媒体服务器")
        return self


class BlindBoxConfigDto(BaseModel):
    """盲盒的设置"""

    enabled: bool
    # 打开一次扣除的积分
    price: int = Field(ge=1, le=MAX_POINTS)
    # 每人每天最多打开的次数，0 表示不限
    daily_limit: int = Field(ge=0, le=100)
    # 结果在群里保留的分钟数，0 表示一直保留
    keep_minutes: int = Field(ge=0, le=1440)
    prizes: list[BoxPrizeDto] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def _check_prizes(self) -> Self:
        if all(prize.kind in _BLANKS for prize in self.prizes):
            raise ValueError("至少要有一种奖品，不能全是空盒或扣分")
        return self


def _prize(kind: BoxPrizeKind, weight: int, low: int = 0, high: int = 0) -> BoxPrizeDto:
    return BoxPrizeDto(
        kind=kind, weight=weight, min_amount=low, max_amount=high, server_id=None
    )


DEFAULT_BLIND_BOX_CONFIG = BlindBoxConfigDto(
    enabled=False,
    price=20,
    daily_limit=3,
    keep_minutes=5,
    prizes=[
        _prize(BoxPrizeKind.POINTS, 40, 5, 15),
        _prize(BoxPrizeKind.POINTS, 20, 20, 40),
        _prize(BoxPrizeKind.EMPTY, 30),
        _prize(BoxPrizeKind.PENALTY, 10, 5, 10),
    ],
)


class BoxOddsDto(BaseModel):
    """一种内容对当前成员的概率"""

    label: str
    percent: float
    # 不会开出的原因；为空表示可以开出
    unavailable: str


class BlindBoxDto(BaseModel):
    """本人打开过的盲盒"""

    id: int
    label: str
    price: int
    status: BoxStatus
    detail: str
    has_code: bool
    opened_at: AwareDatetime


class BlindBoxFailureDto(BaseModel):
    """等待管理员核对的奖品"""

    id: int
    user_id: int
    name: str
    label: str
    detail: str
    opened_at: AwareDatetime


class BlindBoxesResponse(BaseModel):
    """盲盒页"""

    # 当前不能开盲盒的原因；为空表示可以开
    refusal: str
    price: int
    daily_limit: int
    opened_today: int
    score: int
    odds: list[BoxOddsDto]
    items: list[BlindBoxDto]
    # 仅管理员可见
    failures: list[BlindBoxFailureDto]
