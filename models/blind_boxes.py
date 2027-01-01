"""盲盒的设置与接口数据。"""

from __future__ import annotations

from typing import Literal, Self

from pydantic import AwareDatetime, BaseModel, Field, model_validator

from models.giveaways import AMOUNT_LIMITS, CODE_PRIZES, MAX_POINTS
from models.orm import BoxPrizeKind, BoxStatus

_LIMITS = AMOUNT_LIMITS | {BoxPrizeKind.PENALTY: (1, MAX_POINTS, "扣除的积分")}
BLANKS = frozenset({BoxPrizeKind.EMPTY, BoxPrizeKind.PENALTY})
# 可以按续期价格的比例设置数量的内容
_POINT_KINDS = frozenset({BoxPrizeKind.POINTS, BoxPrizeKind.PENALTY})
MAX_PERCENT = 1000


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
    # ratio 时价格、积分奖品和扣分都是续期价格的百分比，随续期价格一起变化。
    # 旧版本保存的设置中没有这一项，都是固定积分
    points_mode: Literal["fixed", "ratio"] = "fixed"
    # 打开一次扣除的积分，或续期价格的百分比
    price: int = Field(ge=1, le=MAX_POINTS)
    # 每人每天最多打开的次数，0 表示不限
    daily_limit: int = Field(ge=0, le=100)
    # 结果在群里保留的分钟数，0 表示一直保留
    keep_minutes: int = Field(ge=0, le=1440)
    # 是否向成员公开内容与概率；必须有默认值，旧版本保存的设置中没有这一项
    show_odds: bool = False
    prizes: list[BoxPrizeDto] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def _check_prizes(self) -> Self:
        if all(prize.kind in BLANKS for prize in self.prizes):
            raise ValueError("至少要有一种奖品，不能全是空盒或扣分")
        percents = [
            self.price,
            *(prize.max_amount for prize in self.prizes if prize.kind in _POINT_KINDS),
        ]
        if self.points_mode == "ratio" and max(percents) > MAX_PERCENT:
            raise ValueError(f"比例不能超过续期价格的 {MAX_PERCENT}%")
        return self

    def in_points(self, renew_score: int) -> Self:
        """把按比例设置的价格、积分奖品和扣分折算成积分，最少为 1。"""
        if self.points_mode == "fixed":
            return self

        def convert(percent: int) -> int:
            return min(MAX_POINTS, max(1, renew_score * percent // 100))

        prizes = [
            prize.model_copy(
                update={
                    "min_amount": convert(prize.min_amount),
                    "max_amount": convert(prize.max_amount),
                }
            )
            if prize.kind in _POINT_KINDS
            else prize
            for prize in self.prizes
        ]
        return self.model_copy(
            update={
                "points_mode": "fixed",
                "price": convert(self.price),
                "prizes": prizes,
            }
        )


def _prize(kind: BoxPrizeKind, weight: int, low: int = 0, high: int = 0) -> BoxPrizeDto:
    return BoxPrizeDto(
        kind=kind, weight=weight, min_amount=low, max_amount=high, server_id=None
    )


# 回本的概率最高，其次是赚，亏最低；平均返还略高于价格，由每天的次数限制多发的积分
DEFAULT_BLIND_BOX_CONFIG = BlindBoxConfigDto(
    enabled=False,
    points_mode="ratio",
    price=20,
    daily_limit=3,
    keep_minutes=5,
    prizes=[
        _prize(BoxPrizeKind.POINTS, 50, 20, 20),  # 与价格相同
        _prize(BoxPrizeKind.POINTS, 26, 21, 30),
        _prize(BoxPrizeKind.POINTS, 4, 40, 60),
        _prize(BoxPrizeKind.POINTS, 12, 10, 19),
        _prize(BoxPrizeKind.EMPTY, 5),
        _prize(BoxPrizeKind.PENALTY, 3, 5, 10),
    ],
)


class BoxValuesDto(BaseModel):
    """奖品按积分兑换价格换算的价值，用来估算收益；没有价格时为 0 或空"""

    # 一个激活码
    code: float
    # 一天有效期；各媒体服务器的续期月数可能不同，逐台列出
    extend: list[float]
    # 一份流量包；只列出限制流量的媒体服务器
    traffic: list[float]
    # 推荐的价格与内容，供已经保存过设置的管理员一键换用
    recommended: BlindBoxConfigDto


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
    # 可能开出空盒或扣分时的提示，不论是否公开内容都会显示
    risk: str
    # 没有向成员公开时，只有管理员能看到内容
    is_odds_public: bool
    odds: list[BoxOddsDto]
    items: list[BlindBoxDto]
    # 仅管理员可见
    failures: list[BlindBoxFailureDto]
