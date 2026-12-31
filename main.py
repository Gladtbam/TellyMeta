from fastapi import FastAPI

from bootstrap.initialization import run_db_migrations
from bootstrap.lifespan import lifespan
from core.config import get_settings
from core.errors import register_exception_handlers
from core.log_setup import setup_logging
from core.static_files import mount_miniapp
from routes.giveaways_api import router as giveaways_router
from routes.health import router as health_router
from routes.join_api import router as join_router
from routes.member_services_api import router as member_services_router
from routes.miniapp_api import router as miniapp_router
from routes.request_guard import RequestGuard
from routes.settings_api import router as settings_router
from routes.trash_guides_api import router as trash_guides_router
from routes.webhooks import router as webhooks_router

setup_logging()
settings = get_settings()

# 小程序与 Webhook 的请求体都是小型 JSON，超过上限的请求直接拒绝，避免被大请求耗尽内存
MAX_REQUEST_BODY_BYTES = 4 * 1024 * 1024

app = FastAPI(
    lifespan=lifespan,
    # 不对外公开接口文档；前端类型由 scripts/export_miniapp_openapi.py 离线生成
    openapi_url=None,
    max_body_size=MAX_REQUEST_BODY_BYTES,
)
app.add_middleware(RequestGuard)
app.include_router(health_router)
app.include_router(webhooks_router)
app.include_router(settings_router)
app.include_router(miniapp_router)
app.include_router(join_router)
app.include_router(member_services_router)
app.include_router(giveaways_router)
app.include_router(trash_guides_router)

mount_miniapp(app)
register_exception_handlers(app)

if __name__ == "__main__":
    import uvicorn

    run_db_migrations()

    uvicorn.run(
        "main:app",
        host=settings.listen_host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        reload=False,
    )
