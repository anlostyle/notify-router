import inspect
import json
import stat
import tarfile
from datetime import date, timedelta

import pytest

import notifyhub.store as store_pkg
from notifyhub.store import Store, default_templates, enabled, localnow, redact_secret_text
from notifyhub.store.appearance_repo import AppearanceRepo
from notifyhub.store.config_repo import ConfigRepo
from notifyhub.store.db import connect, prepare_db
from notifyhub.store.delivery_repo import DeliveryRepo
from notifyhub.store.maintenance import MaintenanceService
from notifyhub.store.platform_repo import PlatformRepo
from notifyhub.store.plugin_repo import PluginRepo
from notifyhub.store.template_repo import TemplateRepo


def _sample_config():
    return {
        "app": {"app_name": "Notify Router", "site_url": "https://notify.example.com", "record_retention_days": 30},
        "channels": [
            {
                "name": "bark-main",
                "type": "gotify",
                "config": {"url": "https://gotify.example.com", "token": "secret"},
                "enabled": True,
            }
        ],
        "routes": [
            {
                "route_id": "r1",
                "route_name": "默认路由",
                "channel_name": ["bark-main"],
                "bind_template": ["tpl_custom"],
                "active": True,
            }
        ],
    }


def _tiny_png(marker: int = 1):
    # 构造满足 PNG 文件头与 IHDR 宽高非零校验的最小字节序列（含可变 marker 以区分哈希）
    return (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR"
        b"\x00\x00\x00\x01\x00\x00\x00\x01"
        + bytes([8, 2, 0, 0, marker % 256])
        + b"IEND"
    )


def test_package_exports_and_facade_surface(tmp_path):
    assert set(store_pkg.__all__) == {
        "Store",
        "default_templates",
        "enabled",
        "localnow",
        "redact_secret_text",
    }
    assert enabled("yes") is True
    assert "••••••" in redact_secret_text("https://api.telegram.org/bot123456:ABC/sendMessage")
    assert " " in localnow()
    assert isinstance(default_templates(), list)

    store = Store(tmp_path)
    expected_attrs = [
        "data_dir",
        "conf_dir",
        "db_dir",
        "plugins_dir",
        "backgrounds_dir",
        "config_path",
        "templates_path",
        "appearance_path",
        "db_path",
        "_config_lock",
        "_appearance_lock",
        "on_enqueue",
    ]
    for attr in expected_attrs:
        assert hasattr(store, attr)

    assert (stat.S_IMODE(store.db_path.stat().st_mode)) == 0o600
    assert (stat.S_IMODE(store.config_path.stat().st_mode)) == 0o600
    assert (stat.S_IMODE(store.templates_path.stat().st_mode)) == 0o600


def test_shared_locks_and_permissions_preserved_on_save(tmp_path):
    store = Store(tmp_path)
    assert store._config_repo._lock is store._config_lock
    assert store._template_repo._lock is store._config_lock
    assert store._appearance_repo._lock is store._appearance_lock
    assert isinstance(store._appearance_lock, type(store._appearance_repo._lock))
    # RLock 允许同一线程可重入获取（save_appearance 内部会再次读取 self.appearance）
    with store._appearance_lock:
        saved = store.save_appearance({"appearance_glass_opacity": 75})
    assert saved["appearance_glass_opacity"] == 75
    assert stat.S_IMODE(store.appearance_path.stat().st_mode) == 0o600

    store.save_config(_sample_config())
    store.save_templates(
        {
            "template": [
                {
                    "name": "tpl_custom",
                    "type": "Custom.Event",
                    "title": "标题 {{ name }}",
                    "content": "正文 {{ detail }}",
                }
            ]
        }
    )
    assert stat.S_IMODE(store.config_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.templates_path.stat().st_mode) == 0o600
    assert store.config_path.with_suffix(".json.bak").exists()
    assert store.templates_path.with_suffix(".json.bak").exists()

    title, content = store.render_event(store.route("r1"), "Custom.Event", {"name": "A", "detail": "B"})
    assert (title, content) == ("标题 A", "正文 B")


