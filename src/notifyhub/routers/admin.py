import os
import signal
import threading
import time

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .. import __version__
from ..channels import send
from ..service_compat import registered_event_types
from ..store import Store, enabled, redact_secret_text


class TestNotification(BaseModel):
    title: str = "Notify 测试通知"
    content: str = "通知渠道连接正常。"
    push_img_url: str | None = None
    push_link_url: str | None = None
    probe: bool = False


def _restart_process():
    time.sleep(0.75)
    os.kill(os.getpid(), signal.SIGTERM)


def build_admin_router(ctx) -> APIRouter:
    """构建管理后台状态、配置、模板、投递记录、导入导出与运行维护路由。"""
    router = APIRouter(prefix="/api/admin", dependencies=[Depends(ctx.auth.admin_auth)])

    @router.get("/status")
    def admin_status():
        store = ctx.store
        return {
            "version": __version__,
            "channels": len(store.channels),
            "routes": len(store.routes),
            "plugins": len(ctx.all_plugin_manifests()),
            "plugin_tasks": enabled(os.environ.get("PLUGIN_TASKS_ENABLED", "1")),
            "admin_restart": enabled(os.environ.get("ADMIN_RESTART_ENABLED", "0")),
            "password_change_required": ctx.auth.password_change_required(),
            "stats": store.dashboard_stats(),
            "deliveries": store.delivery_status(25),
        }

    @router.get("/config")
    def admin_config():
        return ctx.store.config

    @router.put("/config")
    def save_config(payload: dict = Body(...)):
        try:
            ctx.store.save_config(payload)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"code": 0, "message": "saved"}

    @router.get("/templates")
    def templates():
        return {"template": ctx.store.templates}

    @router.get("/event-types")
    def event_types():
        return {"event_types": registered_event_types()}

    @router.put("/templates")
    def save_templates(payload: dict = Body(...)):
        try:
            ctx.store.save_templates(payload)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return {"code": 0, "message": "saved"}

    @router.get("/records")
    def records(limit: int = 100):
        return ctx.store.recent_records(max(1, min(limit, 500)))

    @router.get("/deliveries")
    def deliveries(
        limit: int = 100,
        status: str | None = None,
        route_id: str | None = None,
        channel_name: str | None = None,
        error: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
    ):
        if status not in {None, "pending", "processing", "retry", "sent", "failed"}:
            raise HTTPException(400, "invalid delivery status")
        return ctx.store.delivery_status(max(1, min(limit, 500)), status, route_id, channel_name, error, date_from, date_to)

    @router.post("/deliveries/{delivery_id}/retry")
    def retry_delivery(delivery_id: int):
        if not ctx.store.retry_failed(delivery_id):
            raise HTTPException(404, "failed delivery not found")
        return {"code": 0, "message": "queued"}

    @router.post("/channels/{channel_name}/test")
    def test_channel(channel_name: str, payload: TestNotification):
        store = ctx.store
        channel = store.channel(channel_name)
        if not channel:
            raise HTTPException(404, "channel not found")
        if payload.probe:
            started = time.perf_counter()
            try:
                send(channel, {"title": payload.title, "content": payload.content, "push_img_url": payload.push_img_url, "push_link_url": payload.push_link_url})
                return {"code": 0, "message": "connection ok", "elapsed_ms": round((time.perf_counter() - started) * 1000), "status": 200}
            except Exception as exc:
                return JSONResponse({"code": 1, "message": "connection failed", "elapsed_ms": round((time.perf_counter() - started) * 1000), "error": redact_secret_text(exc)}, status_code=502)
        try:
            outbox_id = store.enqueue_channel(
                channel_name,
                payload.title,
                payload.content,
                payload.push_img_url,
                payload.push_link_url,
            )
        except KeyError as exc:
            raise HTTPException(404, "channel not found") from exc
        return {"code": 0, "message": "queued", "outbox_id": outbox_id}

    @router.get("/export")
    def export_config():
        store = ctx.store
        return {
            "version": 1,
            "config": store.config,
            "templates": {"template": store.templates},
            "plugins": store.list_plugin_configs(),
        }

    @router.put("/import")
    def import_config(payload: dict = Body(...)):
        store = ctx.store
        config = payload.get("config")
        templates = payload.get("templates")
        if not isinstance(config, dict) or not isinstance(templates, dict):
            raise HTTPException(400, "导入文件必须包含 config 和 templates")
        plugins = payload.get("plugins")
        try:
            Store.validate_config(config)
            Store.validate_templates(templates)
            Store.validate_plugin_configs(plugins)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        original_config = store.config_path.read_bytes()
        original_templates = store.templates_path.read_bytes()
        try:
            store.save_config(config)
            store.save_templates(templates)
            store.save_plugin_configs(plugins)
        except Exception:
            # 任一步写入失败时恢复双文件原始内容，避免出现只应用一半的半导入状态。
            store.config_path.write_bytes(original_config)
            store.templates_path.write_bytes(original_templates)
            raise
        return {"code": 0, "message": "imported"}

    @router.get("/logs")
    def logs(limit: int = 200):
        return list(ctx.log_buffer)[-max(1, min(limit, 500)):]

    @router.post("/restart", status_code=202)
    def restart_service():
        if not enabled(os.environ.get("ADMIN_RESTART_ENABLED", "0")):
            raise HTTPException(403, "当前部署未启用管理后台重启")
        threading.Thread(target=_restart_process, name="admin-restart", daemon=True).start()
        return {"code": 0, "message": "restarting"}

    return router
