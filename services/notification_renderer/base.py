"""渲染基础设施：有效经济上下文、渲染产物与通用文本片段。"""

from __future__ import annotations

import html
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from core.economy_policy import (
    evaluate_traffic_pack_access,
    is_traffic_auto_suspend_effective,
    is_traffic_effective,
    is_traffic_quota_limited,
    is_watch_time_effective,
    is_watch_time_renewal_open,
)
from core.telegram_message import TelegramMessage
from models.events import NotificationEvent
from repositories.config_repo import ConfigRepository

if TYPE_CHECKING:
    from models.orm import ServerInstance


# 仅匹配 Telegram HTML 支持的格式标签，避免将业务文本中已反转义的 `<...>` 误当成标签剥离
_TELEGRAM_TAG_RE = re.compile(
    r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|blockquote|tg-spoiler|a)(?:\s+[^>]*)?>",
    re.IGNORECASE,
)


# Telegram 单条消息的上限，按 UTF-16 单元计算（表情等字符占两个）
_MAX_MESSAGE_UNITS = 4096


def _truncate_text(value: Any, limit: int) -> str:
    """将文本安全裁剪至指定长度并附加省略号。"""
    if value is None:
        return ""
    text = str(value).strip()
    if len(text) <= limit:
        return text
    return f"{text[: max(0, limit - 3)].rstrip()}..."


def _telegram_html_to_plain(html_text: str) -> str:
    """将安全的 Telegram HTML 文本转换为供站内收件箱与运维日志展示的纯文本摘要。"""
    stripped = _TELEGRAM_TAG_RE.sub("", html_text)
    return TelegramMessage.collapse_blank_lines(html.unescape(stripped))


