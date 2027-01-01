"""隐去通知中的服务器路径：通知可能发到群里，不能暴露目录结构。"""

import re

# 绝对路径的开头：``/``、``C:\`` 或 ``\\``（网络共享）
_ROOT = r"(?:/(?=[^\s/])|[A-Za-z]:[\\/]|\\\\)"
# 不会出现在文件名里、可以认定路径已经结束的标点
_ENDINGS = r"""\n'"”’:：;；|<>*?"""

# 目录名可以含空格，因此一直匹配到最后一个分隔符；
# 遇到另一条路径的开头、“分隔符 + 空格”或引号等标点时视为路径已结束
_DIRECTORIES = re.compile(
    rf"""
    (?:
        (?<![^\s'"“‘(\[（【「『=:：,，;；]){_ROOT}
        # 紧跟在汉字后面时要求是英文开头的多级目录，避免误伤“动作/冒险”这类写法
        |(?<=[\u3400-\u9fff])(?:/(?=[A-Za-z0-9_.-]+/)|[A-Za-z]:[\\/]|\\\\)
    )
    (?:
        (?:(?!\s{_ROOT}|(?<=[\\/])\s)(?:[^{_ENDINGS}]|'(?=\w)))*
        [\\/]
    )?
    """,
    re.VERBOSE,
)
_NAME_START = re.compile(rf"[^\s{_ENDINGS}]")
_SEPARATORS = re.compile(r"[\\/]+")


def file_name(path: str, *, parents: int = 0) -> str:
    """返回路径末尾的文件或文件夹名；``parents`` 为额外保留的上级目录层数。"""
    names = [name for name in _SEPARATORS.split(path.strip()) if name]
    return "/".join(names[-1 - parents :])


def hide_paths(text: str) -> str:
    """将文字中的绝对路径缩短为 ``…/最后一级``，网址与相对路径保持不变。"""

    def shorten(match: re.Match[str]) -> str:
        if _NAME_START.match(text, match.end()):
            return "…/"
        # 路径以分隔符结尾，最后一级已包含在匹配内容中
        return f"…/{file_name(match[0])}"

    return _DIRECTORIES.sub(shorten, text)
