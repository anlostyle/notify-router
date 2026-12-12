import importlib
from importlib.resources import files

from fastapi.testclient import TestClient

from notifyhub.store import Store, redact_secret_text


def _read_static_js() -> str:
    static_dir = files("notifyhub").joinpath("static")
    parts = [static_dir.joinpath("app.js").read_text(encoding="utf-8")]
    js_files: list[str] = []

    def _walk(node, prefix: str = "") -> None:
        for child in sorted(node.iterdir(), key=lambda item: item.name):
            rel = f"{prefix}/{child.name}" if prefix else child.name
            if child.is_dir():
                _walk(child, rel)
            elif child.name.endswith(".js"):
                js_files.append(rel)

    js_dir = static_dir.joinpath("js")
    if js_dir.is_dir():
        _walk(js_dir)
    for rel in js_files:
        parts.append(js_dir.joinpath(rel).read_text(encoding="utf-8"))
    return "\n".join(parts)


def test_login_page_does_not_prefill_admin_username():
    html = files("notifyhub").joinpath("static/index.html").read_text(encoding="utf-8")
    script = _read_static_js()
    styles = files("notifyhub").joinpath("static/app.css").read_text(encoding="utf-8")

    assert '<input name="username" autocomplete="username" autocapitalize="none" spellcheck="false" required>' in html
    assert "body.auth-pending #login-view,body.auth-pending #app{visibility:hidden}" in html
    assert "form.elements.username.value" not in script
    assert "page-skeleton" in script
    assert "notify-sidebar" in html
    assert 'id="i-sidebar-collapse"' in html
    assert 'id="i-sidebar-expand"' in html
    assert "--page-dim" in styles
    assert "--glass-dim" in styles
    assert "function toggleNavigation()" in script
    assert "function stopPluginLogRefresh()" in script
    assert "revision !== state.modalRevision" in script
    assert "appearance_background_url" in script
    assert "save-random-background" in script
    assert "plugin-action-group" in script
    assert "const DELIVERY_BATCH_SIZE = 30" in script
    assert "deliveries.slice(0, state.deliveryVisible)" in script
    assert "state.deliveryVisible += DELIVERY_BATCH_SIZE" in script
    assert 'data-action="load-more-deliveries"' in script
    assert 'data-action="collapse-deliveries"' in script
    assert ".brand-mark, #user-avatar" in script
    assert script.index("<h2>界面质感</h2>") < script.index("<h2>运行信息</h2>")


def test_template_cards_and_editor_render_event_examples():
    script = _read_static_js()
    assert "renderTemplateExample(template.title, template.type)" in script
    assert "names.split(',')" in script
    assert "file_info: '文件：电影 | 2 GB | MKV'" in script
    assert "updatePreview()" in script


