"""主群的指令与消息名单：判断消息是否违规，以及是否计发言积分。"""

import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import lru_cache

from repositories.config_repo import ConfigRepository

MAX_ENTRIES = 500
MAX_ENTRY_LENGTH = 100

# Telegram 只把消息开头的 /xxx 或 /xxx@bot 当作指令；/home/user 之类的路径不算
_COMMAND = re.compile(r"/(\w+)(?:@(\w+))?(?![\w/])")
# 名单中可以写指令名、指令名@Bot，或用 @Bot 表示它的全部指令
_COMMAND_ENTRY = re.compile(r"/?(\w+(?:@\w+)?|@\w+)")
_COMMAND_SEPARATOR = re.compile(r"[\s,，、]+")
_SPACES = re.compile(r"\s+")
_VARIATION_SELECTORS = "\ufe0e\ufe0f"  # 决定表情显示为彩色还是黑白
_SPACE_NEXT_TO_WIDE = re.compile(r"(?<=[^\x00-\x7f]) | (?=[^\x00-\x7f])")


def _normalize(text: str) -> str:
    """统一大小写与全半角，并去掉零宽字符和汉字间的空格，避免稍作变形就能绕过。"""
    text = unicodedata.normalize("NFKC", text).casefold()
    text = "".join(
        char
        for char in text
        if unicodedata.category(char) != "Cf" and char not in _VARIATION_SELECTORS
    )
    return _SPACE_NEXT_TO_WIDE.sub("", _SPACES.sub(" ", text)).strip()


def _words(text: str) -> str:
    """只留下文字和数字，使“签到！”“签到👍”等同于“签到”；全是标点或表情时保留原样。"""
    text = _normalize(text)
    words = "".join(char for char in text if unicodedata.category(char)[0] in "LMN")
    return words or text


def _check_size(entries: list[str]) -> list[str]:
    if len(entries) > MAX_ENTRIES:
        raise ValueError(f"每个名单最多 {MAX_ENTRIES} 条，当前 {len(entries)} 条")
    for entry in entries:
        if len(entry) > MAX_ENTRY_LENGTH:
            raise ValueError(
                f"每条最多 {MAX_ENTRY_LENGTH} 个字符：{entry[:20]}…",
            )
    return entries


def parse_commands(raw: str) -> list[str]:
    """解析指令名单，返回去重后的小写条目，不含开头的斜杠。

    Raises:
        ValueError: 含有无法识别的条目，或超出数量与长度限制。
    """
    entries: dict[str, None] = {}
    for item in filter(None, _COMMAND_SEPARATOR.split(raw)):
        matched = _COMMAND_ENTRY.fullmatch(item)
        if matched is None:
            raise ValueError(f"无法识别的指令：{item[:32]}")
        entries[matched[1].lower()] = None
    return _check_size(list(entries))


def _parse_lines(raw: str, simplify: Callable[[str], str]) -> list[str]:
    """每行一条，忽略空行，以及去掉变形后重复的内容。"""
    entries: dict[str, str] = {}
    for line in raw.splitlines():
        if key := simplify(line):
            entries.setdefault(key, line.strip())
    return _check_size(list(entries.values()))


def parse_messages(raw: str) -> list[str]:
    """解析按整条消息判断的名单，每行一条。

    Raises:
        ValueError: 超出数量与长度限制。
    """
    return _parse_lines(raw, _words)


def parse_keywords(raw: str) -> list[str]:
    """解析消息中禁止出现的内容，每行一条。

    Raises:
        ValueError: 超出数量与长度限制。
    """
    return _parse_lines(raw, _normalize)


def _find_whole(entries: tuple[tuple[str, str], ...], text: str) -> str | None:
    """返回与整条消息相符的条目；连着重复几遍也算，但重复的数字是另一个数。"""
    if not entries or not (words := _words(text)):
        return None
    for key, entry in entries:
        if words == key or (not key.isdigit() and not words.replace(key, "")):
            return entry
    return None


@dataclass(frozen=True, slots=True)
class Violation:
    """一次违规。"""

    reason: str  # 群内提示的原因，不复述违规内容
    detail: str  # 写入积分明细与日志，便于管理员核对


@dataclass(frozen=True, slots=True)
class GroupFilterRules:
    """解析后的名单；消息名单均为 (用于比较的形式, 原文)。"""

    command_mode: str
    commands: frozenset[str]
    unscored: tuple[tuple[str, str], ...]  # 整条消息只有这些字时不计分
    messages: tuple[tuple[str, str], ...]  # 整条消息只有这些字才算违规
    keywords: tuple[tuple[str, str], ...]  # 出现在消息中就算违规

    def check(
        self,
        text: str,
        links: Iterable[str] = (),
        *,
        has_media: bool = False,
        own_commands: Iterable[str],
        bot_name: str,
    ) -> Violation | None:
        """判断一条消息是否违规。

        Args:
            text: 消息文字，或图片与视频的说明。
            links: 正文以外显示的内容，例如隐藏的链接、投票选项与按钮。
            has_media: 消息是否带有图片等附件；带附件时不算整条消息只有这些字。
            own_commands: 本 Bot 的指令，不受白名单限制。
            bot_name: 本 Bot 的用户名。
        """
        command = _COMMAND.match(text)
        if command and self._is_forbidden_command(command, own_commands, bot_name):
            return Violation("使用本群禁用的指令", f"禁用指令 {command[0][:32]}")
        # 指令只由指令名单管理，否则禁用“checkin”会连带禁止 /checkin
        if (
            not command
            and not has_media
            and (message := _find_whole(self.messages, text))
        ):
            return Violation("发送本群禁止的内容", f"禁用消息「{message[:32]}」")
        if self.keywords:
            texts = [_normalize(part) for part in (text, *links)]
            for key, keyword in self.keywords:
                if any(key in part for part in texts):
                    return Violation(
                        "发送本群禁止的内容", f"消息含有「{keyword[:32]}」"
                    )
        return None

    def is_unscored(self, text: str, *, has_media: bool = False) -> bool:
        """判断一条普通消息是否不计发言积分；参数含义与 :meth:`check` 相同。"""
        return not has_media and _find_whole(self.unscored, text) is not None

    def _is_forbidden_command(
        self, command: re.Match[str], own_commands: Iterable[str], bot_name: str
    ) -> bool:
        if self.command_mode == "off":
            return False
        name, target = command[1].lower(), (command[2] or "").lower()
        names = {name, f"@{target}", f"{name}@{target}"} if target else {name}
        is_listed = not self.commands.isdisjoint(names)
        if self.command_mode == "blacklist":
            return is_listed
        is_own = name in own_commands and target in {
            "",
            bot_name.lstrip("@").lower(),
        }
        return not is_listed and not is_own


@lru_cache(maxsize=1)
def _build_rules(
    mode: str, commands: str, unscored: str, messages: str, keywords: str
) -> GroupFilterRules:
    return GroupFilterRules(
        command_mode=mode,
        commands=frozenset(commands.split()),
        unscored=tuple((_words(line), line) for line in unscored.splitlines()),
        messages=tuple((_words(line), line) for line in messages.splitlines()),
        keywords=tuple((_normalize(line), line) for line in keywords.splitlines()),
    )


def current_rules() -> GroupFilterRules:
    """返回当前生效的名单；设置未变时复用上次的解析结果。"""
    config = ConfigRepository.get_group_filter_config()
    mode = config["command_filter_mode"]
    return _build_rules(
        mode,
        "" if mode == "off" else config[f"command_{mode}"],
        config["unscored_messages"],
        config["blocked_messages"],
        config["blocked_keywords"],
    )
