"""托管 Mini App 前端构建产物。"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from loguru import logger
from starlette.exceptions import HTTPException
from starlette.responses import HTMLResponse, Response

if TYPE_CHECKING:
    from starlette.types import Receive, Scope, Send

MINIAPP_DIST = Path(__file__).resolve().parent.parent / "web" / "dist"

_NOT_BUILT_PAGE = """<!doctype html>
<html lang="zh-CN">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>小程序尚未构建</title>
<body style="font-family:system-ui;padding:24px;line-height:1.6">
<h1 style="font-size:20px">小程序尚未构建</h1>
<p>请在项目的 <code>web</code> 目录执行 <code>npm ci &amp;&amp; npm run build</code>，然后重启服务。</p>
"""


class MiniAppFiles(StaticFiles):
    """单页应用静态资源：未知路径交给前端路由处理，并按文件类型设置缓存策略。"""

    async def get_response(self, path: str, scope: Scope) -> Response:
        """返回构建产物；页面路径不存在时回退到 ``index.html``。

        Args:
            path: 相对于挂载点的请求路径。
            scope: 当前请求 ASGI 作用域。

        Returns:
            附带缓存控制头的响应对象。

        Raises:
            HTTPException: 分包文件不存在（例如发布新版本后请求旧文件）或方法不受支持。
        """
        is_asset = Path(path).parts[:1] == ("assets",)
        try:
            response = await super().get_response(path, scope)
        except HTTPException as exc:
            if exc.status_code != 404 or is_asset:
                raise
            response = await super().get_response("index.html", scope)

        # 分包文件名包含内容哈希，可长期缓存；页面入口每次都需向服务端校验，确保及时更新
        response.headers["Cache-Control"] = (
            "public, max-age=31536000, immutable" if is_asset else "no-cache"
        )
        return response


async def _not_built(scope: Scope, receive: Receive, send: Send) -> None:
    """前端尚未构建时返回说明页面。"""
    await HTMLResponse(_NOT_BUILT_PAGE, status_code=503)(scope, receive, send)


def mount_miniapp(app: FastAPI, dist: Path = MINIAPP_DIST) -> None:
    """将 Mini App 挂载到 ``/webapp``；缺少构建产物时不影响 Bot 启动。

    Args:
        app: FastAPI 应用。
        dist: 前端构建产物目录。
    """
    if (dist / "index.html").is_file():
        app.mount("/webapp", MiniAppFiles(directory=dist, html=True), name="miniapp")
        return
    logger.warning(
        "未找到小程序构建产物 {}，小程序暂不可用。请在 web 目录执行 npm ci && npm run build 后重启",
        dist,
    )
    app.mount("/webapp", _not_built, name="miniapp")
