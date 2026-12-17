import json
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).parents[1]))

from plugins.wx_mediary_invite import app, commands
from plugins.wx_mediary_invite.api import mediary_api
from plugins.wx_mediary_invite.api.mediary_api import MediaryClient, MediaryError, invitation_status
from plugins.wx_mediary_invite.utils import config


BASE_CONFIG = {
    "allowed_users": "boss, other",
    "site_name": "测试影院",
    "mediary_base_url": "https://media.test/",
    "mediary_token": "tok1",
    "default_hours": 72,
    "max_count": 10,
}


@pytest.fixture(autouse=True)
def plugin_config(monkeypatch, tmp_path):
    values = dict(BASE_CONFIG)
    monkeypatch.setattr(config, "_cache", values)
    monkeypatch.setattr(config, "_fetched_at", float("inf"))
    monkeypatch.setenv("PLUGIN_DATA_DIR", str(tmp_path))
    return values


def test_parse_defaults_and_legacy_site_number():
    for text in ["邀请", "卡密", "卡密1", "发卡"]:
        command = commands.parse_command(text)
        assert (command.action, command.error, command.count, command.hours, command.libraries) == ("generate", "", 1, 72, []), text
    assert commands.parse_command("库存1").action == "stock"


def test_parse_count_hours_days_and_libraries():
    command = commands.parse_command("邀请 3张 24小时 国产剧集 欧美剧集")
    assert (command.count, command.hours, command.libraries) == (3, 24, ["国产剧集", "欧美剧集"])
    assert commands.parse_command("邀请 2个 7天").hours == 168
    assert commands.parse_command("邀请 12h").hours == 12


def test_parse_limits_and_errors():
    assert "张数写成 2张" in commands.parse_command("邀请 5").error
    assert "1 到 10" in commands.parse_command("邀请 50张").error
    assert "30 天" in commands.parse_command("邀请 31天").error
    assert "30 天" in commands.parse_command("邀请 0小时").error
    assert commands.parse_command("作废").error.startswith("用法")
    assert commands.parse_command("你好").action == "help"
    assert commands.parse_command("作废 #5").target == "#5"


def test_render_card_drops_empty_lines():
    text = commands.render_card(
        commands.DEFAULT_CARD_TEMPLATE,
        {"site": "X", "invite_url": "https://m/invite/t", "hours_text": "3 天", "expire_at": "12-20 20:47", "scope": "全部媒体库", "server_url": ""},
    )
    assert "注册链接：https://m/invite/t" in text
    assert "Emby 服务器" not in text


def test_invitation_status():
    assert invitation_status({"used_at": "2026-01-01 00:00:00"}) == "used"
    assert invitation_status({"revoked_at": "x"}) == "revoked"
    assert invitation_status({"expires_at": "2000-01-01 00:00:00"}) == "expired"
    assert invitation_status({"expires_at": "2999-01-01 00:00:00"}) == "active"


def _client(handler):
    return MediaryClient(transport=httpx.MockTransport(handler))


def test_client_create_sends_bearer_and_body():
    calls = []

    def handler(request):
        calls.append((request.method, request.url.path, request.headers.get("authorization"), json.loads(request.content)))
        return httpx.Response(
            201,
            json={"invitation": {"id": 7, "expires_at": "2026-12-20 12:47:17"}, "public_base_url": "https://pub.test/", "token": "TKN"},
        )

    invitation = _client(handler).create(72)
    assert invitation.url == "https://pub.test/invite/TKN"
    assert calls == [("POST", "/api/media-service/invitations", "Bearer tok1", {"access_mode": "all", "library_ids": [], "expires_in_hours": 72})]
    _client(handler).create(24, ["abc"])
    assert calls[1][3] == {"access_mode": "selected", "library_ids": ["abc"], "expires_in_hours": 24}


def test_client_errors():
    with pytest.raises(MediaryError, match="Token 无效"):
        _client(lambda r: httpx.Response(401, json={"error": "unauthorized"})).invitations()
    with pytest.raises(MediaryError, match="1 小时到 30 天"):
        _client(lambda r: httpx.Response(400, json={"error": "邀请有效期必须在 1 小时到 30 天之间"})).create(72)
    with pytest.raises(MediaryError, match="未返回邀请链接"):
        _client(lambda r: httpx.Response(201, json={"invitation": {"id": 1}})).create(72)


