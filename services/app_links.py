"""小程序页面的链接。"""

from core.config import get_settings


def user_card_url(user_id: int) -> str:
    """返回在小程序中打开用户资料卡片的链接；没有配置 Bot 用户名时为空。"""
    bot_name = (get_settings().telegram_bot_name or "").lstrip("@").strip()
    return f"https://t.me/{bot_name}?startapp=user_info_{user_id}" if bot_name else ""
