"""UDS Host IPC 服务端、最小权限隔离与端到端 Worker 沙箱测试。"""

from __future__ import annotations

import hashlib
import json
import shutil
import stat
import sys
from pathlib import Path

import httpx
import pytest

from notifyhub.plugin_ipc import IPCStoreClient, PluginIPCHost
from notifyhub.plugin_supervisor import PluginSupervisor
from notifyhub.store import Store


def _short_socket_dir(tmp_path):
    digest = hashlib.sha256(str(tmp_path).encode()).hexdigest()[:10]
    return f"/tmp/nh-ipc-test-{digest}"


def _ipc_http_client(socket_path, token=None):
    headers = {"X-Plugin-Token": token} if token is not None else {}
    return httpx.Client(
        transport=httpx.HTTPTransport(uds=str(socket_path)),
        base_url="http://host-ipc",
        headers=headers,
        timeout=5.0,
    )


def test_ipc_host_socket_permissions_auth_and_revocation(tmp_path):
    store = Store(tmp_path)
    sock_dir = Path(_short_socket_dir(tmp_path))
    sock_path = sock_dir / "ipc.sock"
    host = PluginIPCHost(store, sock_path)
    host.ensure_started()
    try:
        assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600
        with _ipc_http_client(sock_path) as unauth:
            assert unauth.get("/ipc/v1/system/site-url").status_code == 401
        with _ipc_http_client(sock_path, "invalid-token") as bad:
            assert bad.get("/ipc/v1/system/site-url").status_code == 401

        token = host.issue_token("plugin_a")
        with _ipc_http_client(sock_path, token) as valid:
            assert valid.get("/ipc/v1/system/site-url").status_code == 200

        host.revoke_token(token)
        with _ipc_http_client(sock_path, token) as revoked:
            assert revoked.get("/ipc/v1/system/site-url").status_code == 401
    finally:
        host.stop()
        shutil.rmtree(sock_dir, ignore_errors=True)
    assert not sock_path.exists()


