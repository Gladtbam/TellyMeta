"""入群须知：新成员通过入群验证前必须阅读的内容。"""

from dataclasses import dataclass
from random import sample
from urllib.parse import urlsplit

from core.config import get_settings
from models.schemas import JoinNoticeConfigUpdateDto
from repositories.config_repo import ConfigRepository

_MAX_TEXT_LENGTH = 4000
_MAX_URL_LENGTH = 1000
_MAX_OPTION_LENGTH = 100
_MAX_WRONG_ANSWERS = 5
# 读完须知后至少留出的答题时间
_ANSWER_SECONDS = 60


def get_join_page_url() -> str:
    """返回小程序中入群验证页面的地址。"""
    return f"{get_settings().telegram_webapp_url.rstrip('/')}/webapp/join"


@dataclass(frozen=True, slots=True)
class JoinNotice:
    """已启用的入群须知。"""

    text: str
    url: str
    min_seconds: int
    question: str
    answer: str
    wrong_answers: tuple[str, ...]

    @classmethod
    def load(cls) -> JoinNotice | None:
        """读取当前的须知；未启用时返回 ``None``。"""
        config = ConfigRepository.get_join_notice_config()
        text, url = config["join_notice_text"], config["join_notice_url"]
        if not config["join_notice_enabled"] or not (text or url):
            return None
        return cls(
            text=text,
            url=url,
            min_seconds=config["join_notice_seconds"],
            question=config["join_notice_question"],
            answer=config["join_notice_answer"],
            wrong_answers=tuple(config["join_notice_wrong_answers"].splitlines()),
        )

    def wait_seconds(self, timeout_minutes: int) -> int:
        """返回最短阅读时长；验证时限后来被改短时相应缩短，否则没人能够通过。"""
        return min(self.min_seconds, max(0, timeout_minutes * 60 - _ANSWER_SECONDS))

    def shuffled_options(self) -> list[str]:
        """返回打乱顺序的题目选项；没有题目时为空。"""
        if not self.question:
            return []
        options = [self.answer, *self.wrong_answers]
        return sample(options, len(options))


def _is_web_url(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


def normalize_join_notice(
    payload: JoinNoticeConfigUpdateDto, timeout_minutes: int
) -> dict[str, str]:
    """校验管理员填写的须知，返回要保存的配置。

    Raises:
        ValueError: 内容无效，说明可直接展示给管理员。
    """
    text = payload.join_notice_text.strip()
    url = payload.join_notice_url.strip()
    seconds = payload.join_notice_seconds
    question = payload.join_notice_question.strip()
    answer = payload.join_notice_answer.strip()
    wrong_answers = list(
        dict.fromkeys(
            line
            for raw in payload.join_notice_wrong_answers.splitlines()
            if (line := raw.strip())
        )
    )

    if payload.join_notice_enabled and not (text or url):
        raise ValueError("请先填写须知正文或链接，再启用入群须知")
    if len(text) > _MAX_TEXT_LENGTH:
        raise ValueError(f"须知正文不能超过 {_MAX_TEXT_LENGTH} 字")
    if url and not (len(url) <= _MAX_URL_LENGTH and _is_web_url(url)):
        raise ValueError("链接无效，请填写以 http:// 或 https:// 开头的完整地址")
    if not 0 <= seconds <= ConfigRepository.MAX_JOIN_NOTICE_SECONDS:
        raise ValueError(
            f"最短阅读时长应为 0 到 {ConfigRepository.MAX_JOIN_NOTICE_SECONDS} 秒"
        )
    if payload.join_notice_enabled and seconds > timeout_minutes * 60 - _ANSWER_SECONDS:
        raise ValueError(
            f"验证时限是 {timeout_minutes} 分钟，最短阅读时长至少要给答题留出 1 分钟"
        )
    if question or answer or wrong_answers:
        if not question:
            raise ValueError("填写了答案，但没有填写题目")
        if not answer or not wrong_answers:
            raise ValueError("题目需要一个正确答案，以及至少一个错误答案")
        if "\n" in answer:
            raise ValueError("正确答案只能有一行")
        if answer in wrong_answers:
            raise ValueError("正确答案不能同时出现在错误答案里")
        if len(wrong_answers) > _MAX_WRONG_ANSWERS:
            raise ValueError(f"错误答案最多 {_MAX_WRONG_ANSWERS} 个")
        if max(map(len, (question, answer, *wrong_answers))) > _MAX_OPTION_LENGTH:
            raise ValueError(f"题目和每个答案不能超过 {_MAX_OPTION_LENGTH} 字")

    repo = ConfigRepository
    return {
        repo.KEY_JOIN_NOTICE_TEXT: text,
        repo.KEY_JOIN_NOTICE_URL: url,
        repo.KEY_JOIN_NOTICE_SECONDS: str(seconds),
        repo.KEY_JOIN_NOTICE_QUESTION: question,
        repo.KEY_JOIN_NOTICE_ANSWER: answer,
        repo.KEY_JOIN_NOTICE_WRONG_ANSWERS: "\n".join(wrong_answers),
        # 最后启用，避免新成员看到只更新了一半的内容
        repo.KEY_JOIN_NOTICE_ENABLED: "true"
        if payload.join_notice_enabled
        else "false",
    }
