import hashlib
import io
import json
import re
import tempfile
import zipfile
from pathlib import Path

import pytest

import notifyhub
from notifyhub.plugin_store import PluginStore, SHA256_HEX_RE, compute_directory_sha256
from notifyhub.store import Store


SOURCE = "https://plugins.example.com/index.json"
ARCHIVE = "https://plugins.example.com/bundle.zip"
REPOSITORY = Path(__file__).parents[1]


def bundle(version="1.0.0", extra=None, preserve=None, init_code="VALUE = 1\n"):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        archive.writestr(
            "repo/plugins/demo/manifest.json",
            json.dumps({"id": "demo", "name": "Demo", "version": version, "preserve": preserve or []}),
        )
        archive.writestr("repo/plugins/demo/__init__.py", init_code)
        for name, content in extra or []:
            archive.writestr(name, content)
    return output.getvalue()


def index(version="1.0.0", **extra_fields):
    entry = {
        "id": "demo",
        "name": "Demo",
        "version": version,
        "archive_url": ARCHIVE,
        "subdir": "repo/plugins/demo",
        **extra_fields,
    }
    return json.dumps(
        {
            "schema_version": 1,
            "name": "Test plugins",
            "plugins": [entry],
        }
    ).encode()


def directory_digest_from_archive(archive_bytes: bytes, subdir: str = "repo/plugins/demo") -> str:
    with tempfile.TemporaryDirectory() as tmp:
        staging = Path(tmp) / "plugin"
        staging.mkdir()
        PluginStore._extract_plugin(archive_bytes, subdir, staging)
        return compute_directory_sha256(staging)


def test_install_and_update_plugin_with_backup(tmp_path, monkeypatch):
    store = Store(tmp_path)
    manager = PluginStore(store)
    versions = {"current": "1.0.0"}

    monkeypatch.setattr("notifyhub.plugin_store._validate_remote_url", lambda url: url)
    monkeypatch.setattr(
        manager,
        "_fetch_bytes",
        lambda url, _limit: index(versions["current"]) if url == SOURCE else bundle(versions["current"], preserve=["state.json"]),
    )

    result = manager.install(SOURCE, "demo")
    assert result["restart_required"] is True
    assert result["backup"] is None
    assert json.loads((store.plugins_dir / "demo" / "manifest.json").read_text())["version"] == "1.0.0"
    (store.plugins_dir / "demo" / "state.json").write_text('{"cursor":42}')

    versions["current"] = "1.1.0"
    catalog = manager.catalog([SOURCE])
    assert catalog["plugins"][0]["update_available"] is True
    result = manager.install(SOURCE, "demo")
    assert result["backup"]
    assert json.loads((store.plugins_dir / "demo" / "manifest.json").read_text())["version"] == "1.1.0"
    assert json.loads((store.plugins_dir / "demo" / "state.json").read_text())["cursor"] == 42
    assert (tmp_path / "plugin-backups").is_dir()


def test_uninstall_moves_plugin_to_recoverable_backup(tmp_path):
    store = Store(tmp_path)
    plugin = store.plugins_dir / "demo"
    plugin.mkdir()
    (plugin / "manifest.json").write_text('{"id":"demo","version":"1"}')
    result = PluginStore(store).uninstall("demo")
    assert not plugin.exists()
    assert result["restart_required"] is True
    assert (tmp_path / "plugin-backups" / result["backup"].split("/")[-1] / "manifest.json").exists()


def test_restore_replaces_failed_candidate_with_backup(tmp_path):
    store = Store(tmp_path)
    plugin = store.plugins_dir / "demo"
    plugin.mkdir()
    (plugin / "manifest.json").write_text('{"id":"demo","version":"1"}')
    removed = PluginStore(store).uninstall("demo")
    plugin.mkdir()
    (plugin / "manifest.json").write_text('{"id":"demo","version":"2-broken"}')
    result = PluginStore(store).restore("demo", removed["backup"])
    assert result["restored"] is True
    assert json.loads((plugin / "manifest.json").read_text())["version"] == "1"
    assert Path(result["failed_backup"]).is_dir()


def test_archive_rejects_path_traversal(tmp_path):
    archive = bundle(extra=[("repo/plugins/demo/../escape.py", "bad")])
    with pytest.raises(ValueError, match="不安全路径"):
        PluginStore._extract_plugin(archive, "repo/plugins/demo", tmp_path)


def test_catalog_reports_source_failure_without_hiding_other_sources(tmp_path, monkeypatch):
    manager = PluginStore(Store(tmp_path))
    monkeypatch.setattr("notifyhub.plugin_store._validate_remote_url", lambda url: url)
    monkeypatch.setattr(manager, "_fetch_bytes", lambda url, _limit: index() if url == SOURCE else b"not-json")
    result = manager.catalog(["https://bad.example.com/index.json", SOURCE])
    assert result["sources"][0]["status"] == "error"
    assert result["sources"][1]["status"] == "ok"
    assert result["plugins"][0]["id"] == "demo"


