"""对外接口的登记处：新增路由文件时只需在这里加一行。"""

from fastapi import APIRouter

from routes.accounts_api import router as accounts_router
from routes.admin_users_api import router as admin_users_router
from routes.giveaways_api import router as giveaways_router
from routes.join_api import router as join_router
from routes.member_services_api import router as member_services_router
from routes.miniapp_api import router as miniapp_router
from routes.notification_settings_api import router as notification_settings_router
from routes.requests_api import router as requests_router
from routes.servers_api import router as servers_router
from routes.settings_api import router as settings_router
from routes.sudoku_api import router as sudoku_router
from routes.trash_guides_api import router as trash_guides_router

# 小程序使用的全部接口，前端类型也由它们生成
MINIAPP_ROUTERS: tuple[APIRouter, ...] = (
    settings_router,
    notification_settings_router,
    servers_router,
    miniapp_router,
    admin_users_router,
    accounts_router,
    requests_router,
    sudoku_router,
    join_router,
    member_services_router,
    giveaways_router,
    trash_guides_router,
)