@dataclass(frozen=True, slots=True)
class EffectiveEconomyContext:
    """遵循 ADR-0004 的三体系有效经济开关快照（供渲染器按有效态裁剪文案）。"""

    points_enabled: bool = True
    points_renew_enabled: bool = True
    points_request_enabled: bool = True
    points_traffic_pack_enabled: bool = True
    points_warn_enabled: bool = True
    points_spam_enabled: bool = True
    points_checkin_enabled: bool = True
    points_chat_enabled: bool = True
    points_register_enabled: bool = True
    points_generate_code_enabled: bool = True
    watch_time_enabled: bool = True
    watch_time_renewal_open: bool = False
    traffic_enabled: bool = False
    traffic_limited: bool | None = None
    traffic_auto_suspend_enabled: bool = False
    traffic_pack_open: bool = False

    @property
    def effective_points_renew(self) -> bool:
        """积分续期是否有效开放（受全局积分总开关一票否决）。"""
        return bool(self.points_enabled and self.points_renew_enabled)

    @property
    def effective_points_request(self) -> bool:
        """积分求片是否有效开放（受全局积分总开关一票否决）。"""
        return bool(self.points_enabled and self.points_request_enabled)

    @property
    def effective_points_traffic_pack(self) -> bool:
        """积分兑换流量包子开关是否有效开放（受全局积分总开关一票否决）。"""
        return bool(self.points_enabled and self.points_traffic_pack_enabled)

    @property
    def effective_points_warn(self) -> bool:
        """管理员警告连带扣分是否有效开放（受全局积分总开关一票否决）。"""
        return bool(self.points_enabled and self.points_warn_enabled)

    @property
    def effective_points_spam(self) -> bool:
        """刷屏连带扣分是否有效开放（受全局积分总开关一票否决）。"""
        return bool(self.points_enabled and self.points_spam_enabled)

    @property
    def effective_points_register(self) -> bool:
        """积分自注册是否有效开放（受全局积分总开关一票否决）。"""
        return bool(self.points_enabled and self.points_register_enabled)

    @property
    def effective_points_generate_code(self) -> bool:
        """积分生成激活码是否有效开放（受全局积分总开关一票否决）。"""
        return bool(self.points_enabled and self.points_generate_code_enabled)

    @property
    def effective_watch_time_renewal(self) -> bool:
        """时长保活续期是否有效开放（受有效播放时长总开关一票否决）。"""
        return bool(self.watch_time_enabled and self.watch_time_renewal_open)

    @property
    def effective_traffic_pack(self) -> bool:
        """当前服务器是否允许展示与兑换当期流量包（积分 ∩ 有限流 ∩ 单服买包）。"""
        limited_ok = True if self.traffic_limited is None else self.traffic_limited
        return bool(
            self.effective_points_traffic_pack
            and self.traffic_enabled
            and limited_ok
            and self.traffic_pack_open
        )

    @classmethod
    def from_cache(
        cls,
        server: ServerInstance | None = None,
    ) -> EffectiveEconomyContext:
        """从全局配置缓存与可选目标服务器实例构造遵循 ADR-0004 的有效经济上下文。

        Args:
            server: 可选的目标媒体服务器实例；缺省时仅依据全局开关构建基础视图。

        Returns:
            计算完成一票否决后的 ``EffectiveEconomyContext`` 实例。
        """
        points_enabled = ConfigRepository.is_points_enabled_from_cache()
        points_pack = ConfigRepository.is_points_feature_enabled_from_cache(
            ConfigRepository.KEY_ENABLE_POINTS_TRAFFIC_PACK
        )
        global_watch = ConfigRepository.is_watch_time_enabled_from_cache()
        global_traffic = ConfigRepository.is_traffic_enabled_from_cache()

        watch_time_effective = (
            is_watch_time_effective(global_watch, server)
            if server is not None
            else global_watch
        )
        watch_renewal_open = (
            is_watch_time_renewal_open(global_watch, server)
            if server is not None
            else False
        )
        traffic_effective = (
            is_traffic_effective(global_traffic, server)
            if server is not None
            else global_traffic
        )
        traffic_limited = (
            is_traffic_quota_limited(global_traffic, server)
            if server is not None
            else None
        )
        traffic_auto_suspend = (
            is_traffic_auto_suspend_effective(global_traffic, server)
            if server is not None
            else False
        )
        traffic_pack_open = (
            evaluate_traffic_pack_access(
                server,
                points_pack_allowed=points_pack,
                points_pack_reason="",
                global_traffic_enabled=global_traffic,
            )[0]
            if server is not None
            else False
        )

        return cls(
            points_enabled=points_enabled,
            points_renew_enabled=ConfigRepository.is_points_feature_enabled_from_cache(
                ConfigRepository.KEY_ENABLE_POINTS_RENEW
            ),
            points_request_enabled=ConfigRepository.is_points_feature_enabled_from_cache(
                ConfigRepository.KEY_ENABLE_POINTS_REQUEST
            ),
            points_traffic_pack_enabled=points_pack,
            points_warn_enabled=ConfigRepository.is_points_feature_enabled_from_cache(
                ConfigRepository.KEY_ENABLE_POINTS_WARN
            ),
            points_spam_enabled=ConfigRepository.is_points_feature_enabled_from_cache(
                ConfigRepository.KEY_ENABLE_POINTS_SPAM
            ),
            points_checkin_enabled=ConfigRepository.is_points_feature_enabled_from_cache(
                ConfigRepository.KEY_ENABLE_POINTS_CHECKIN
            ),
            points_chat_enabled=ConfigRepository.is_points_feature_enabled_from_cache(
                ConfigRepository.KEY_ENABLE_POINTS_CHAT
            ),
            points_register_enabled=ConfigRepository.is_points_feature_enabled_from_cache(
                ConfigRepository.KEY_ENABLE_POINTS_REGISTER
            ),
            points_generate_code_enabled=ConfigRepository.is_points_feature_enabled_from_cache(
                ConfigRepository.KEY_ENABLE_POINTS_GENERATE_CODE
            ),
            watch_time_enabled=watch_time_effective,
            watch_time_renewal_open=watch_renewal_open,
            traffic_enabled=traffic_effective,
            traffic_limited=traffic_limited,
            traffic_auto_suspend_enabled=traffic_auto_suspend,
            traffic_pack_open=traffic_pack_open,
        )


@dataclass(frozen=True, slots=True)
class RenderedNotification:
    """统一通知渲染产物，同时覆盖 Telegram 出站消息与站内/运维摘要展示。"""

    event: NotificationEvent
    title: str
    plain_summary: str
    telegram_html: str
    buttons: list[Any] | None = None
    image: Any = None
    action_url: str | None = None


