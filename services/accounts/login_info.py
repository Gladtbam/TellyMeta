"""注册与重置密码后发给用户的登录信息。"""

from core.telegram_message import TelegramMessage
from models.orm import MEDIA_SERVER_LABELS, ServerInstance


def render_login_info(server: ServerInstance, username: str, password: str) -> str:
    """渲染服务器类型、地址与账号密码。

    第三方播放器要求先选服务器类型，选错时只提示连接失败；地址本身往往看不出类型，
    因此写明该选哪一种。
    """
    label = MEDIA_SERVER_LABELS.get(server.server_type, server.server_type)
    others = "、".join(name for name in MEDIA_SERVER_LABELS.values() if name != label)
    return TelegramMessage.render_markdown(t"""\
        服务器: `{server.name}`
        类型: **{label}**
        地址: `{server.display_url}`
        用户名: `{username}`
        密码: `{password}`

        ⚠️ 在播放器中添加服务器时，请选 **{label}**，不要选 {others}。""")
