import hashlib
import json
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

from ..auth import api_auth
from ..service_compat import normalize_escaped_line_breaks, parse_emby, parse_pve, parse_watchtower
from ..store import enabled

LEGACY_COVER_URL = "https://nanako-1253183981.cos.ap-guangzhou.myqcloud.com/project/notifyhub/coverimg"


class NotifyRequest(BaseModel):
    route_id: str
    title: str
    content: str
    push_img_url: str | None = None
    push_link_url: str | None = None


def notify_error(message: str) -> JSONResponse:
    """返回兼容旧版客户端契约的 400 JSON 错误响应。"""
    return JSONResponse({"success": False, "errorCode": 1, "message": message}, status_code=400)


def active_route(store, route_id: str):
    """查询并确认目标路由存在且处于激活状态。"""
    route = store.route(route_id)
    return route if route and enabled(route.get("active", True)) else None


def classify_pve_status(value) -> str:
    """将 PVE 任务状态文本归一化为 healthy / error / warning。"""
    normalized = str(value or "").strip().lower()
    failed_words = ("failed", "failure", "error", "aborted", "timeout")
    success_words = ("successful", "success", "completed", "complete", " ok", "ok ")
    if any(word in normalized for word in failed_words):
        return "error"
    if normalized == "ok" or any(word in normalized for word in success_words):
        return "healthy"
    return "warning"


def enqueue(store, payload: NotifyRequest):
    """将通用通知请求校验后写入对应路由的持久化队列。"""
    route = active_route(store, payload.route_id)
    if not route:
        return notify_error(f"未找到或未激活的通道: {payload.route_id}")
    title = payload.title
    offline_suffix = " 又有设备离线啦～"
    if route.get("route_name") == "哪吒监控" and title.endswith(offline_suffix):
        if title.startswith("[事件] "):
            title = f"🔴 设备离线｜{title.removeprefix('[事件] ').removesuffix(offline_suffix)}"
        elif title.startswith("[恢复] "):
            title = f"✅ 设备恢复｜{title.removeprefix('[恢复] ').removesuffix(offline_suffix)}"
        monitor_status = "up" if title.startswith("✅") else "down"
        monitor_name = title.split("｜", 1)[-1]
        entity = "nezha:" + hashlib.sha256(payload.route_id.encode()).hexdigest()[:12]
        store.update_monitor("nezha", entity, monitor_name, "host", monitor_status, title)
    try:
        store.enqueue_router(
            payload.route_id,
            title,
            normalize_escaped_line_breaks(payload.content),
            payload.push_img_url,
            payload.push_link_url,
        )
    except KeyError:
        return notify_error(f"未找到或未激活的通道: {payload.route_id}")
    except ValueError as exc:
        return notify_error(str(exc))
    return {
        "success": True,
        "errorCode": 0,
        "message": "通知已进入发送队列",
        "data": {"route_id": payload.route_id, "channels": list(route.get("channel_name") or [])},
    }


def enqueue_event(
    store,
    route_id: str,
    event: str,
    template_type: str,
    context: dict,
    message: str,
    push_img_url=None,
    push_link_url=None,
    fallback_img_url=None,
):
    """使用模板引擎渲染第三方兼容事件并投递到指定路由队列。"""
    route = active_route(store, route_id)
    if not route:
        return notify_error(f"未找到或未激活的通道: {route_id}")
    try:
        title, content = store.render_event(route, template_type, context)
        image = (route.get("push_img") or fallback_img_url) if push_img_url is None else push_img_url
        store.enqueue_router(route_id, title, content, image, push_link_url)
    except ValueError as exc:
        return notify_error(str(exc))
    return {
        "success": True,
        "errorCode": 0,
        "message": message,
        "data": {
            "route_id": route_id,
            "event": event,
            "template_type": template_type,
            "channels": list(route.get("channel_name") or []),
        },
    }


