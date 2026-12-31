"""红包与抽奖的接口数据。"""

from __future__ import annotations

from typing import Annotated, Self

from pydantic import AwareDatetime, BaseModel, Field, StringConstraints, model_validator

from models.orm import GiveawayAudience, GiveawayStatus, PrizeKind, PrizeStatus

MAX_POINTS = 1_000_000
MAX_WINNERS = 50

# 不同类型奖品的数量范围：积分数、延长天数、相对单份流量包的百分比
AMOUNT_LIMITS: dict[str, tuple[int, int, str]] = {
    PrizeKind.POINTS: (1, MAX_POINTS, "积分"),
    PrizeKind.EXTEND: (1, 365, "延长的天数"),
    PrizeKind.TRAFFIC: (10, 1000, "流量包百分比"),
}
CODE_PRIZES = frozenset({PrizeKind.SIGNUP_CODE, PrizeKind.RENEW_CODE})
ACCOUNT_PRIZES = frozenset({PrizeKind.EXTEND, PrizeKind.TRAFFIC})

type ShortText = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=40)
]


class GiveawayConfigDto(BaseModel):
    """红包与抽奖的设置"""

    # 关闭时只有 Bot 管理员能发红包
    red_packet_members_can_send: bool
    # 每名成员每天最多发出的积分，0 表示不限
    red_packet_daily_points: int = Field(ge=0, le=MAX_POINTS)
    # 成员的红包至少分成几个，避免只发给指定的人
    red_packet_min_shares: int = Field(ge=1, le=100)
    red_packet_expire_hours: int = Field(ge=1, le=168)
    # 发到话题群的哪个话题，0 表示默认话题
    giveaway_topic_id: int = Field(ge=0, le=2**31 - 1)


class RedPacketCreateDto(BaseModel):
    """发红包"""

    total_points: int = Field(ge=1, le=MAX_POINTS)
    shares: int = Field(ge=1, le=100)
    is_random: bool = True
    audience: GiveawayAudience = GiveawayAudience.ALL
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)] = ""
    is_system: bool = False

    @model_validator(mode="after")
    def _check_shares(self) -> Self:
        if self.total_points < self.shares:
            raise ValueError("每个红包至少要有 1 积分")
        if not self.is_random and self.total_points % self.shares:
            raise ValueError("普通红包的总积分必须能被个数整除")
        return self


class RedPacketClaimDto(BaseModel):
    """一名成员抢到的积分"""

    name: str
    points: int
    is_me: bool
    claimed_at: AwareDatetime


class RedPacketDto(BaseModel):
    """一个红包及其领取情况"""

    id: int
    sender_name: str
    is_system: bool
    is_random: bool
    audience: GiveawayAudience
    note: str
    status: GiveawayStatus
    total_points: int
    shares: int
    claimed_count: int
    claimed_points: int
    can_close: bool
    message_url: str | None
    created_at: AwareDatetime
    expires_at: AwareDatetime
    claims: list[RedPacketClaimDto]


class RedPacketsResponse(BaseModel):
    """红包页"""

    is_admin: bool
    # 当前不能发红包的原因；为空表示可以发
    refusal: str
    score: int
    # 今天还能发出的积分；为空表示不限
    daily_left: int | None
    min_shares: int
    expire_hours: int
    items: list[RedPacketDto]


class LotteryPrizeInput(BaseModel):
    """一种奖品"""

    kind: PrizeKind
    quantity: int = Field(ge=1, le=MAX_WINNERS)
    amount: int = 0
    server_id: int | None = None
    # 自定义奖品的名称
    name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)] = ""

    @model_validator(mode="after")
    def _check_content(self) -> Self:
        if limits := AMOUNT_LIMITS.get(self.kind):
            low, high, unit = limits
            if not low <= self.amount <= high:
                raise ValueError(f"{unit}必须在 {low} 到 {high} 之间")
        if self.kind in CODE_PRIZES and self.server_id is None:
            raise ValueError("请选择激活码所属的媒体服务器")
        if self.kind == PrizeKind.CUSTOM and not self.name:
            raise ValueError("请填写奖品名称")
        return self


class LotteryCreateDto(BaseModel):
    """发起抽奖"""

    title: ShortText
    description: Annotated[
        str, StringConstraints(strip_whitespace=True, max_length=300)
    ] = ""
    audience: GiveawayAudience = GiveawayAudience.ALL
    draw_at: AwareDatetime
    max_entrants: int = Field(default=0, ge=0, le=100_000)
    prizes: list[LotteryPrizeInput] = Field(min_length=1, max_length=10)

    @model_validator(mode="after")
    def _check_prizes(self) -> Self:
        if sum(prize.quantity for prize in self.prizes) > MAX_WINNERS:
            raise ValueError(f"奖品总数不能超过 {MAX_WINNERS} 份")
        if self.audience != GiveawayAudience.MEDIA and any(
            prize.kind in ACCOUNT_PRIZES for prize in self.prizes
        ):
            raise ValueError(
                "奖品包含延长有效期或流量包时，只能由有可用媒体账号的成员参加"
            )
        return self


class LotteryPrizeDto(BaseModel):
    """奖品名称与份数"""

    label: str
    quantity: int


class LotteryDto(BaseModel):
    """一次抽奖"""

    id: int
    title: str
    description: str
    audience: GiveawayAudience
    status: GiveawayStatus
    draw_at: AwareDatetime
    ended_at: AwareDatetime | None
    max_entrants: int
    entrant_count: int
    has_joined: bool
    message_url: str | None
    prizes: list[LotteryPrizeDto]


class LotteryWinnerDto(BaseModel):
    """一名中奖者；发放状态仅管理员可见"""

    id: int
    name: str
    prize_label: str
    is_me: bool
    status: PrizeStatus | None = None
    detail: str = ""


class LotteryDetailDto(LotteryDto):
    """抽奖详情"""

    is_admin: bool
    winners: list[LotteryWinnerDto]


class LotteryWinDto(BaseModel):
    """本人的一份奖品"""

    id: int
    lottery_id: int
    lottery_title: str
    prize_label: str
    status: PrizeStatus
    detail: str
    has_code: bool
    won_at: AwareDatetime


class LotteriesResponse(BaseModel):
    """抽奖页"""

    is_admin: bool
    items: list[LotteryDto]
    wins: list[LotteryWinDto]


class LotteryCreatedResponse(BaseModel):
    """发起抽奖的结果"""

    id: int
    message: str


class PrizeCodeDto(BaseModel):
    """中奖者领取的激活码"""

    code: str
    message: str
