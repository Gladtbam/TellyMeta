"""导出 Mini App 所用接口的 OpenAPI 描述，供前端生成 TypeScript 类型。

用法: ``python -m scripts.export_miniapp_openapi <输出路径>``
"""

import json
import sys
from pathlib import Path

from fastapi import FastAPI

from routes.giveaways_api import router as giveaways_router
from routes.join_api import router as join_router
from routes.member_services_api import router as member_services_router
from routes.miniapp_api import router as miniapp_router
from routes.settings_api import router as settings_router
from routes.trash_guides_api import router as trash_guides_router


def main() -> None:
    """仅挂载 Mini App 与设置路由，避免混入 Webhook 使用的第三方模型。"""
    app = FastAPI(title="TellyMeta Mini App")
    app.include_router(settings_router)
    app.include_router(miniapp_router)
    app.include_router(join_router)
    app.include_router(member_services_router)
    app.include_router(giveaways_router)
    app.include_router(trash_guides_router)
    Path(sys.argv[1]).write_text(
        json.dumps(app.openapi(), ensure_ascii=False, indent=2), encoding="utf-8"
    )


if __name__ == "__main__":
    main()
