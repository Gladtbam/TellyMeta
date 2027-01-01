"""本 Bot 的全部指令：帮助、Telegram 的指令菜单与指令名单都以这里为准。"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Literal, NamedTuple

from core.config import get_settings
from repositories.config_repo import ConfigRepository
from services.giveaways.blind_boxes import is_open as is_blind_box_open
from services.group_filter import current_rules

# 私聊、主群、主群以外的群组
type Place = Literal["private", "main_group", "other_groups"]


@dataclass(frozen=True, slots=True)
class Command:
    """一条指令。

    Attributes:
        name: 指令名，不含 ``/``。
        summary: 在帮助与菜单中的说明；留空时不显示，但仍视为本 Bot 的指令。
        places: 在哪些地方的菜单中显示。
        is_admin_only: 只有 Bot 管理员可以使用。
        is_enabled: 对应的功能是否开启。
        usage: 管理员漏写参数时的提示，从菜单中点选的指令不带参数。
    """

    name: str
    summary: str = ""
    places: tuple[Place, ...] = ("main_group",)
    is_admin_only: bool = False
    is_enabled: Callable[[], bool] = lambda: True
    usage: str = ""


def _is_checkin_enabled() -> bool:
    return ConfigRepository.is_points_feature_enabled(
        ConfigRepository.KEY_ENABLE_POINTS_CHECKIN
    )


COMMANDS = (
    Command("start", "开始使用，或继续入群验证", ("private",)),
    Command("help", "查看可用的指令", ("private", "main_group")),
    Command("checkin", "每日签到", is_enabled=_is_checkin_enabled),
    Command("box", "花积分开盲盒", is_enabled=is_blind_box_open),
    Command("chat_id", "查看当前群组的 ID", ("other_groups",)),
    Command("info", "查看用户信息，需回复对方的消息", is_admin_only=True),
    Command("warn", "警告用户，需回复对方的消息", is_admin_only=True),
    Command(
        "change",
        "修改积分，需回复对方的消息并写上分数",
        is_admin_only=True,
        is_enabled=ConfigRepository.is_points_enabled,
        usage="请回复对方的消息，并在指令后写上分数，例如 `/change 10` 或 `/change -5`。",
    ),
    Command("kick", "踢出群组并删除媒体账号，需回复对方的消息", is_admin_only=True),
    Command("ban", "只在群组中封禁，需回复对方的消息", is_admin_only=True),
    Command("del", "只删除媒体账号，需回复对方的消息", is_admin_only=True),
    Command(
        "settle",
        "立即结算发言积分",
        is_admin_only=True,
        is_enabled=ConfigRepository.is_points_enabled,
    ),
    Command(
        "drop",
        "立即开始一局小游戏，后面可写类型或 cancel",
        is_admin_only=True,
        is_enabled=ConfigRepository.is_chat_drop_games_enabled,
    ),
    Command(
        "bind",
        "把通知绑定到当前话题",
        is_admin_only=True,
        usage="请在话题中发送，并写上服务器 ID 与通知类型，例如 `/bind 1 notify` 或 `/bind global ops_alert`。",
    ),
    Command("cancel"),  # 只在上传字幕的对话中使用，由对话中的提示说明
)

# 包括因功能关闭而暂时不可用的；白名单不限制它们
OWN_COMMANDS = frozenset(command.name for command in COMMANDS)


def find_available(name: str) -> Command | None:
    """按名称查找指令；不是本 Bot 的指令或对应的功能已关闭时返回 ``None``。"""
    return next((c for c in COMMANDS if c.name == name and c.is_enabled()), None)


def describe_commands(*, is_admin: bool) -> str:
    """列出当前可用的指令，供 ``/help`` 使用；管理员指令只对管理员显示。"""
    return "\n".join(
        f"/{c.name} - {'[管理员]' if c.is_admin_only else ''}{c.summary}"
        for c in COMMANDS
        if c.summary and c.is_enabled() and (is_admin or not c.is_admin_only)
    )


class MenuScope(NamedTuple):
    """指令菜单的显示范围；``user_id`` 不为空时只对主群中的这个人显示。"""

    place: Place
    user_id: int | None = None


type Menu = dict[str, str]


def build_menus(admin_ids: Iterable[int]) -> dict[MenuScope, Menu]:
    """生成各范围应显示的指令及说明。

    普通成员的菜单不含管理员指令，也不含被指令名单禁用的：点选后会受到警告。
    """
    shown = [c for c in COMMANDS if c.summary and c.is_enabled()]
    rules, bot_name = current_rules(), get_settings().telegram_bot_name

    def is_forbidden(name: str) -> bool:
        violation = rules.check(
            # 从菜单中点选时，Telegram 会自动加上 Bot 的用户名
            f"/{name}@{bot_name.lstrip('@')}",
            own_commands=OWN_COMMANDS,
            bot_name=bot_name,
        )
        return violation is not None

    def pick(place: Place) -> Menu:
        return {
            c.name: c.summary
            for c in shown
            if place in c.places and not c.is_admin_only
        }

    members = pick("main_group")
    admins = {c.name: c.summary for c in shown if "main_group" in c.places}
    menus = {
        MenuScope("private"): pick("private"),
        MenuScope("other_groups"): pick("other_groups"),
        MenuScope("main_group"): {
            name: summary for name, summary in members.items() if not is_forbidden(name)
        },
    }
    for admin_id in sorted(admin_ids):
        menus[MenuScope("main_group", admin_id)] = admins
    return menus
