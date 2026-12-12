import importlib
import re
import shutil
import subprocess
import tomllib
from importlib.resources import files
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

STATIC_IMPORT_RE = re.compile(
    r"(?m)^[ \t]*import[ \t]+(?:(?:\{[^}]*\}|[\w*\s,$]+)[ \t]+from[ \t]+)?['\"]([^'\"]+)['\"]"
)
STATIC_REEXPORT_RE = re.compile(
    r"(?m)^[ \t]*export[ \t]+(?:\{[^}]*\}|\*(?:[ \t]+as[ \t]+\w+)?)[ \t]+from[ \t]+['\"]([^'\"]+)['\"]"
)


def _static_root() -> Path:
    return Path(str(files("notifyhub").joinpath("static"))).resolve()


def _all_js_files(static_root: Path) -> list[Path]:
    js_files = [static_root / "app.js"]
    js_dir = static_root / "js"
    if js_dir.is_dir():
        js_files.extend(sorted(js_dir.rglob("*.js")))
    return [path.resolve() for path in js_files]


def _extract_specifiers(source: str) -> list[str]:
    specifiers = STATIC_IMPORT_RE.findall(source)
    specifiers.extend(STATIC_REEXPORT_RE.findall(source))
    return specifiers


def _build_dependency_graph(static_root: Path) -> dict[Path, list[Path]]:
    graph: dict[Path, list[Path]] = {}
    for file_path in _all_js_files(static_root):
        source = file_path.read_text(encoding="utf-8")
        deps: list[Path] = []
        for spec in _extract_specifiers(source):
            assert spec.startswith(("./", "../")), f"{file_path}: 非相对 ESM 导入路径 {spec!r}"
            assert spec.endswith(".js"), f"{file_path}: 原生 ESM 导入必须以 .js 结尾: {spec!r}"
            target = (file_path.parent / spec).resolve()
            assert target.is_relative_to(static_root), f"{file_path}: 导入路径越出 static 目录: {spec!r}"
            assert target.is_file(), f"{file_path}: 导入目标不存在: {spec!r} -> {target}"
            deps.append(target)
        graph[file_path] = deps
    return graph


EXPECTED_PAGE_MODULES = {
    "channels.js",
    "dashboard.js",
    "deliveries.js",
    "logs.js",
    "monitors.js",
    "plugins.js",
    "routes.js",
    "settings.js",
    "tasks.js",
    "templates.js",
}


def test_legacy_pages_module_removed():
    static_root = _static_root()
    assert not (static_root / "js" / "legacy_pages.js").exists()
    pages_dir = static_root / "js" / "pages"
    assert pages_dir.is_dir()
    actual_pages = {path.name for path in pages_dir.glob("*.js")}
    assert EXPECTED_PAGE_MODULES.issubset(actual_pages)


def test_index_loads_app_as_es_module():
    html = (_static_root() / "index.html").read_text(encoding="utf-8")
    assert '<script type="module" src="/static/app.js"></script>' in html


def test_esm_dependency_graph_is_acyclic_and_fully_reachable():
    static_root = _static_root()
    entry = (static_root / "app.js").resolve()
    graph = _build_dependency_graph(static_root)

    # DFS 环检测：严格禁止任何循环依赖
    state: dict[Path, int] = {}  # 0=未访问, 1=访问中, 2=已完成
    stack: list[Path] = []

    def dfs(node: Path) -> None:
        state[node] = 1
        stack.append(node)
        for nxt in graph.get(node, []):
            nxt_state = state.get(nxt, 0)
            if nxt_state == 1:
                cycle_start = stack.index(nxt)
                cycle = " -> ".join(str(p.relative_to(static_root)) for p in [*stack[cycle_start:], nxt])
                raise AssertionError(f"检测到 ESM 循环依赖: {cycle}")
            if nxt_state == 0:
                dfs(nxt)
        stack.pop()
        state[node] = 2

    for node in graph:
        if state.get(node, 0) == 0:
            dfs(node)

    # 从入口 app.js 出发的可达性校验：禁止孤立死模块
    reachable: set[Path] = set()
    queue = [entry]
    while queue:
        cur = queue.pop()
        if cur in reachable:
            continue
        reachable.add(cur)
        queue.extend(graph.get(cur, []))

    unreachable = [str(p.relative_to(static_root)) for p in graph if p not in reachable]
    assert not unreachable, f"存在无法从 app.js 到达的孤立模块: {unreachable}"


def test_static_esm_http_headers_and_mime_types(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKDIR", str(tmp_path))
    main = importlib.import_module("notifyhub.main")
    static_root = _static_root()
    assets = [f"/static/{path.relative_to(static_root).as_posix()}" for path in _all_js_files(static_root)]
    for page_name in sorted(EXPECTED_PAGE_MODULES):
        assert f"/static/js/pages/{page_name}" in assets

    client = TestClient(main.app)
    try:
        removed_response = client.get("/static/js/legacy_pages.js")
        assert removed_response.status_code == 404

        for asset in assets:
            response = client.get(asset)
            assert response.status_code == 200, asset
            assert "javascript" in response.headers.get("content-type", "").lower(), asset
            assert "no-cache" in response.headers.get("cache-control", ""), asset
            etag = response.headers.get("etag")
            assert etag, asset

        app_etag = client.get("/static/app.js").headers["etag"]
        not_modified = client.get("/static/app.js", headers={"If-None-Match": app_etag})
        assert not_modified.status_code == 304
        assert "no-cache" in not_modified.headers.get("cache-control", "")
    finally:
        client.close()


def test_all_static_js_files_pass_node_syntax_check():
    node = shutil.which("node")
    if not node:
        pytest.skip("node executable not available")
    static_root = _static_root()
    for js_file in _all_js_files(static_root):
        result = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True)
        assert result.returncode == 0, f"{js_file.relative_to(static_root)} 语法校验失败:\n{result.stderr}"


def test_pyproject_package_data_covers_all_static_assets():
    repo_root = Path(__file__).parents[1]
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))
    patterns = pyproject.get("tool", {}).get("setuptools", {}).get("package-data", {}).get("notifyhub", [])
    assert patterns, "pyproject.toml 缺少 [tool.setuptools.package-data].notifyhub 配置"

    pkg_root = (repo_root / "src" / "notifyhub").resolve()
    matched_files: set[Path] = set()
    for pattern in patterns:
        for matched in pkg_root.glob(pattern):
            if matched.is_file():
                matched_files.add(matched.resolve())

    expected_files = {p.resolve() for p in (pkg_root / "static").rglob("*") if p.is_file()}
    expected_files.add((pkg_root / "emby_templates.json").resolve())

    missing = sorted(str(p.relative_to(pkg_root)) for p in (expected_files - matched_files))
    assert not missing, f"pyproject.toml package-data 遗漏以下静态/模板资产: {missing}"
