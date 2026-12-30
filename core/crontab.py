"""标准 crontab 表达式。

``CronTrigger.from_crontab`` 与标准有两处不同：星期的 0 表示周一而不是周日；「日」与「周」同时
限定时要求两者都满足，而不是满足其一。因此先按标准展开为具体数值，再交给 APScheduler 调度。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import UTC, tzinfo

from apscheduler.triggers.base import BaseTrigger
from apscheduler.triggers.combining import OrTrigger
from apscheduler.triggers.cron import CronTrigger

_SHORTCUTS = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}
_LONGEST_MONTH_DAYS = {2: 29, 4: 30, 6: 30, 9: 30, 11: 30}


class CrontabError(ValueError):
    """表达式无效；内容可以直接展示给管理员。"""


@dataclass(frozen=True, slots=True)
class _Field:
    label: str
    first: int
    last: int
    max_step: int
    names: tuple[str, ...] = ()

    def _number(self, text: str) -> int:
        if text in self.names:
            return self.first + self.names.index(text)
        if not re.fullmatch(r"[0-9]{1,2}", text):
            raise CrontabError(f"「{self.label}」的写法有误：{text or '缺少数值'}")
        value = int(text)
        if not self.first <= value <= self.last:
            raise CrontabError(f"「{self.label}」应在 {self.first} 到 {self.last} 之间")
        return value

    def _expand_item(self, item: str) -> range:
        span, has_step, step_text = item.partition("/")
        step = 1
        if has_step:
            step = int(step_text) if re.fullmatch(r"[0-9]{1,2}", step_text) else 0
            if not 1 <= step <= self.max_step:
                raise CrontabError(
                    f"「{self.label}」的间隔应在 1 到 {self.max_step} 之间"
                )

        if span == "*":
            return range(self.first, self.last + 1, step)
        start_text, is_range, end_text = span.partition("-")
        start = self._number(start_text)
        if not is_range:
            return range(start, (self.last if has_step else start) + 1, step)
        end = self._number(end_text)
        if self is _WEEKDAY and end == 0:
            end = 7  # 「周五到周日」写作 fri-sun 或 5-0
        if start > end:
            raise CrontabError(
                f"「{self.label}」的范围需要从小到大，"
                f"请改为 {start}-{self.last},{self.first}-{end}"
            )
        return range(start, end + 1, step)

    def expand(self, text: str) -> set[int]:
        """展开为全部符合的数值。"""
        return {value for item in text.split(",") for value in self._expand_item(item)}


# fmt: off
_MONTH_NAMES = (
    "jan", "feb", "mar", "apr", "may", "jun",
    "jul", "aug", "sep", "oct", "nov", "dec",
)
_WEEKDAY_NAMES = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
# fmt: on

_MINUTE = _Field("分", 0, 59, 60)
_HOUR = _Field("时", 0, 23, 24)
_DAY = _Field("日", 1, 31, 31)
_MONTH = _Field("月", 1, 12, 12, _MONTH_NAMES)
_WEEKDAY = _Field("周", 0, 7, 7, _WEEKDAY_NAMES)  # 0 与 7 都是周日


def _join(values: set[int]) -> str:
    return ",".join(map(str, sorted(values)))


def build_crontab_trigger(expression: str, timezone: tzinfo) -> BaseTrigger:
    """将 crontab 表达式转换为 APScheduler 触发器。

    支持 ``分 时 日 月 周`` 五段与 ``@daily`` 等简写；「日」另可用 ``L`` 表示当月最后一天。

    Raises:
        CrontabError: 表达式无效，或指定的日期不存在。
    """
    text = expression.strip().lower()
    if text.startswith("@"):
        if text not in _SHORTCUTS:
            raise CrontabError(f"不支持 {text}，可以使用 {'、'.join(_SHORTCUTS)}")
        text = _SHORTCUTS[text]
    fields = text.split()
    if len(fields) != 5:
        raise CrontabError(f"需要「分 时 日 月 周」5 段，现在是 {len(fields)} 段")

    minute_text, hour_text, day_text, month_text, weekday_text = fields
    months = _MONTH.expand(month_text)
    clock = {
        "minute": _join(_MINUTE.expand(minute_text)),
        "hour": _join(_HOUR.expand(hour_text)),
        "month": _join(months),
    }
    day_items = day_text.split(",")
    numbered_days = [item for item in day_items if item != "l"]
    has_last_day = len(numbered_days) < len(day_items)
    days = _DAY.expand(",".join(numbered_days)) if numbered_days else set()
    day = ",".join([*map(str, sorted(days)), *(["last"] if has_last_day else [])])
    # APScheduler 以 0 表示周一
    weekdays = _join({(value - 1) % 7 for value in _WEEKDAY.expand(weekday_text)})

    # 以 * 开头的字段视为未限定，*/2 也是如此
    if not day_text.startswith("*") and not weekday_text.startswith("*"):
        return OrTrigger(
            [
                CronTrigger(**clock, day=day, timezone=timezone),
                CronTrigger(**clock, day_of_week=weekdays, timezone=timezone),
            ]
        )
    if not has_last_day and min(days) > max(
        _LONGEST_MONTH_DAYS.get(month, 31) for month in months
    ):
        raise CrontabError("指定的月份没有这一天，任务永远不会执行")
    return CronTrigger(**clock, day=day, day_of_week=weekdays, timezone=timezone)


def normalize_crontab(text: str) -> str:
    """校验表达式，返回统一空白并将全角符号换为半角后的写法。

    Raises:
        CrontabError: 表达式无效，或指定的日期不存在。
    """
    expression = " ".join(unicodedata.normalize("NFKC", text).split())
    build_crontab_trigger(expression, UTC)
    return expression
