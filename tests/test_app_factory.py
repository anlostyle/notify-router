import importlib
import logging
import xml.etree.ElementTree as ET

from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from notifyhub.app_factory import MemoryLogHandler, create_app
from notifyhub.plugins.components.qywx_Crypt.WXBizMsgCrypt import WXBizMsgCrypt
from notifyhub.store import Store


def _seed_route(store: Store, route_id: str, route_name: str = "Route"):
    store.save_config(
        {
            "app": {},
            "channels": [{"name": "hook", "type": "webhook", "config": {"webhook_url": "http://127.0.0.1:9"}}],
            "routes": [{"route_id": route_id, "route_name": route_name, "channel_name": ["hook"], "active": True}],
        }
    )


def test_create_app_instances_are_completely_isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("NH_USER", "admin")
    monkeypatch.delenv("NH_PASSWORD", raising=False)
    monkeypatch.delenv("SESSION_SECRET", raising=False)

    dir_a = tmp_path / "instance_a"
    dir_b = tmp_path / "instance_b"
    app_a = create_app(dir_a)
    app_b = create_app(dir_b)

    _seed_route(app_a.state.ctx.store, "route_a", "Route A")
    _seed_route(app_b.state.ctx.store, "route_b", "Route B")

    client_a = TestClient(app_a)
    client_b = TestClient(app_b)
    try:
        # 1. 登录限流隔离：实例 A 触发 429，不影响实例 B 正常登录
        for _ in range(10):
            assert client_a.post("/api/admin/login", json={"username": "admin", "password": "wrong"}).status_code == 401
        assert client_a.post("/api/admin/login", json={"username": "admin", "password": "password"}).status_code == 429

        login_b = client_b.post("/api/admin/login", json={"username": "admin", "password": "password"})
        assert login_b.status_code == 200
        assert login_b.json()["password_change_required"] is True

        # 2. 解锁实例 A 并修改实例 A 密码，验证 security.json 与会话隔离
        app_a.state.ctx.auth.login_failures.clear()
        login_a = client_a.post("/api/admin/login", json={"username": "admin", "password": "password"})
        assert login_a.status_code == 200

        pw_change = client_a.post(
            "/api/admin/password",
            json={
                "current_password": "password",
                "new_password": "new-strong-password-a",
                "confirm_password": "new-strong-password-a",
            },
        )
        assert pw_change.status_code == 200
        assert (dir_a / "conf" / "security.json").is_file()
        assert not (dir_b / "conf" / "security.json").exists()

        # 实例 A 旧密码失效，实例 B 仍使用默认密码且会话保持有效
        assert client_a.post("/api/admin/login", json={"username": "admin", "password": "password"}).status_code == 401
        assert client_a.post("/api/admin/login", json={"username": "admin", "password": "new-strong-password-a"}).status_code == 200
        assert client_b.get("/api/admin/session").json()["authenticated"] is True
        assert client_b.get("/api/admin/session").json()["password_change_required"] is True

        # 3. 配置与外观隔离
        assert client_a.put("/api/admin/appearance", json={"appearance_glass_blur": 22}).status_code == 200
        assert client_a.get("/api/appearance").json()["appearance_glass_blur"] == 22
        assert client_b.get("/api/appearance").json()["appearance_glass_blur"] != 22

        assert client_a.get("/api/admin/config").json()["routes"][0]["route_id"] == "route_a"
        assert client_b.get("/api/admin/config").json()["routes"][0]["route_id"] == "route_b"

        # 4. 通知入站队列隔离
        assert client_a.post("/api/service/notify", json={"route_id": "route_a", "title": "A", "content": "msg"}).status_code == 200
        assert client_a.post("/api/service/notify", json={"route_id": "route_b", "title": "B", "content": "msg"}).status_code == 400
        assert len(app_a.state.ctx.store.delivery_status()) == 1
        assert len(app_b.state.ctx.store.delivery_status()) == 0
    finally:
        client_a.close()
        client_b.close()