def test_official_index_matches_plugin_manifests():
    catalog = json.loads((REPOSITORY / "plugin-store.json").read_text(encoding="utf-8"))
    indexed = {item["id"]: item for item in catalog["plugins"]}
    manifests = {}
    for path in (REPOSITORY / "plugins").glob("*/manifest.json"):
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifests[manifest["id"]] = (manifest, path.parent.name)
    assert catalog["schema_version"] == 1
    assert indexed.keys() == manifests.keys()
    for plugin_id, (manifest, directory) in manifests.items():
        entry = indexed[plugin_id]
        assert entry["version"] == manifest["version"]
        assert "refs/heads/master" not in entry["archive_url"]
        url_match = re.fullmatch(
            r"https://github\.com/anlostyle/notify-router/archive/([0-9a-f]{40})\.zip",
            entry["archive_url"],
        )
        assert url_match, f"{plugin_id} archive_url 未固定到 40 位 commit SHA: {entry['archive_url']}"
        commit_sha = url_match.group(1)
        assert entry["subdir"] == f"notify-router-{commit_sha}/plugins/{directory}"
        content_sha256 = entry.get("content_sha256")
        assert isinstance(content_sha256, str) and SHA256_HEX_RE.fullmatch(content_sha256)
        assert content_sha256 == compute_directory_sha256(REPOSITORY / "plugins" / directory)


