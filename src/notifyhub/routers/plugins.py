import asyncio
import logging

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from .. import plugin_store as plugin_store_module

logger = logging.getLogger("notifyhub")


class PluginSourcesRequest(BaseModel):
    sources: list[str]


class PluginInstallRequest(BaseModel):
    source_url: str
    plugin_id: str


class PluginTestRequest(BaseModel):
    route_id: str | None = None
    title: str = "插件测试通知"
    content: str = "这是一条来自插件的测试通知，用于验证插件配置的通知通道。"
    push_img_url: str | None = None
    push_link_url: str | None = None


def plugin_sources_from_store(store) -> list[str]:
    return list(store.config.get("app", {}).get("plugin_sources") or [])


def build_plugins_admin_router(ctx) -> APIRouter:
    """构建管理后台插件列表、配置、日志、测试及插件商店管理路由。"""
    router = APIRouter(prefix="/api/admin", dependencies=[Depends(ctx.auth.admin_auth)])

    @router.get("/plugins")
    def plugins():
        store = ctx.store
        builtin = ctx.builtin_plugin_manifests
        supervisor = ctx.plugin_supervisor
        items = []
        for manifest in ctx.all_plugin_manifests():
            plugin_id = str(manifest.get("id") or "")
            if manifest in builtin:
                runtime = "builtin"
                running = True
                health_status = "healthy"
                restart_count = 0
                last_error = None
                worker = {"worker_mode": "builtin", "pool_id": None}
            else:
                runtime = "worker"
                # 仅调用一次 status()，避免同一插件重复加锁查询状态
                status = supervisor.status(plugin_id) or {}
                running = bool(status.get("running", False))
                health_status = status.get("health_status") or ("healthy" if running else "stopped")
                restart_count = int(status.get("restart_count") or 0)
                last_error = status.get("last_error")
                info = getattr(supervisor, "worker_info", None)
                worker = (info(plugin_id) if callable(info) else None) or {"worker_mode": "isolated", "pool_id": None}
            items.append(
                {
                    **manifest,
                    "has_frontend": (store.plugins_dir / plugin_id / "frontend").is_dir(),
                    "runtime": runtime,
                    "running": running,
                    "health_status": health_status,
                    "restart_count": restart_count,
                    "last_error": last_error,
                    "worker_mode": worker.get("worker_mode"),
                    "pool_id": worker.get("pool_id"),
                }
            )
        return items

    @router.get("/plugins/{plugin_id}/logs")
    def plugin_logs(plugin_id: str, limit: int = 200):
        manifest = next((x for x in ctx.all_plugin_manifests() if str(x.get("id") or "") == plugin_id), None)
        if not manifest:
            raise HTTPException(404, "plugin not found")
        if manifest in ctx.builtin_plugin_manifests:
            items = [item for item in ctx.log_buffer if plugin_id in str(item.get("logger") or "") or plugin_id in str(item.get("message") or "")]
            return items[-max(1, min(limit, 500)):]
        return ctx.plugin_supervisor.logs(plugin_id, limit)

    @router.get("/plugin-store")
    def plugin_store_catalog():
        return ctx.plugin_store.catalog(plugin_sources_from_store(ctx.store))

    @router.put("/plugin-store/sources")
    def save_plugin_sources(payload: PluginSourcesRequest):
        sources = []
        for source in payload.sources:
            source = str(source or "").strip()
            if not source or source in sources:
                continue
            try:
                plugin_store_module._validate_remote_url(source)
            except ValueError as exc:
                raise HTTPException(400, str(exc)) from exc
            sources.append(source)
        if len(sources) > 10:
            raise HTTPException(400, "最多可添加 10 个插件源")
        store = ctx.store
        config = store.config
        config["app"] = {**config.get("app", {}), "plugin_sources": sources}
        store.save_config(config)
        return {"code": 0, "message": "saved", "sources": sources}

    @router.post("/plugin-store/install")
    async def install_plugin(payload: PluginInstallRequest):
        if payload.source_url not in plugin_sources_from_store(ctx.store):
            raise HTTPException(400, "请先添加并保存该插件源")
        plugin_store = ctx.plugin_store
        supervisor = ctx.plugin_supervisor
        try:
            result = await asyncio.to_thread(plugin_store.install, payload.source_url, payload.plugin_id)
            try:
                hot = await asyncio.to_thread(supervisor.reload, payload.plugin_id)
            except Exception as exc:
                if result.get("backup"):
                    await asyncio.to_thread(plugin_store.restore, payload.plugin_id, result["backup"])
                else:
                    await asyncio.to_thread(plugin_store.uninstall, payload.plugin_id)
                logger.exception("plugin hot update failed and was rolled back: %s", payload.plugin_id)
                raise HTTPException(400, f"插件热更新失败，已自动回滚: {exc}") from exc
            return {**result, **hot, "backup": result.get("backup")}
        except KeyError as exc:
            raise HTTPException(404, "插件源中没有找到该插件") from exc
        except (ValueError, httpx.HTTPError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.delete("/plugin-store/plugins/{plugin_id}")
    async def uninstall_plugin(plugin_id: str):
        try:
            result = await asyncio.to_thread(ctx.plugin_store.uninstall, plugin_id)
            await asyncio.to_thread(ctx.plugin_supervisor.stop, plugin_id)
            return {**result, "hot_applied": True, "restart_required": False}
        except KeyError as exc:
            raise HTTPException(404, "插件未安装") from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @router.get("/plugins/{plugin_id}/config")
    def plugin_config(plugin_id: str):
        return ctx.store.get_plugin_config(plugin_id)

    @router.put("/plugins/{plugin_id}/config")
    def save_plugin_config(plugin_id: str, payload: dict = Body(...)):
        manifest = next((x for x in ctx.all_plugin_manifests() if x.get("id") == plugin_id), None)
        if not manifest:
            raise HTTPException(404, "plugin not found")
        ctx.store.save_plugin_config(
            plugin_id,
            manifest.get("name") or plugin_id,
            payload,
            1,
        )
        return {"code": 0, "message": "saved"}

    @router.post("/plugins/{plugin_id}/test")
    def test_plugin_notification(plugin_id: str, payload: PluginTestRequest):
        manifest = next((x for x in ctx.all_plugin_manifests() if str(x.get("id") or "") == plugin_id), None)
        if not manifest:
            raise HTTPException(404, "plugin not found")
        if "notify.action" not in (manifest.get("capabilities") or []):
            raise HTTPException(400, "该插件不支持通知测试")
        store = ctx.store
        config = store.get_plugin_config(plugin_id) or {}
        route_id = str(payload.route_id or config.get("route_id") or config.get("notify_route") or config.get("notify_route_id") or "").strip()
        if not route_id and len(store.routes) == 1:
            route_id = str(store.routes[0].get("route_id") or "")
        if not route_id:
            raise HTTPException(400, "请先为插件配置通知通道，或在测试时选择一个通知通道")
        try:
            outbox_id = store.enqueue_router(route_id, payload.title, payload.content, payload.push_img_url, payload.push_link_url)
        except (KeyError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        logger.info("plugin notification test queued: %s route=%s outbox=%s", plugin_id, route_id, outbox_id)
        return {"code": 0, "queued": True, "outbox_id": outbox_id, "plugin_id": plugin_id, "route_id": route_id}

    return router


def build_plugin_proxy_router(ctx) -> APIRouter:
    """构建受鉴权保护的第三方插件通配 HTTP 代理路由（必须在内置插件路由之后挂载）。"""
    router = APIRouter()

    @router.api_route("/api/plugins/{plugin_id}/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
    async def plugin_proxy(plugin_id: str, path: str, request: Request):
        supervisor = ctx.plugin_supervisor
        if not ctx.auth.plugin_path_public(supervisor, plugin_id, path) and not ctx.auth.request_is_admin(request):
            if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
                return RedirectResponse("/#plugins", status_code=303)
            raise HTTPException(401, "authentication required")
        return await supervisor.proxy(plugin_id, path, request)

    return router