def test_admin_login_returns_plaintext_config_and_can_queue_channel_test(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKDIR", str(tmp_path))
    monkeypatch.setenv("NH_USER", "admin")
    monkeypatch.setenv("NH_PASSWORD", "test-password")
    main = importlib.import_module("notifyhub.main")
    test_store = Store(tmp_path)
    test_store.save_config(
        {
            "app": {},
            "channels": [{"name": "test", "type": "webhook", "config": {"webhook_url": "http://127.0.0.1:9"}}],
            "routes": [{"route_id": "r1", "route_name": "Route", "channel_name": ["test"], "active": True}],
        }
    )
    test_store.save_plugin_config("demo", "Demo", {"api_key": "plain-api-key", "app_secret": "plain-secret"})
    monkeypatch.setattr(main, "store", test_store)
    client = TestClient(main.app)
    try:
        assert client.get("/").status_code == 200
        assert client.get("/api/admin/config").status_code == 401
        response = client.post("/api/admin/login", json={"username": "admin", "password": "test-password"})
        assert response.status_code == 200
        assert "HttpOnly" in response.headers["set-cookie"]
        config = client.get("/api/admin/config").json()
        assert config["channels"][0]["config"]["webhook_url"] == "http://127.0.0.1:9"
        plugin_config = client.get("/api/admin/plugins/demo/config").json()
        assert plugin_config == {"api_key": "plain-api-key", "app_secret": "plain-secret"}
        response = client.post("/api/admin/channels/test/test", json={})
        assert response.status_code == 200
        assert test_store.delivery_status()[0]["status"] == "pending"
    finally:
        client.close()


def test_plugin_notification_test_queues_selected_route_and_plugin_logs_are_available(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKDIR", str(tmp_path))
    monkeypatch.setenv("NH_USER", "admin")
    monkeypatch.setenv("NH_PASSWORD", "test-password")
    main = importlib.import_module("notifyhub.main")
    test_store = Store(tmp_path)
    test_store.save_config({
        "app": {},
        "channels": [{"name": "test", "type": "webhook", "config": {"url": "http://127.0.0.1:9"}}],
        "routes": [{"route_id": "r1", "route_name": "Route", "channel_name": ["test"], "active": True}],
    })
    monkeypatch.setattr(main, "store", test_store)
    monkeypatch.setattr(main, "builtin_plugin_manifests", [])
    monkeypatch.setattr(main.plugin_supervisor, "manifests", [{"id": "demo", "name": "Demo", "capabilities": ["notify.action", "notify.test"]}])
    main.plugin_supervisor.plugin_logs["demo"] = [{"time": "now", "level": "INFO", "logger": "plugin.demo", "message": "ready"}]
    client = TestClient(main.app)
    try:
        assert client.post("/api/admin/login", json={"username": "admin", "password": "test-password"}).status_code == 200
        response = client.post("/api/admin/plugins/demo/test", json={"route_id": "r1", "title": "T", "content": "C"})
        assert response.status_code == 200
        assert response.json()["route_id"] == "r1"
        assert test_store.delivery_status()[0]["status"] == "pending"
        assert client.get("/api/admin/plugins/demo/logs").json()[0]["message"] == "ready"
    finally:
        client.close()


def test_config_import_validates_before_mutating_and_exports_plugin_configs(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKDIR", str(tmp_path))
    monkeypatch.setenv("NH_USER", "admin")
    monkeypatch.setenv("NH_PASSWORD", "test-password")
    main = importlib.import_module("notifyhub.main")
    test_store = Store(tmp_path)
    test_store.save_plugin_config("demo", "Demo", {"token": "value"})
    original_config = test_store.config
    monkeypatch.setattr(main, "store", test_store)
    client = TestClient(main.app)
    try:
        assert client.post("/api/admin/login", json={"username": "admin", "password": "test-password"}).status_code == 200
        exported = client.get("/api/admin/export")
        assert exported.status_code == 200
        assert exported.json()["plugins"] == [{"plugin_id": "demo", "plugin_name": "Demo", "config": {"token": "value"}, "status": 1}]

        response = client.put(
            "/api/admin/import",
            json={
                "config": {"app": {"app_name": "should-not-apply"}, "channels": [], "routes": []},
                "templates": {"template": [{"name": "broken", "type": "Custom.Alert", "title": "{% invalid", "content": ""}]},
            },
        )
        assert response.status_code == 400
        assert test_store.config == original_config
    finally:
        client.close()


def test_dashboard_stats_and_delivery_filter(tmp_path):
    store = Store(tmp_path)
    store.save_config(
        {
            "app": {},
            "channels": [{"name": "test", "type": "webhook", "config": {"url": "http://127.0.0.1:9"}}],
            "routes": [{"route_id": "r1", "route_name": "Route", "channel_name": ["test"], "active": True}],
        }
    )
    store.enqueue_router("r1", "title", "content")
    stats = store.dashboard_stats()
    assert stats["queue"] == {"pending": 1}
    assert store.delivery_status(status="pending")[0]["content"] == "content"
    assert store.delivery_status(status="failed") == []


def test_admin_event_types_lists_registered_types(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKDIR", str(tmp_path))
    monkeypatch.setenv("NH_USER", "admin")
    monkeypatch.setenv("NH_PASSWORD", "test-password")
    main = importlib.import_module("notifyhub.main")
    monkeypatch.setattr(main, "store", Store(tmp_path))
    client = TestClient(main.app)
    try:
        assert client.post("/api/admin/login", json={"username": "admin", "password": "test-password"}).status_code == 200
        response = client.get("/api/admin/event-types")
        assert response.status_code == 200
        values = response.json()["event_types"]
        assert any(item == {"value": "Emby.PlaybackPause", "label": "Emby · 暂停播放"} for item in values)
        assert any(item == {"value": "PVE.Backup", "label": "PVE · 备份"} for item in values)
    finally:
        client.close()


def test_appearance_settings_and_background_gallery_are_instance_scoped(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKDIR", str(tmp_path))
    monkeypatch.setenv("NH_USER", "admin")
    monkeypatch.setenv("NH_PASSWORD", "test-password")
    main = importlib.import_module("notifyhub.main")
    test_store = Store(tmp_path)
    monkeypatch.setattr(main, "store", test_store)
    client = TestClient(main.app)
    try:
        public = client.get("/api/appearance")
        assert public.status_code == 200
        assert public.json()["appearance_glass_opacity"] == 50
        assert public.json()["appearance_background_url"] == ""
        assert client.get("/api/admin/appearance").status_code == 401
        assert client.post("/api/admin/appearance/backgrounds", files={"background": ("bad.txt", b"text", "text/plain")}).status_code == 401

        assert client.post("/api/admin/login", json={"username": "admin", "password": "test-password"}).status_code == 200
        invalid = client.post("/api/admin/appearance/backgrounds", files={"background": ("bad.txt", b"text", "text/plain")})
        assert invalid.status_code == 400
        assert client.post("/api/admin/appearance/backgrounds", files={"background": ("fake.png", b"\x89PNG\r\n\x1a\n", "image/png")}).status_code == 400
        image = bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4890000000d4944415408d763f8cfc0f01f00050001ff89993d1d0000000049454e44ae426082")
        uploaded = client.post("/api/admin/appearance/backgrounds", files={"background": ("background.png", image, "image/png")})
        assert uploaded.status_code == 200
        background = uploaded.json()["appearance_background"]
        assert background in uploaded.json()["appearance_backgrounds"]
        assert client.get(background).content == image

        saved = client.put(
            "/api/admin/appearance",
            json={
                "appearance_glass_opacity": 70,
                "appearance_glass_brightness": 60,
                "appearance_glass_blur": 18,
                "appearance_mask_opacity": 40,
            },
        )
        assert saved.status_code == 200
        assert saved.json()["appearance_glass_blur"] == 18
        assert Store(tmp_path).appearance["appearance_background"] == background

        invalid_url = client.put("/api/admin/appearance", json={"appearance_background_url": "javascript:alert(1)"})
        assert invalid_url.status_code == 400
        credential_url = client.put("/api/admin/appearance", json={"appearance_background_url": "https://user:pass@example.com/image"})
        assert credential_url.status_code == 400
        remote = client.put("/api/admin/appearance", json={"appearance_background_url": "https://t.alcy.cc/pc"})
        assert remote.status_code == 200
        assert remote.json()["appearance_background_url"] == "https://t.alcy.cc/pc"
        assert Store(tmp_path).appearance["appearance_background_url"] == "https://t.alcy.cc/pc"

        uploaded_again = client.post("/api/admin/appearance/backgrounds", files={"background": ("background.png", image, "image/png")})
        assert uploaded_again.status_code == 200
        assert uploaded_again.json()["appearance_background_url"] == ""

        filename = background.rsplit("/", 1)[-1]
        deleted = client.delete(f"/api/admin/appearance/backgrounds/{filename}")
        assert deleted.status_code == 200
        assert deleted.json()["appearance_background"] == ""
        assert client.get(background).status_code == 404
    finally:
        client.close()


def test_log_and_delivery_errors_hide_embedded_tokens():
    value = "POST https://api.telegram.org/bot123456:ABC/sendMessage?access_token=secret Authorization: Bearer private"
    safe = redact_secret_text(value)
    assert "123456:ABC" not in safe
    assert "access_token=secret" not in safe
    assert "Bearer private" not in safe


def test_admin_login_is_rate_limited(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKDIR", str(tmp_path))
    monkeypatch.setenv("NH_USER", "admin")
    monkeypatch.setenv("NH_PASSWORD", "test-password")
    main = importlib.import_module("notifyhub.main")
    main.LOGIN_FAILURES.clear()
    client = TestClient(main.app)
    for _ in range(10):
        assert client.post("/api/admin/login", json={"username": "admin", "password": "wrong"}).status_code == 401
    response = client.post("/api/admin/login", json={"username": "admin", "password": "test-password"})
    assert response.status_code == 429
    assert response.headers["retry-after"] == "300"
    main.LOGIN_FAILURES.clear()


def test_default_password_can_be_changed_without_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKDIR", str(tmp_path))
    monkeypatch.delenv("NH_PASSWORD", raising=False)
    monkeypatch.delenv("SESSION_SECRET", raising=False)
    main = importlib.import_module("notifyhub.main")
    monkeypatch.setattr(main, "store", Store(tmp_path))
    client = TestClient(main.app)
    try:
        response = client.post("/api/admin/login", json={"username": "admin", "password": "password"})
        assert response.status_code == 200
        assert response.json()["password_change_required"] is True
        response = client.post(
            "/api/admin/password",
            json={
                "current_password": "password",
                "new_password": "correct horse battery",
                "confirm_password": "correct horse battery",
            },
        )
        assert response.status_code == 200
        assert client.get("/api/admin/config").status_code == 401
        assert client.post("/api/admin/login", json={"username": "admin", "password": "password"}).status_code == 401
        response = client.post("/api/admin/login", json={"username": "admin", "password": "correct horse battery"})
        assert response.status_code == 200
        assert response.json()["password_change_required"] is False
        assert (tmp_path / "conf" / "security.json").stat().st_mode & 0o777 == 0o600
    finally:
        client.close()