def test_client_requires_token(plugin_config):
    plugin_config["mediary_token"] = ""
    with pytest.raises(MediaryError, match="Token"):
        _client(lambda r: pytest.fail("should not call Mediary")).invitations()


class FakeClient:
    def __init__(self):
        self.created = []
        self.deleted = []
        self.items = {
            1: {"id": 1, "access_mode": "all", "expires_at": "2999-01-01 00:00:00", "used_at": None, "revoked_at": None},
            2: {"id": 2, "access_mode": "all", "expires_at": "2999-01-01 00:00:00", "used_at": "2026-12-17 12:00:00", "revoked_at": None},
        }

    def create(self, hours, library_ids=None):
        new_id = max(self.items) + 1
        self.items[new_id] = {"id": new_id, "access_mode": "selected" if library_ids else "all", "library_ids": library_ids or [], "expires_at": "2999-01-01 00:00:00", "used_at": None, "revoked_at": None}
        self.created.append((hours, library_ids))
        return mediary_api.Invitation(new_id, f"T{new_id}", "2026-12-20 12:47:17", "https://pub.test")

    def invitations(self):
        return list(self.items.values())

    def delete(self, invitation_id):
        self.deleted.append(invitation_id)
        self.items.pop(invitation_id, None)

    def users(self):
        return [{"username": "friend", "created_at": "2026-12-17 12:00:03"}, {"username": "old", "created_at": "2026-01-01 00:00:00"}]

    def libraries(self):
        return [{"id": "aa", "name": "国产剧集"}, {"id": "bb", "name": "欧美剧集"}]


@pytest.fixture
def fake(monkeypatch):
    fake = FakeClient()
    monkeypatch.setattr(commands, "client", lambda: fake)
    return fake


def test_generate_messages_summary_and_batch(fake):
    replies = commands.handle_command("邀请 2张 3天")
    assert fake.created == [(72, []), (72, [])]
    assert len(replies) == 3
    assert "注册链接：https://pub.test/invite/T3" in replies[0]
    assert "有效期：3 天内注册（12-20 20:47 前）" in replies[0]
    assert "Emby 服务器：https://pub.test" in replies[0]
    batch_id = replies[2].split("批次：")[1].split("\n")[0]
    assert commands.load_batches()[batch_id] == [3, 4]
    assert replies[2].endswith(f"作废 {batch_id}")


def test_generate_with_libraries_and_unknown(fake):
    replies = commands.handle_command("邀请 国产剧集")
    assert fake.created == [(72, ["aa"])]
    assert "可看内容：国产剧集" in replies[0]
    assert "没有媒体库：动漫" in commands.handle_command("邀请 动漫")[0]


def test_stock_history_and_revoke(fake):
    replies = commands.handle_command("邀请 2张")
    batch_id = replies[-1].split("批次：")[1].split("\n")[0]
    stock = commands.handle_command("库存")[0]
    assert "共 3 个" in stock and f"批次 {batch_id}" in stock
    assert "#2  friend" in commands.handle_command("记录")[0]
    result = commands.handle_command(f"作废 {batch_id}")[0]
    assert "作废 2 个" in result and sorted(fake.deleted) == [3, 4]
    assert "已被使用，保留" in commands.handle_command("作废 #2")[0]
    assert "作废 1 个" in commands.handle_command("作废 #1")[0]
    assert "没有找到批次" in commands.handle_command("作废 nope")[0]


def test_partial_failure_is_reported(fake, monkeypatch):
    original = fake.create
    calls = {"n": 0}

    def flaky(hours, library_ids=None):
        calls["n"] += 1
        if calls["n"] == 2:
            raise MediaryError("Mediary 挂了")
        return original(hours, library_ids)

    monkeypatch.setattr(fake, "create", flaky)
    replies = commands.handle_command("邀请 3张")
    assert len(replies) == 2
    assert "只成功 1 个：Mediary 挂了" in replies[-1]


def test_authorize(plugin_config):
    assert app.authorize("boss") is None
    assert "UserID：stranger" in app.authorize("stranger")
    plugin_config["allowed_users"] = ""
    assert "你的 UserID：boss" in app.authorize("boss")


def test_duplicate_message_ids_are_dropped():
    app.seen_messages.clear()
    assert app.first_delivery("m1") is True
    assert app.first_delivery("m1") is False


def test_router_paths():
    paths = {route.path for route in app.wx_mediary_invite_router.routes}
    assert paths == {"/wx-mediary-invite/chat"}
