from pathlib import Path
from urllib.parse import quote

from fastapi import APIRouter, Response
from fastapi.responses import JSONResponse

from .. import __version__

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def index_html() -> str:
    """为前端静态资源 URL 注入当前版本号，防止升级后浏览器命中旧缓存。"""
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for asset in ("/static/app.css", "/static/app.js"):
        html = html.replace(f'"{asset}"', f'"{asset}?v={quote(__version__)}"')
    return html


def build_system_router(ctx) -> APIRouter:
    """构建健康检查与管理控制台首页入口路由。"""
    router = APIRouter()

    @router.get("/healthz")
    def healthz():
        state = ctx.worker.health()
        if not state["healthy"]:
            return JSONResponse({"status": "degraded", "version": __version__, "worker": state}, status_code=503)
        return {"status": "ok", "version": __version__, "worker": state}

    @router.get("/")
    def index():
        return Response(index_html(), media_type="text/html; charset=utf-8", headers={"Cache-Control": "no-store"})

    return router