def build_ingest_router(ctx) -> APIRouter:
    """构建通用通知及 Bark / Emby / Watchtower / PVE 兼容入站路由。"""
    router = APIRouter(prefix="/api/service", dependencies=[Depends(api_auth)])

    @router.post("/notify")
    def notify(
        payload: object = Body(default=None),
        route_id: str | None = None,
        title: str | None = None,
        content: str | None = None,
        push_img_url: str | None = None,
        push_link_url: str | None = None,
    ):
        if isinstance(payload, (str, bytes)):
            try:
                payload = json.loads(payload)
            except (json.JSONDecodeError, UnicodeDecodeError):
                pass
        if payload is None:
            payload = {}
        if not isinstance(payload, dict):
            return notify_error("请求体不是合法的JSON格式")
        query_values = {
            "route_id": route_id,
            "title": title,
            "content": content,
            "push_img_url": push_img_url,
            "push_link_url": push_link_url,
        }
        payload = {**{key: value for key, value in query_values.items() if value is not None}, **payload}
        resolved_route_id = payload.get("route_id")
        if resolved_route_id and not active_route(ctx.store, resolved_route_id):
            return notify_error(f"未找到或未激活的通道: {resolved_route_id}")
        try:
            return enqueue(ctx.store, NotifyRequest.model_validate(payload))
        except ValidationError:
            return notify_error("请求体不是合法的JSON格式")

    @router.get("/notify")
    def notify_query(route_id: str, title: str, content: str, push_img_url: str | None = None, push_link_url: str | None = None):
        return enqueue(ctx.store, NotifyRequest(route_id=route_id, title=title, content=content, push_img_url=push_img_url, push_link_url=push_link_url))

    @router.api_route("/notify/{route_id}/{title}/{content}", methods=["GET", "POST"])
    async def bark_compatible(route_id: str, title: str, content: str, request: Request):
        body = {}
        if request.method == "POST":
            try:
                body = await request.json()
            except Exception:
                body = {}
        return enqueue(
            ctx.store,
            NotifyRequest(
                route_id=route_id,
                title=title,
                content=content,
                push_img_url=body.get("push_img_url"),
                push_link_url=body.get("push_link_url"),
            ),
        )

    @router.api_route("/emby/notify/{route_id}", methods=["GET", "POST"])
    async def emby_compatible(route_id: str, request: Request):
        if request.method == "GET":
            return None
        if not active_route(ctx.store, route_id):
            return notify_error(f"未找到或未激活的通道: {route_id}")
        try:
            payload = await request.json()
            payload_data = payload if isinstance(payload, dict) else {}
            emby_url = str(request.query_params.get("emby_url") or payload_data.get("emby_url") or "").rstrip("/")
            event, template_type, context = parse_emby(payload, emby_url=emby_url)
        except (ValueError, TypeError) as exc:
            return notify_error(str(exc))
        item = payload.get("Item") or {}
        image_id = item.get("SeriesId") if item.get("Type") in {"Episode", "Season"} else item.get("Id")
        image_id = image_id or item.get("Id")
        emby_url = str(request.query_params.get("emby_url") or "").rstrip("/")
        push_img_url = payload.get("push_img_url")
        if not push_img_url and image_id and emby_url.startswith(("http://", "https://")):
            push_img_url = f"{emby_url}/emby/Items/{quote(str(image_id), safe='')}/Images/Primary"
        push_link_url = payload.get("push_link_url") or context.get("item_url") or context.get("server_url")
        return enqueue_event(
            ctx.store,
            route_id,
            event,
            template_type,
            context,
            "Emby事件通知已进入发送队列",
            push_img_url,
            push_link_url,
            f"{LEGACY_COVER_URL}/EmbyNotify.png",
        )

    @router.api_route("/watchtower/notify/{route_id}", methods=["GET", "POST"])
    async def watchtower_compatible(route_id: str, request: Request):
        if request.method == "GET":
            return None
        if not active_route(ctx.store, route_id):
            return notify_error(f"未找到或未激活的通道: {route_id}")
        try:
            payload = await request.json()
            event, template_type, context = parse_watchtower(payload)
        except (ValueError, TypeError) as exc:
            return notify_error(str(exc))
        result = enqueue_event(
            ctx.store,
            route_id,
            event,
            template_type,
            context,
            "Watchtower事件通知已进入发送队列",
            payload.get("push_img_url"),
            payload.get("push_link_url"),
            f"{LEGACY_COVER_URL}/Watchtower.png",
        )
        entity = "watchtower:" + hashlib.sha256(route_id.encode()).hexdigest()[:12]
        server_name = str(context.get("server_name") or "默认实例")
        ctx.store.update_monitor("watchtower", entity, f"Watchtower · {server_name}", "container", "healthy", "Watchtower 已上报容器镜像检查结果")
        return result

    @router.api_route("/pve/notify/{route_id}", methods=["GET"])
    @router.api_route("/pve/notify/{route_id}/message", methods=["GET", "POST"])
    async def pve_compatible(route_id: str, request: Request):
        if request.method == "GET":
            return None
        if not active_route(ctx.store, route_id):
            return notify_error(f"未找到或未激活的通道: {route_id}")
        payload = {}
        try:
            payload = await request.json()
            event, template_type, context = parse_pve(payload)
        except (ValueError, TypeError) as exc:
            if isinstance(payload, dict) and (payload.get("title") or payload.get("message")):
                return enqueue(
                    ctx.store,
                    NotifyRequest(
                        route_id=route_id,
                        title=str(payload.get("title") or "PVE"),
                        content=str(payload.get("message") or payload.get("title") or ""),
                    ),
                )
            return notify_error(str(exc))
        result = enqueue_event(
            ctx.store,
            route_id,
            event,
            template_type,
            context,
            "PVE事件通知已进入发送队列",
            fallback_img_url=f"{LEGACY_COVER_URL}/PVEBackup.png",
        )
        task_status = str(context.get("task_status") or "").strip()
        status = classify_pve_status(task_status)
        entity = "pve-backup:" + hashlib.sha256(route_id.encode()).hexdigest()[:12]
        ctx.store.update_monitor("pve", entity, str(context.get("machine_name") or "PVE 任务"), "backup", status, f"最近任务状态：{task_status or 'unknown'}")
        return result

    return router