def test_ipc_isolation_across_plugins_and_secret_stripping(tmp_path):
    store = Store(tmp_path)
    store.save_config(
        {
            "app": {"app_name": "Notify", "site_url": "https://notify.example.invalid"},
            "channels": [
                {
                    "name": "qywx_main",
                    "type": "qywx",
                    "enabled": True,
                    "config": {"corpid": "corp-1", "corpsecret": "TOP_SECRET_QYWX"},
                },
                {
                    "name": "tg_main",
                    "type": "telegram",
                    "enabled": False,
                    "config": {"bot_token": "999999:TOP_SECRET_TG", "chat_id": "12345"},
                },
                {
                    "name": "hook_main",
                    "type": "webhook",
                    "enabled": True,
                    "config": {"webhook_url": "https://hooks.example.invalid/secret-path"},
                },
            ],
            "routes": [
                {
                    "route_id": "r_main",
                    "route_name": "主路由",
                    "channel_name": ["qywx_main", "hook_main"],
                    "bind_template": ["tpl1"],
                    "active": True,
                }
            ],
        }
    )
    store.save_plugin_config("plugin_a", "Plugin A", {"api_key": "key-a"})
    store.save_plugin_config("plugin_b", "Plugin B", {"api_key": "key-b"})
    store.save_plugin_config("wx-nextemby-card", "NextEmby", {"emby": "ok"})

    sock_dir = Path(_short_socket_dir(tmp_path))
    sock_path = sock_dir / "ipc.sock"
    host = PluginIPCHost(store, sock_path)
    host.ensure_started()
    try:
        token_a = host.issue_token("plugin_a")
        token_b = host.issue_token("plugin_b")
        token_emby = host.issue_token("wx_nextemby_card", manifest_id="wx-nextemby-card")

        # 1. 仅可读取自身配置，无法跨插件读取
        client_a = IPCStoreClient(sock_path, token_a, "plugin_a", tmp_path / "pd_a")
        client_b = IPCStoreClient(sock_path, token_b, "plugin_b", tmp_path / "pd_b")
        client_emby = IPCStoreClient(
            sock_path,
            token_emby,
            "wx_nextemby_card",
            tmp_path / "pd_e",
            manifest_id="wx-nextemby-card",
        )
        assert client_a.get_plugin_config("plugin_a") == {"api_key": "key-a"}
        with pytest.raises(PermissionError):
            client_a.get_plugin_config("plugin_b")
        # manifest id 与目录名不同时两者皆可正常读取自身配置
        assert client_emby.get_plugin_config("wx-nextemby-card") == {"emby": "ok"}
        assert client_emby.get_plugin_config("wx_nextemby_card") == {"emby": "ok"}

        with _ipc_http_client(sock_path, token_a) as raw_a:
            assert raw_a.get("/ipc/v1/plugin/self", params={"plugin_id": "plugin_b"}).status_code == 403
            self_payload = raw_a.get("/ipc/v1/plugin/self").json()
            assert self_payload["data"]["config"] == {"api_key": "key-a"}

            # 2. routes 与 channels 严格脱敏
            channels_resp = raw_a.get("/ipc/v1/channels").json()
            routes_resp = raw_a.get("/ipc/v1/routes").json()
            serialized = json.dumps({"channels": channels_resp, "routes": routes_resp}, ensure_ascii=False)
            for leaked in ("TOP_SECRET_QYWX", "TOP_SECRET_TG", "secret-path", "corpsecret", "bot_token", "webhook_url"):
                assert leaked not in serialized
            assert [c["name"] for c in channels_resp["channels"]] == ["qywx_main", "tg_main", "hook_main"]
            assert channels_resp["channels"][1]["enabled"] is False
            assert routes_resp["routes"][0]["route_id"] == "r_main"
            assert routes_resp["routes"][0]["channel_name"] == ["qywx_main", "hook_main"]

            # 3. monitor/event 强制绑定 provider/source 与 entity_key 前缀
            m_resp = raw_a.post(
                "/ipc/v1/monitors",
                json={
                    "provider": "plugin_b",
                    "entity_key": "plugin_b:node1",
                    "name": "FakeB",
                    "category": "service",
                    "status": "healthy",
                },
            )
            assert m_resp.status_code == 200
            assert m_resp.json()["provider"] == "plugin_a"
            assert m_resp.json()["entity_key"] == "plugin_a:plugin_b:node1"

            e_resp = raw_a.post(
                "/ipc/v1/events",
                json={
                    "source": "plugin_b",
                    "event_type": "alert",
                    "entity_key": "cpu",
                    "title": "CPU",
                },
            )
            assert e_resp.status_code == 200
            assert e_resp.json()["source"] == "plugin_a"
            assert e_resp.json()["entity_key"] == "plugin_a:cpu"

            # 4. tasks 严格限制 task_id 前缀
            assert (
                raw_a.post(
                    "/ipc/v1/tasks/register",
                    json={"task_id": "plugin_b:evil", "name": "evil", "schedule": "* * * * *"},
                ).status_code
                == 403
            )
            assert (
                raw_a.post(
                    "/ipc/v1/tasks/register",
                    json={"task_id": "plugin_a:job1", "plugin_id": "plugin_b", "name": "Job 1", "schedule": "*/5 * * * *"},
                ).status_code
                == 200
            )
            assert store.list_tasks()[0]["plugin_id"] == "plugin_a"

        # 5. cache 严格按 plugin:{bound_plugin_id} 命名空间隔离
        client_a.cache_set("cursor", {"pos": 10})
        client_b.cache_set("cursor", {"pos": 99})
        assert client_a.cache_get("cursor") == {"pos": 10}
        assert client_b.cache_get("cursor") == {"pos": 99}
        assert client_a.cache_get("plugin:plugin_b:cursor") is None
        with store.connect() as db:
            rows = {r["namespace"]: r["value"] for r in db.execute("SELECT namespace, value FROM cache")}
        assert json.loads(rows["plugin:plugin_a"]) == {"pos": 10}
        assert json.loads(rows["plugin:plugin_b"]) == {"pos": 99}
    finally:
        host.stop()
        shutil.rmtree(sock_dir, ignore_errors=True)


