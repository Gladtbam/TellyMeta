"""管理员填写的名单：每条一行保存，去重并限制数量与长度。"""

from collections.abc import Callable

MAX_ENTRIES = 500
MAX_ENTRY_LENGTH = 100


def check_entries(entries: list[str]) -> list[str]:
    """原样返回名单。

    Raises:
        ValueError: 超出数量与长度限制，消息可直接展示给管理员。
    """
    if len(entries) > MAX_ENTRIES:
        raise ValueError(f"每个名单最多 {MAX_ENTRIES} 条，当前 {len(entries)} 条")
    for entry in entries:
        if len(entry) > MAX_ENTRY_LENGTH:
            raise ValueError(
                f"每条最多 {MAX_ENTRY_LENGTH} 个字符：{entry[:20]}…",
            )
    return entries


def parse_lines(raw: str, simplify: Callable[[str], str]) -> list[str]:
    """每行一条，忽略空行，以及用 ``simplify`` 去掉变形后重复的内容。

    Raises:
        ValueError: 超出数量与长度限制。
    """
    entries: dict[str, str] = {}
    for line in raw.splitlines():
        if key := simplify(line):
            entries.setdefault(key, line.strip())
    return check_entries(list(entries.values()))
