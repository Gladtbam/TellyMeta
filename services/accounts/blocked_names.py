"""不能用作媒体账号用户名的名称，防止有人冒充管理员或官方。"""

import re
import unicodedata

from repositories.config_repo import ConfigRepository
from services.word_lists import parse_lines

_SEPARATOR = re.compile(r"[\s,，、;；]+")
_ACCENTS = re.compile("[\u0300-\u036f]")
# 忽略大小写后，看起来与拉丁字母一样的西里尔与希腊字母
_LOOKALIKES = str.maketrans("авекмнорстухіјѕԁαορν", "abekmhopctyxijsdaopv")


def _simplify(text: str) -> str:
    """只留下文字和数字，并统一大小写、全半角、重音与形近字母，避免稍作变形就能绕过。"""
    text = _ACCENTS.sub("", unicodedata.normalize("NFKD", text).casefold())
    text = "".join(char for char in text if unicodedata.category(char)[0] in "LMN")
    return unicodedata.normalize("NFC", text).translate(_LOOKALIKES)


def parse_blocked_names(raw: str) -> list[str]:
    """解析名单，以换行、空格、逗号或顿号分隔；用户名中不会出现这些字符。

    Raises:
        ValueError: 超出数量与长度限制。
    """
    return parse_lines(_SEPARATOR.sub("\n", raw), _simplify)


def find_blocked_reason(name: str) -> str:
    """返回不能使用该用户名的原因，可直接展示给用户；可以使用时返回空字符串。"""
    config = ConfigRepository.get_username_config()
    simplified = _simplify(name)
    without_digits = re.sub(r"^\d+|\d+$", "", simplified)
    for entry in config["blocked_usernames"].splitlines():
        if (key := _simplify(entry)) and key in {simplified, without_digits}:
            return f"「{entry}」是保留名称，加上数字或符号也不能用作用户名，请换一个。"
    for entry in config["blocked_username_words"].splitlines():
        if (word := _simplify(entry)) and word in simplified:
            return f"用户名不能包含「{entry}」，请换一个。"
    return ""