def test_on_enqueue_dynamic_callback_across_enqueue_and_retry(tmp_path):
    store = Store(tmp_path)
    store.save_config(_sample_config())

    events = []
    # 实例化后再动态赋值，模拟 main.py 中 `store.on_enqueue = worker.wake`
    store.on_enqueue = lambda: events.append("woken")

    store.enqueue_router("r1", "t1", "c1")
    store.enqueue_channel("bark-main", "t2", "c2")
    assert events == ["woken", "woken"]

    # 连续失败 5 次进入 failed，再通过 retry_failed 手动重推应再次触发最新回调
    item = store.claim_delivery()
    assert item is not None
    # 一次 claim 只会抢占一条，再次 claim 应拿到第二条，第三次应为空
    second = store.claim_delivery()
    assert second is not None and second["delivery_id"] != item["delivery_id"]
    assert store.claim_delivery() is None

    for attempt in range(5):
        item["attempts"] = attempt
        store.fail_delivery(item, f"http://x?token=secret_{attempt}")

    failed_rows = store.delivery_status(status="failed")
    assert len(failed_rows) == 1
    assert "••••••" in failed_rows[0]["last_error"]
    assert store.recent_records(limit=5)[0]["status"] == 0

    new_events = []
    store.on_enqueue = lambda: new_events.append("requeued")
    assert store.retry_failed(item["delivery_id"]) is True
    assert new_events == ["requeued"]

    store.on_enqueue = None
    store.enqueue_channel("bark-main", "t3", "c3")
    assert new_events == ["requeued"]


def test_appearance_gallery_eviction_and_backup_pruning(tmp_path):
    store = Store(tmp_path)
    with pytest.raises(ValueError, match="PNG, JPEG, WebP, GIF or AVIF"):
        store.save_appearance_background(b"not-an-image")

    urls = []
    for idx in range(22):
        state = store.save_appearance_background(_tiny_png(idx))
        urls.append(state["appearance_background"])

    assert len(state["appearance_backgrounds"]) == 20
    assert urls[0] not in state["appearance_backgrounds"]
    assert urls[1] not in state["appearance_backgrounds"]
    assert len(list(store.backgrounds_dir.glob("*.png"))) == 20

    # 测试备份包含外观设置与背景图，以及 7 日 + 4 周轮转保留规则
    result = store.maintain()
    with tarfile.open(result["backup"]) as archive:
        names = set(archive.getnames())
    assert "conf/appearance.json" in names
    assert any(name.startswith("backgrounds/") for name in names)

    backup_dir = tmp_path / "rotate"
    backup_dir.mkdir()
    start = date(2026, 6, 1)
    for offset in range(60):
        day = start - timedelta(days=offset)
        (backup_dir / f"notify-router-{day.isoformat()}.tar.gz").write_bytes(b"ok")
    Store._prune_backups(backup_dir)
    remaining = list(backup_dir.glob("notify-router-*.tar.gz"))
    assert len(remaining) == 11  # 最近 7 天 + 4 个不同 ISO 周


def test_individual_repositories_work_standalone(tmp_path):
    db_path = tmp_path / "standalone.db"
    prepare_db(db_path)
    conn_factory = lambda: connect(db_path)

    cfg_repo = ConfigRepo(tmp_path / "config.json")
    cfg_repo.prepare()
    cfg_repo.save(_sample_config())
    assert cfg_repo.site_url == "https://notify.example.com"

    tpl_repo = TemplateRepo(tmp_path / "notify_template.json")
    tpl_repo.prepare()
    assert isinstance(tpl_repo.templates, list)

    app_repo = AppearanceRepo(tmp_path / "appearance.json", tmp_path / "bg")
    assert app_repo.appearance["appearance_glass_blur"] == 10

    woken = []
    deliv_repo = DeliveryRepo(
        connect=conn_factory,
        get_route=cfg_repo.route,
        get_channel=cfg_repo.channel,
        get_on_enqueue=lambda: (lambda: woken.append(True)),
    )
    outbox_id = deliv_repo.enqueue_router("r1", "hi", "body")
    assert woken == [True]
    claimed = deliv_repo.claim_delivery()
    assert claimed["outbox_id"] == outbox_id
    deliv_repo.complete_delivery(claimed)
    assert deliv_repo.dashboard_stats()["success"] == 1

    plat_repo = PlatformRepo(conn_factory)
    plat_repo.update_monitor("pve", "node-1", "PVE1", "node", "error", "token=abc failed")
    assert "••••••" in plat_repo.list_monitors()[0]["summary"]
    assert len(plat_repo.list_events(domain="monitor")) == 1

    plug_repo = PluginRepo(conn_factory)
    plug_repo.save_plugin_config("p1", "Plugin1", {"k": "v"})
    assert plug_repo.get_plugin_config("p1") == {"k": "v"}

    maint = MaintenanceService(
        data_dir=tmp_path,
        backgrounds_dir=tmp_path / "bg",
        config_path=cfg_repo.config_path,
        templates_path=tpl_repo.templates_path,
        appearance_path=app_repo.appearance_path,
        connect=conn_factory,
        get_config=lambda: cfg_repo.config,
        get_appearance=lambda: app_repo.appearance,
    )
    maint_res = maint.maintain()
    assert maint_res["backup"].endswith(".tar.gz")
    assert inspect.isclass(Store)