def test_real_worker_e2e_ipc_and_sandbox_migration(tmp_path, monkeypatch):
    monkeypatch.setenv("PLUGIN_SOCKET_DIR", _short_socket_dir(tmp_path))
    for key in ("NH_PASSWORD", "NH_USER", "SESSION_SECRET", "NOTIFY_API_TOKEN"):
        monkeypatch.setenv(key, f"top-secret-{key}")

    store = Store(tmp_path)
    store.save_config(
        {
            "app": {"app_name": "Notify", "site_url": "https://site.example.invalid"},
            "channels": [
                {
                    "name": "hook_main",
                    "type": "webhook",
                    "enabled": True,
                    "config": {"webhook_url": "http://127.0.0.1:9/secret"},
                }
            ],
            "routes": [
                {
                    "route_id": "r1",
                    "route_name": "默认路由",
                    "channel_name": ["hook_main"],
                    "active": True,
                }
            ],
        }
    )
    store.save_plugin_config("e2e_demo", "E2E Demo", {"token": "cfg-123"})

    # 构造旧版 WORKDIR/conf/e2e_demo 状态文件，验证自动幂等迁移至沙箱
    legacy_conf = tmp_path / "conf" / "e2e_demo"
    legacy_conf.mkdir(parents=True, exist_ok=True)
    (legacy_conf / "state.json").write_text('{"migrated": true}', encoding="utf-8")

    plugin_dir = store.plugins_dir / "e2e_demo"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    (plugin_dir / "manifest.json").write_text(
        json.dumps({"id": "e2e_demo", "name": "E2E Demo", "version": "1.0.0"}),
        encoding="utf-8",
    )
    (plugin_dir / "__init__.py").write_text(
        """
import json
import os
import sys
from pathlib import Path
from fastapi import APIRouter

from notifyhub.controller.schedule import register_cron_job
from notifyhub.controller.server import server
from notifyhub.plugins.common import after_setup
from notifyhub.plugins.sdk import record_event, record_monitor
from notifyhub.plugins.utils import get_plugin_config

e2e_demo_router = APIRouter(prefix="/e2e_demo")

def _cron_tick():
    return None

@after_setup("e2e_demo", "注册定时任务")
def _setup():
    register_cron_job("*/5 * * * *", "E2E定时任务", _cron_tick)

@e2e_demo_router.get("/probe")
def probe():
    conf_file = Path(os.environ["WORKDIR"]) / "conf" / "e2e_demo" / "state.json"
    migrated = json.loads(conf_file.read_text(encoding="utf-8"))
    # 验证写入沙箱不会污染主 conf
    (Path(os.environ["WORKDIR"]) / "conf" / "e2e_demo" / "sandbox_only.txt").write_text("sandbox", encoding="utf-8")
    outbox_id = server.send_notify_by_router("r1", "IPC标题", "IPC正文")
    record_monitor("svc1", "E2E 服务", "healthy", "ok")
    event_id = record_event("sync", "svc1", "同步完成", "done")
    return {
        "config": get_plugin_config("e2e_demo"),
        "channels": server.notify_channels_config,
        "routes": server.notify_routers_config,
        "site_url": server.site_url,
        "outbox_id": outbox_id,
        "event_id": event_id,
        "workdir": os.environ.get("WORKDIR"),
        "plugin_data_dir": os.environ.get("PLUGIN_DATA_DIR"),
        "argv": sys.argv,
        "migrated": migrated,
        "leaked_secrets": [k for k in ("NH_PASSWORD", "NH_USER", "SESSION_SECRET", "NOTIFY_API_TOKEN") if k in os.environ],
    }
""",
        encoding="utf-8",
    )

    supervisor = PluginSupervisor(store)
    try:
        supervisor.reload("e2e_demo")
        assert stat.S_IMODE(supervisor.ipc_host.socket_path.stat().st_mode) == 0o600
        item = supervisor.processes["e2e_demo"]
        with httpx.Client(transport=httpx.HTTPTransport(uds=str(item.socket)), base_url="http://plugin") as client:
            resp = client.get("/api/plugins/e2e_demo/probe")
            assert resp.status_code == 200
            data = resp.json()

        expected_sandbox = str(tmp_path / "plugin-sandbox" / "e2e_demo")
        assert data["config"] == {"token": "cfg-123"}
        assert data["channels"] == [{"name": "hook_main", "type": "webhook", "enabled": True}]
        assert data["routes"][0]["route_id"] == "r1"
        assert data["site_url"] == "https://site.example.invalid"
        assert data["outbox_id"]
        assert data["event_id"]
        assert data["workdir"] == expected_sandbox
        assert data["workdir"] != str(tmp_path)
        assert data["plugin_data_dir"] == str(tmp_path / "plugin-data" / "e2e_demo")
        assert "--data-dir" not in data["argv"]
        assert data["migrated"] == {"migrated": True}
        assert data["leaked_secrets"] == []
        assert stat.S_IMODE((tmp_path / "plugin-sandbox" / "e2e_demo").stat().st_mode) == 0o700
        assert not (legacy_conf / "sandbox_only.txt").exists()

        # 验证数据库侧持久化生效
        assert len(store.delivery_status()) == 1
        assert store.list_monitors()[0]["provider"] == "e2e_demo"
        assert store.list_events("plugin")[0]["source"] == "e2e_demo"
        tasks = store.list_tasks()
        assert len(tasks) == 1 and tasks[0]["task_id"] == "e2e_demo:_cron_tick"

        # 验证二次重启不会覆写沙箱内已有文件
        (tmp_path / "plugin-sandbox" / "e2e_demo" / "conf" / "e2e_demo" / "state.json").write_text(
            '{"migrated": "modified-in-sandbox"}',
            encoding="utf-8",
        )
        supervisor.reload("e2e_demo")
        migrated_after = json.loads(
            (tmp_path / "plugin-sandbox" / "e2e_demo" / "conf" / "e2e_demo" / "state.json").read_text(encoding="utf-8")
        )
        assert migrated_after == {"migrated": "modified-in-sandbox"}
    finally:
        supervisor.stop_all()