def test_create_app_lifespan_starts_and_stops_worker(tmp_path, monkeypatch):
    monkeypatch.setenv("PLUGIN_TASKS_ENABLED", "0")
    app = create_app(tmp_path)
    with TestClient(app) as client:
        resp = client.get("/healthz")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"
        assert resp.json()["worker"]["healthy"] is True


def test_create_app_plugin_route_priority_and_proxy_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("NH_USER", "admin")
    monkeypatch.setenv("NH_PASSWORD", "test-password")

    app = create_app(tmp_path)
    key = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"
    app.state.ctx.store.save_plugin_config(
        "qywx_receive",
        "企业微信回调工具",
        {"corpid": "corp", "token": "token", "encodingAesKey": key},
    )

    # 即使通配插件代理存在，内置插件路径也必须优先命中内置路由
    called = []

    async def proxy(plugin_id, path, request):
        called.append((plugin_id, path))
        return PlainTextResponse(f"{plugin_id}:{path}")

    monkeypatch.setattr(app.state.ctx.plugin_supervisor, "manifest_for", lambda pid: {"id": pid, "public_paths": ["chat", "hook/*"]})
    monkeypatch.setattr(app.state.ctx.plugin_supervisor, "proxy", proxy)

    crypt = WXBizMsgCrypt("token", key, "corp")
    code, envelope = crypt.EncryptMsg("ok-echo", "nonce", "1700000000")
    assert code == 0
    root = ET.fromstring(envelope)

    client = TestClient(app)
    try:
        verify_resp = client.get(
            "/api/plugins/qywx_receive/verify",
            params={
                "msg_signature": root.findtext("MsgSignature"),
                "timestamp": root.findtext("TimeStamp"),
                "nonce": root.findtext("Nonce"),
                "echostr": root.findtext("Encrypt"),
            },
        )
        assert verify_resp.status_code == 200
        assert verify_resp.text == "ok-echo"
        assert called == []

        # 未登录访问受保护插件路径 -> 401；HTML 导航 -> 303 重定向
        assert client.get("/api/plugins/demo/private").status_code == 401
        html_resp = client.get("/api/plugins/demo/frontend/index.html", headers={"Accept": "text/html"}, follow_redirects=False)
        assert html_resp.status_code == 303
        assert html_resp.headers["location"] == "/#plugins"

        # public_paths 显式放行免登
        assert client.post("/api/plugins/demo/hook/event").text == "demo:hook/event"

        # 登录后可访问受保护路径
        assert client.post("/api/admin/login", json={"username": "admin", "password": "test-password"}).status_code == 200
        assert client.get("/api/plugins/demo/private").text == "demo:private"
    finally:
        client.close()


