"""让 Telegram 的指令菜单与功能开关、管理员名单保持一致。"""

import asyncio
import time

from fastapi import FastAPI
from loguru import logger
from telethon import errors

from services.bot_commands import Menu, MenuScope, build_menus

_CHECK_SECONDS = 15.0
_RETRY_SECONDS = 600.0


class CommandMenu:
    """记录各范围已经显示的菜单，只提交有变化的。"""

    def __init__(self, app: FastAPI) -> None:
        self._app = app
        self._shown: dict[MenuScope, Menu] = {}
        self._retry_at: dict[MenuScope, float] = {}

    async def update(self) -> None:
        """提交有变化的菜单；不再是管理员的，移除其专用菜单。"""
        client = self._app.state.telethon_client
        if not await client.is_connected():
            return
        menus = build_menus(self._app.state.admin_ids)
        for scope in [*menus, *(self._shown.keys() - menus.keys())]:
            menu = menus.get(scope, {})
            if self._shown.get(scope) == menu or time.monotonic() < self._retry_at.get(
                scope, 0
            ):
                continue
            try:
                await client.set_command_menu(menu, scope.place, scope.user_id)
            except (errors.RPCError, OSError, ValueError) as exc:
                self._postpone(scope, exc)
                continue
            self._retry_at.pop(scope, None)
            if scope in menus:
                self._shown[scope] = menu
            else:
                del self._shown[scope]

    def _postpone(self, scope: MenuScope, exc: Exception) -> None:
        """稍后重试；管理员不在主群时会一直失败，只在第一次写警告。"""
        logger.log(
            "DEBUG" if scope in self._retry_at else "WARNING",
            "更新指令菜单失败，稍后重试（{}，用户 {}）: {}",
            scope.place,
            scope.user_id or "全部",
            exc,
        )
        wait = exc.seconds or 0 if isinstance(exc, errors.FloodWaitError) else 0
        self._retry_at[scope] = time.monotonic() + max(_RETRY_SECONDS, wait)


async def keep_command_menu(app: FastAPI) -> None:
    """持续更新指令菜单，直到任务被取消。

    开关分散在多个设置页，删除服务器也可能关闭盲盒，因此定时对比，而不是逐处触发。
    """
    menu = CommandMenu(app)
    while True:
        try:
            await menu.update()
        except Exception as exc:  # pylint: disable=broad-exception-caught
            logger.exception("更新指令菜单时出错: {}", exc)
        await asyncio.sleep(_CHECK_SECONDS)
