"""海报翻牌中每个人各自的牌面。"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Self

from core.randomness import sample


@dataclass(slots=True)
class MemoryBoard:
    """一个人的牌面与进度；牌面只保存在服务器，翻开后才把图片发给本人。

    Attributes:
        name: 展示名称。
        faces: 每个位置的牌，2n 与 2n+1 是一对。
        started_at: 发牌的时间，从这时开始计时。
        opened: 正等待配对的那张牌的位置。
        matched: 已经配对的位置。
        steps: 步数，翻开两张算一步。
        finished_at: 全部配对的时间。
    """

    name: str
    faces: list[int]
    started_at: datetime
    opened: int | None = None
    matched: set[int] = field(default_factory=set)
    steps: int = 0
    finished_at: datetime | None = None

    @classmethod
    def deal(cls, name: str, cards: int, now: datetime) -> Self:
        """发一副随机排列的牌；每个人的排列都不同，互相告知位置没有用。"""
        return cls(name=name, faces=sample(range(cards), cards), started_at=now)

    def can_flip(self, index: int) -> bool:
        """这个位置是否还能翻开。"""
        return (
            0 <= index < len(self.faces)
            and index != self.opened
            and index not in self.matched
        )

    def list_shown(self) -> list[int]:
        """已经翻开的位置，包括正等待配对的那一张。"""
        waiting = set() if self.opened is None else {self.opened}
        return sorted(self.matched | waiting)

    def flip(self, index: int, now: datetime) -> bool | None:
        """翻开一张牌。

        Returns:
            第一张时为 ``None``；第二张时表示两张是否配对，没有配对则都盖回去。
        """
        if self.opened is None:
            self.opened = index
            return None
        first, self.opened = self.opened, None
        self.steps += 1
        if self.faces[first] // 2 != self.faces[index] // 2:
            return False
        self.matched |= {first, index}
        if len(self.matched) == len(self.faces):
            self.finished_at = now
        return True

    @property
    def seconds(self) -> float:
        """完成所用的秒数；还没完成时为 0。"""
        if self.finished_at is None:
            return 0.0
        return round((self.finished_at - self.started_at).total_seconds(), 1)