def test_main_facade_exports_and_dynamic_monkeypatch_compatibility(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKDIR", str(tmp_path / "default"))
    monkeypatch.setenv("NH_USER", "admin")
    monkeypatch.setenv("NH_PASSWORD", "test-password")

    main = importlib.import_module("notifyhub.main")

    expected_symbols = (
        "app",
        "create_app",
        "store",
        "worker",
        "plugin_store",
        "plugin_supervisor",
        "builtin_plugin_manifests",
        "classify_pve_status",
        "enqueue",
        "enqueue_event",
        "notify_error",
        "active_route",
        "LOGIN_FAILURES",
        "LOGIN_LOCK",
        "SECURITY_LOCK",
        "LOG_BUFFER",
        "MemoryLogHandler",
        "api_auth",
        "admin_auth",
        "LEGACY_COVER_URL",
        "NotifyRequest",
        "LoginRequest",
        "PasswordChangeRequest",
        "TestNotification",
        "PluginSourcesRequest",
        "PluginInstallRequest",
        "PluginTestRequest",
        "SESSION_COOKIE",
        "DEFAULT_ADMIN_USER",
        "DEFAULT_ADMIN_PASSWORD",
        "main",
    )
    for symbol in expected_symbols:
        assert hasattr(main, symbol), f"notifyhub.main 缺少导出符号: {symbol}"

    # 默认上下文共享同一底层限流队列、锁与日志缓冲区引用
    assert main.LOGIN_FAILURES is main._ctx.auth.login_failures
    assert main.LOGIN_LOCK is main._ctx.auth.login_lock
    assert main.SECURITY_LOCK is main._ctx.auth.security_lock
    assert main.LOG_BUFFER is main._ctx.log_buffer

    # 根 logger 中只注册一次 MemoryLogHandler
    memory_handlers = [h for h in logging.getLogger().handlers if isinstance(h, MemoryLogHandler)]
    assert len(memory_handlers) == 1

    # 动态 monkeypatch main.store 与 main.builtin_plugin_manifests 对所有路由（含 monitor/tasks/plugins）实时生效
    patched_store = Store(tmp_path / "patched")
    _seed_route(patched_store, "r_patched")
    patched_store.update_monitor("demo", "demo:svc", "PatchedSvc", "service", "healthy", "ok")
    patched_store.register_task("demo:sync", "demo", "PatchedTask", "scheduled", "*/5 * * * *")

    monkeypatch.setattr(main, "store", patched_store)
    monkeypatch.setattr(main, "builtin_plugin_manifests", [])
    monkeypatch.setattr(main.plugin_supervisor, "manifests", [{"id": "ext", "name": "Ext"}])

    main.LOGIN_FAILURES.clear()
    client = TestClient(main.app)
    try:
        assert client.post("/api/admin/login", json={"username": "admin", "password": "test-password"}).status_code == 200
        status = client.get("/api/admin/status").json()
        assert status["plugins"] == 1
        assert client.get("/api/admin/plugins").json()[0]["id"] == "ext"
        assert client.get("/api/admin/monitors").json()["items"][0]["name"] == "PatchedSvc"
        assert client.get("/api/admin/tasks").json()["items"][0]["name"] == "PatchedTask"
        assert client.post("/api/service/notify", json={"route_id": "r_patched", "title": "t", "content": "c"}).status_code == 200
        assert len(patched_store.delivery_status()) == 1
    finally:
        client.close()


def _collect_route_paths(routes) -> list[str]:
    paths: list[str] = []
    for route in routes:
        if hasattr(route, "original_router"):
            paths.extend(_collect_route_paths(route.original_router.routes))
        elif getattr(route, "path", None) is not None:
            paths.append(route.path)
    return paths


def test_create_app_registers_all_expected_routes(tmp_path):
    app = create_app(tmp_path)
    route_paths = _collect_route_paths(app.routes)
    paths = set(route_paths)
    expected_paths = {
        "/healthz",
        "/",
        "/static",
        "/api/appearance",
        "/api/appearance/background/{filename}",
        "/api/admin/appearance",
        "/api/admin/appearance/backgrounds",
        "/api/admin/appearance/backgrounds/{filename}",
        "/api/admin/login",
        "/api/admin/logout",
        "/api/admin/session",
        "/api/admin/password",
        "/api/admin/status",
        "/api/admin/config",
        "/api/admin/templates",
        "/api/admin/event-types",
        "/api/admin/records",
        "/api/admin/deliveries",
        "/api/admin/deliveries/{delivery_id}/retry",
        "/api/admin/channels/{channel_name}/test",
        "/api/admin/export",
        "/api/admin/import",
        "/api/admin/logs",
        "/api/admin/restart",
        "/api/admin/monitors",
        "/api/admin/tasks",
        "/api/admin/events",
        "/api/admin/plugins",
        "/api/admin/plugins/{plugin_id}/logs",
        "/api/admin/plugins/{plugin_id}/config",
        "/api/admin/plugins/{plugin_id}/test",
        "/api/admin/plugin-store",
        "/api/admin/plugin-store/sources",
        "/api/admin/plugin-store/install",
        "/api/admin/plugin-store/plugins/{plugin_id}",
        "/api/service/notify",
        "/api/service/notify/{route_id}/{title}/{content}",
        "/api/service/emby/notify/{route_id}",
        "/api/service/watchtower/notify/{route_id}",
        "/api/service/pve/notify/{route_id}",
        "/api/service/pve/notify/{route_id}/message",
        "/api/plugins/qywx_receive/verify",
        "/api/plugins/chatbot/chat",
        "/api/plugins/{plugin_id}/{path:path}",
    }
    missing = expected_paths - paths
    assert not missing, f"缺少预期路由: {sorted(missing)}"

    # 验证内置插件路由在通配代理路由之前注册
    assert route_paths.index("/api/plugins/qywx_receive/verify") < route_paths.index("/api/plugins/{plugin_id}/{path:path}")
    assert route_paths.index("/api/plugins/chatbot/chat") < route_paths.index("/api/plugins/{plugin_id}/{path:path}")


def test_admin_plugins_exposes_health_status_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("NH_USER", "admin")
    monkeypatch.setenv("NH_PASSWORD", "test-password")

    app = create_app(tmp_path)
    ctx = app.state.ctx

    status_calls: list[str] = []
    status_by_id = {
        "ext_ok": {
            "running": True,
            "version": "1.0.0",
            "health_status": "healthy",
            "restart_count": 0,
            "last_error": None,
        },
        "ext_crashed": {
            "running": False,
            "version": "1.2.0",
            "health_status": "crashed",
            "restart_count": 3,
            "last_error": "worker exited with code 1",
        },
        "ext_minimal": {
            "running": False,
        },
    }

    def fake_status(plugin_id: str):
        status_calls.append(plugin_id)
        return status_by_id[plugin_id]

    monkeypatch.setattr(
        ctx.plugin_supervisor,
        "manifests",
        [
            {"id": "ext_ok", "name": "Ext OK"},
            {"id": "ext_crashed", "name": "Ext Crashed"},
            {"id": "ext_minimal", "name": "Ext Minimal"},
        ],
    )
    monkeypatch.setattr(ctx.plugin_supervisor, "status", fake_status)

    client = TestClient(app)
    try:
        assert client.post("/api/admin/login", json={"username": "admin", "password": "test-password"}).status_code == 200
        resp = client.get("/api/admin/plugins")
        assert resp.status_code == 200
        items = {item["id"]: item for item in resp.json()}

        # 内置插件默认健康且不查询 supervisor.status
        assert items["qywx_receive"]["runtime"] == "builtin"
        assert items["qywx_receive"]["running"] is True
        assert items["qywx_receive"]["health_status"] == "healthy"
        assert items["qywx_receive"]["restart_count"] == 0
        assert items["qywx_receive"]["last_error"] is None

        # 第三方 Worker 插件仅查询一次 supervisor.status 并透出运行与熔断状态
        assert status_calls == ["ext_ok", "ext_crashed", "ext_minimal"]

        assert items["ext_ok"]["runtime"] == "worker"
        assert items["ext_ok"]["running"] is True
        assert items["ext_ok"]["health_status"] == "healthy"
        assert items["ext_ok"]["restart_count"] == 0
        assert items["ext_ok"]["last_error"] is None

        assert items["ext_crashed"]["runtime"] == "worker"
        assert items["ext_crashed"]["running"] is False
        assert items["ext_crashed"]["health_status"] == "crashed"
        assert items["ext_crashed"]["restart_count"] == 3
        assert items["ext_crashed"]["last_error"] == "worker exited with code 1"

        assert items["ext_minimal"]["runtime"] == "worker"
        assert items["ext_minimal"]["running"] is False
        assert items["ext_minimal"]["health_status"] == "stopped"
        assert items["ext_minimal"]["restart_count"] == 0
        assert items["ext_minimal"]["last_error"] is None
    finally:
        client.close()