def _make_rendered(
    event: NotificationEvent,
    *,
    title: str,
    telegram_html: str,
    plain_summary: str | None = None,
    buttons: list[Any] | None = None,
    image: Any = None,
    action_url: str | None = None,
) -> RenderedNotification:
    """统一标准化换行、裁剪标题长度并生成安全双端通知输出。"""
    normalized_html = TelegramMessage.collapse_blank_lines(telegram_html)
    visible_text = _telegram_html_to_plain(normalized_html)
    if len(visible_text.encode("utf-16-le")) // 2 > _MAX_MESSAGE_UNITS:
        # 超长消息会被 Telegram 拒绝；放弃排版也要保证送达
        clipped = _truncate_text(visible_text, _MAX_MESSAGE_UNITS // 2)
        normalized_html = html.escape(clipped)
    normalized_summary = (
        TelegramMessage.collapse_blank_lines(plain_summary)
        if plain_summary is not None
        else _telegram_html_to_plain(normalized_html)
    )
    safe_title = _truncate_text(title, 200) or event.value
    return RenderedNotification(
        event=event,
        title=safe_title,
        plain_summary=normalized_summary,
        telegram_html=normalized_html,
        buttons=buttons,
        image=image,
        action_url=action_url,
    )


def _format_duration_seconds(seconds: int) -> str:
    """将播放时长秒数格式化为可读的中文时长字符串。"""
    secs = max(0, int(seconds))
    hours, rem = divmod(secs, 3600)
    minutes = rem // 60
    if hours > 0 and minutes > 0:
        return f"{hours} 小时 {minutes} 分钟"
    if hours > 0:
        return f"{hours} 小时"
    if minutes > 0:
        return f"{minutes} 分钟"
    return f"{secs} 秒"


def _format_expandable_quote(
    text: str | None,
    *,
    limit: int = 200,
    prefix: str = "",
) -> str:
    """将长简介或种子名安全包装为 Telegram 可折叠引用块 ``<blockquote expandable>``。"""
    clipped = _truncate_text(text, limit)
    if not clipped:
        return ""
    body = f"{prefix}{clipped}" if prefix else clipped
    return TelegramMessage.render_html(t"<blockquote expandable>{body}</blockquote>")


def _format_year_part(year: int | str | None) -> str:
    """格式化有效年份括号后缀；为空或 0 时返回空字符串。"""
    if year is None:
        return ""
    text = str(year).strip()
    if not text or text == "0":
        return ""
    return f" ({text})"


def _join_card_sections(
    header_html: str,
    body_lines: Sequence[str],
    footer_html: str,
) -> str:
    """将 Notifiarr 风格卡片的标题、非空正文字段行与页脚组装为无多余空行的紧凑 HTML。"""
    cleaned_body = "\n".join(line for line in body_lines if line and line.strip())
    sections = [s for s in (header_html, cleaned_body, footer_html) if s and s.strip()]
    return TelegramMessage.collapse_blank_lines("\n\n".join(sections))


def _safe_http_url(url: str | None) -> str | None:
    """校验并过滤不安全协议链接，仅放行 ``http://`` 与 ``https://`` URL。"""
    if not url:
        return None
    cleaned = url.strip()
    if cleaned.startswith(("https://", "http://")):
        return cleaned
    return None


def _render_labeled_text_block(
    label: str, text: str | None, *, limit: int = 360
) -> str:
    """将可选长文本安全渲染为带标签的单行 HTML 片段，为空时返回空串。"""
    cleaned = _truncate_text(text, limit)
    if not cleaned:
        return ""
    return TelegramMessage.render_html(t"{label}: {cleaned}")


def _format_bullet_preview(
    items: Sequence[str], *, label: str = "", max_items: int = 8
) -> str:
    """将文本列表格式化为安全转义的多行项目符号片段，超过上限时附汇总提示。"""
    cleaned = [str(item).strip() for item in items if str(item).strip()]
    if not cleaned:
        return ""
    lines: list[str] = []
    if label:
        lines.append(TelegramMessage.render_html(t"<b>{label}:</b>"))
    for entry in cleaned[:max_items]:
        lines.append(TelegramMessage.render_html(t"• {_truncate_text(entry, 160)}"))
    if len(cleaned) > max_items:
        lines.append(
            TelegramMessage.render_html(
                t"• 其余 {len(cleaned) - max_items} 项已省略（共 {len(cleaned)} 项）"
            )
        )
    return "\n".join(lines)


def _render_ops_card(
    event: NotificationEvent,
    *,
    emoji: str,
    header: str,
    title: str,
    fields: Sequence[tuple[str, Any]],
    blocks: Sequence[str] = (),
    hashtag: str = "#运维告警",
    action_url: str | None = None,
) -> RenderedNotification:
    """共享渲染系统运维告警与定时摘要卡片，统一转义键值并折叠空白行。"""
    kv_lines: list[str] = []
    for label, raw_val in fields:
        if raw_val is None:
            continue
        text = str(raw_val).strip()
        if not text:
            continue
        kv_lines.append(TelegramMessage.render_html(t"{label}: <code>{text}</code>"))
    kv_block = "\n".join(kv_lines)
    extra_block = "\n\n".join(b for b in blocks if b and b.strip())
    html_text = TelegramMessage.render_html(
        t"""\
        {emoji} <b>{header}</b>

        {kv_block:raw}

        {extra_block:raw}

        {hashtag}""",
        collapse_blank_lines=True,
    )
    return _make_rendered(
        event,
        title=title,
        telegram_html=html_text,
        action_url=action_url,
    )