def test_compute_directory_sha256_ignores_runtime_and_cache_files(tmp_path):
    plugin_dir = tmp_path / "demo"
    (plugin_dir / "nested" / "__pycache__").mkdir(parents=True)
    (plugin_dir / ".git").mkdir()
    (plugin_dir / "manifest.json").write_text('{"id":"demo","version":"1.0.0"}', encoding="utf-8")
    (plugin_dir / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    (plugin_dir / "nested" / "helper.py").write_text("X = 2\n", encoding="utf-8")
    base_digest = compute_directory_sha256(plugin_dir)

    (plugin_dir / "nested" / "__pycache__" / "helper.cpython-313.pyc").write_bytes(b"pyc-bytes")
    (plugin_dir / "bad.pyo").write_bytes(b"pyo-bytes")
    (plugin_dir / ".DS_Store").write_bytes(b"ds-store")
    (plugin_dir / ".git" / "HEAD").write_text("ref: refs/heads/master\n", encoding="utf-8")
    (plugin_dir / "plugin_state.json").write_text('{"secret":"runtime"}', encoding="utf-8")
    (plugin_dir / "link.py").symlink_to(plugin_dir / "__init__.py")
    assert compute_directory_sha256(plugin_dir) == base_digest

    (plugin_dir / "nested" / "helper.py").write_text("X = 3\n", encoding="utf-8")
    assert compute_directory_sha256(plugin_dir) != base_digest


def test_install_verifies_archive_sha256_success_and_tamper(tmp_path, monkeypatch):
    store = Store(tmp_path)
    manager = PluginStore(store)
    archive = bundle("1.0.0")
    archive_sha = hashlib.sha256(archive).hexdigest()

    monkeypatch.setattr("notifyhub.plugin_store._validate_remote_url", lambda url: url)
    monkeypatch.setattr(
        manager,
        "_fetch_bytes",
        lambda url, _limit: index("1.0.0", sha256=archive_sha) if url == SOURCE else archive,
    )

    catalog = manager.catalog([SOURCE])
    assert catalog["plugins"][0]["integrity_verified"] is True
    assert catalog["plugins"][0]["integrity_algorithms"] == ["sha256"]

    result = manager.install(SOURCE, "demo")
    assert result["integrity_verified"] is True
    assert result["verified_algo"] == ["sha256"]

    tampered = bytearray(bundle("2.0.0"))
    tampered[-1] ^= 0xFF
    monkeypatch.setattr(
        manager,
        "_fetch_bytes",
        lambda url, _limit: index("2.0.0", sha256=archive_sha) if url == SOURCE else bytes(tampered),
    )
    with pytest.raises(ValueError, match="sha256 校验失败"):
        manager.install(SOURCE, "demo")
    assert json.loads((store.plugins_dir / "demo" / "manifest.json").read_text())["version"] == "1.0.0"


def test_install_verifies_content_sha256_with_preserve_and_tamper(tmp_path, monkeypatch):
    store = Store(tmp_path)
    manager = PluginStore(store)
    monkeypatch.setattr("notifyhub.plugin_store._validate_remote_url", lambda url: url)

    v1 = bundle("1.0.0", preserve=["state.json"])
    monkeypatch.setattr(
        manager,
        "_fetch_bytes",
        lambda url, _limit: index("1.0.0", content_sha256=directory_digest_from_archive(v1)) if url == SOURCE else v1,
    )
    first = manager.install(SOURCE, "demo")
    assert first["integrity_verified"] is True
    assert first["verified_algo"] == ["content_sha256"]
    (store.plugins_dir / "demo" / "state.json").write_text('{"cursor":99}', encoding="utf-8")

    v2 = bundle("1.1.0", preserve=["state.json"])
    v2_content_sha = directory_digest_from_archive(v2)
    monkeypatch.setattr(
        manager,
        "_fetch_bytes",
        lambda url, _limit: index("1.1.0", content_sha256=v2_content_sha) if url == SOURCE else v2,
    )
    second = manager.install(SOURCE, "demo")
    assert second["verified_algo"] == ["content_sha256"]
    assert json.loads((store.plugins_dir / "demo" / "manifest.json").read_text())["version"] == "1.1.0"
    assert json.loads((store.plugins_dir / "demo" / "state.json").read_text())["cursor"] == 99

    v3_tampered = bundle("1.2.0", preserve=["state.json"], init_code="VALUE = 999\n")
    monkeypatch.setattr(
        manager,
        "_fetch_bytes",
        lambda url, _limit: index("1.2.0", content_sha256=v2_content_sha) if url == SOURCE else v3_tampered,
    )
    with pytest.raises(ValueError, match="content_sha256 校验失败"):
        manager.install(SOURCE, "demo")
    assert json.loads((store.plugins_dir / "demo" / "manifest.json").read_text())["version"] == "1.1.0"
    assert (store.plugins_dir / "demo" / "__init__.py").read_text() == "VALUE = 1\n"


def test_install_verifies_both_sha256_and_content_sha256(tmp_path, monkeypatch):
    store = Store(tmp_path)
    manager = PluginStore(store)
    archive = bundle("1.0.0")
    archive_sha = hashlib.sha256(archive).hexdigest()
    content_sha = directory_digest_from_archive(archive)
    monkeypatch.setattr("notifyhub.plugin_store._validate_remote_url", lambda url: url)

    monkeypatch.setattr(
        manager,
        "_fetch_bytes",
        lambda url, _limit: index("1.0.0", sha256=archive_sha, content_sha256=content_sha) if url == SOURCE else archive,
    )
    result = manager.install(SOURCE, "demo")
    assert result["integrity_verified"] is True
    assert result["verified_algo"] == ["sha256", "content_sha256"]

    bad_content_sha = "0" * 64
    monkeypatch.setattr(
        manager,
        "_fetch_bytes",
        lambda url, _limit: index("1.0.0", sha256=archive_sha, content_sha256=bad_content_sha) if url == SOURCE else archive,
    )
    with pytest.raises(ValueError, match="content_sha256 校验失败"):
        manager.install(SOURCE, "demo")

    other_archive = bundle("1.0.0", extra=[("repo/plugins/demo/extra.txt", "extra")])
    monkeypatch.setattr(
        manager,
        "_fetch_bytes",
        lambda url, _limit: index("1.0.0", sha256="f" * 64, content_sha256=content_sha) if url == SOURCE else other_archive,
    )
    with pytest.raises(ValueError, match="sha256 校验失败"):
        manager.install(SOURCE, "demo")


@pytest.mark.parametrize(
    "bad_fields",
    [
        {"sha256": "A" * 64},
        {"sha256": "abcd"},
        {"sha256": "g" * 64},
        {"sha256": ""},
        {"content_sha256": "A" * 64},
        {"content_sha256": "1234"},
        {"content_sha256": "z" * 64},
        {"min_core_version": ""},
        {"min_core_version": "   "},
        {"min_core_version": "invalid!"},
    ],
)
def test_source_index_rejects_invalid_integrity_or_version_fields(tmp_path, monkeypatch, bad_fields):
    manager = PluginStore(Store(tmp_path))
    monkeypatch.setattr("notifyhub.plugin_store._validate_remote_url", lambda url: url)
    monkeypatch.setattr(manager, "_fetch_bytes", lambda _url, _limit: index("1.0.0", **bad_fields))
    with pytest.raises(ValueError, match="格式无效"):
        manager.source_index(SOURCE)


def test_legacy_source_without_hashes_respects_strict_mode_env(tmp_path, monkeypatch):
    store = Store(tmp_path)
    manager = PluginStore(store)
    archive = bundle("1.0.0")
    monkeypatch.setattr("notifyhub.plugin_store._validate_remote_url", lambda url: url)
    monkeypatch.setattr(
        manager,
        "_fetch_bytes",
        lambda url, _limit: index("1.0.0") if url == SOURCE else archive,
    )

    monkeypatch.delenv("PLUGIN_STORE_REQUIRE_SHA256", raising=False)
    catalog = manager.catalog([SOURCE])
    assert catalog["plugins"][0]["integrity_verified"] is False
    assert catalog["plugins"][0]["integrity_algorithms"] == []

    result = manager.install(SOURCE, "demo")
    assert result["integrity_verified"] is False
    assert result["verified_algo"] == []

    monkeypatch.setenv("PLUGIN_STORE_REQUIRE_SHA256", "1")
    with pytest.raises(ValueError, match="严格模式已启用"):
        manager.install(SOURCE, "demo")


def test_install_blocks_when_core_version_below_min_core_version(tmp_path, monkeypatch):
    store = Store(tmp_path)
    manager = PluginStore(store)
    archive = bundle("1.0.0")
    monkeypatch.setattr(notifyhub, "__version__", "0.6.21")
    monkeypatch.setattr("notifyhub.plugin_store._validate_remote_url", lambda url: url)
    monkeypatch.setattr(
        manager,
        "_fetch_bytes",
        lambda url, _limit: index("1.0.0", min_core_version="0.7.0") if url == SOURCE else archive,
    )

    catalog = manager.catalog([SOURCE])
    assert catalog["plugins"][0]["min_core_version"] == "0.7.0"

    with pytest.raises(ValueError, match="低于插件 demo 要求的最低版本 0.7.0"):
        manager.install(SOURCE, "demo")
    assert not (store.plugins_dir / "demo").exists()

    monkeypatch.setattr(notifyhub, "__version__", "0.7.0")
    result = manager.install(SOURCE, "demo")
    assert result["id"] == "demo"


@pytest.mark.parametrize(
    "smuggled_path",
    [
        "repo/plugins/demo/__pycache__/evil.pyc",
        "repo/plugins/demo/evil.pyo",
        "repo/plugins/demo/plugin_state.json",
        "repo/plugins/demo/.git/config",
    ],
)
def test_install_rejects_ignored_bytecode_metadata_and_runtime_files_in_archive(tmp_path, monkeypatch, smuggled_path):
    store = Store(tmp_path)
    manager = PluginStore(store)
    monkeypatch.setattr("notifyhub.plugin_store._validate_remote_url", lambda url: url)

    clean_v1 = bundle("1.0.0")
    clean_v1_sha = directory_digest_from_archive(clean_v1)
    monkeypatch.setattr(
        manager,
        "_fetch_bytes",
        lambda url, _limit: index("1.0.0", content_sha256=clean_v1_sha) if url == SOURCE else clean_v1,
    )
    manager.install(SOURCE, "demo")

    # 构造仅额外夹带被摘要跳过文件的 1.1.0 压缩包，并故意使用正常文件的 content_sha256
    clean_v2 = bundle("1.1.0")
    clean_v2_sha = directory_digest_from_archive(clean_v2)
    smuggled_v2 = bundle("1.1.0", extra=[(smuggled_path, "malicious-payload")])
    monkeypatch.setattr(
        manager,
        "_fetch_bytes",
        lambda url, _limit: index("1.1.0", content_sha256=clean_v2_sha) if url == SOURCE else smuggled_v2,
    )

    with pytest.raises(ValueError, match="不允许的字节码、仓库元数据或运行态文件"):
        manager.install(SOURCE, "demo")
    assert json.loads((store.plugins_dir / "demo" / "manifest.json").read_text())["version"] == "1.0.0"
    assert not (store.plugins_dir / "demo" / Path(smuggled_path).relative_to("repo/plugins/demo")).exists()


def test_install_skips_ds_store_without_writing_to_target(tmp_path, monkeypatch):
    store = Store(tmp_path)
    manager = PluginStore(store)
    monkeypatch.setattr("notifyhub.plugin_store._validate_remote_url", lambda url: url)

    clean = bundle("1.0.0")
    clean_sha = directory_digest_from_archive(clean)
    with_ds_store = bundle(
        "1.0.0",
        extra=[
            ("repo/plugins/demo/.DS_Store", "finder-meta"),
            ("repo/plugins/demo/nested/.DS_Store", "nested-meta"),
        ],
    )
    monkeypatch.setattr(
        manager,
        "_fetch_bytes",
        lambda url, _limit: index("1.0.0", content_sha256=clean_sha) if url == SOURCE else with_ds_store,
    )

    result = manager.install(SOURCE, "demo")
    assert result["integrity_verified"] is True
    assert result["verified_algo"] == ["content_sha256"]
    assert not (store.plugins_dir / "demo" / ".DS_Store").exists()
    assert not (store.plugins_dir / "demo" / "nested" / ".DS_Store").exists()
