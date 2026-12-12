import ast
import re
import tomllib
from pathlib import Path

import pytest


REPO_ROOT = Path(__file__).parents[1]

SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
CHANGELOG_HEADING_RE = re.compile(r"^##\s+(\S+)\s+-\s+(\d{4}-\d{2}-\d{2})\s*$")
REQ_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
TEXT_SUFFIXES = {
    ".py",
    ".md",
    ".yml",
    ".yaml",
    ".toml",
    ".json",
    ".lock",
    ".txt",
    ".js",
    ".css",
    ".html",
    ".sh",
    ".env",
    ".example",
}
TEXT_FILENAMES = {"Dockerfile", "LICENSE", ".dockerignore", ".gitignore", ".env.example"}
IGNORED_DIRS = {".git", ".venv", "dist", "data", "__pycache__", ".pytest_cache"}


def _normalize_pkg_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def _extract_init_version(init_path: Path) -> str:
    if not init_path.is_file():
        raise AssertionError(f"缺少版本模块文件：{init_path}")
    tree = ast.parse(init_path.read_text(encoding="utf-8"), filename=str(init_path))
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__version__":
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                        return node.value.value.strip()
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == "__version__":
                if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    return node.value.value.strip()
    raise AssertionError(f"{init_path} 中未定义字符串常量 __version__")


def _validate_changelog(changelog_path: Path, expected_version: str) -> None:
    if not changelog_path.is_file():
        raise AssertionError(f"缺少更新日志文件：{changelog_path}")
    lines = changelog_path.read_text(encoding="utf-8").splitlines()
    first_heading_idx = None
    matched = None
    for idx, line in enumerate(lines):
        if line.startswith("## "):
            first_heading_idx = idx
            matched = CHANGELOG_HEADING_RE.match(line.strip())
            break
    if first_heading_idx is None or matched is None:
        raise AssertionError("CHANGELOG.md 缺少合法的首个版本标题（格式：## X.Y.Z - YYYY-MM-DD）")
    heading_version, _release_date = matched.groups()
    if heading_version != expected_version:
        raise AssertionError(
            f"CHANGELOG.md 首个版本为 {heading_version}，与 pyproject.toml ({expected_version}) 不一致"
        )
    body_lines = []
    for line in lines[first_heading_idx + 1 :]:
        if line.startswith("## "):
            break
        if line.strip():
            body_lines.append(line.strip())
    if not body_lines:
        raise AssertionError(f"CHANGELOG.md 版本 {expected_version} 缺少非空变更说明")


def _parse_requirements_lock(lock_path: Path) -> dict[str, str]:
    if not lock_path.is_file():
        raise AssertionError(f"缺少依赖锁文件：{lock_path}")
    locked: dict[str, str] = {}
    for raw_line in lock_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        spec = line.split(";", 1)[0].strip()
        if "==" not in spec:
            raise AssertionError(f"requirements.lock 存在非精确锁定条目：{raw_line}")
        pkg_part, ver_part = spec.split("==", 1)
        pkg_name = pkg_part.split("[", 1)[0].strip()
        locked[_normalize_pkg_name(pkg_name)] = ver_part.strip()
    return locked


def _parse_uv_lock(uv_lock_path: Path) -> dict[str, set[str]]:
    if not uv_lock_path.is_file():
        raise AssertionError(f"缺少 uv.lock：{uv_lock_path}")
    data = tomllib.loads(uv_lock_path.read_text(encoding="utf-8"))
    packages: dict[str, set[str]] = {}
    for pkg in data.get("package", []):
        name = pkg.get("name")
        ver = pkg.get("version")
        if name and ver:
            packages.setdefault(_normalize_pkg_name(str(name)), set()).add(str(ver))
    return packages


def _scan_conflict_markers(repo_root: Path) -> None:
    for path in repo_root.rglob("*"):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(repo_root).parts
        if any(part in IGNORED_DIRS or part.endswith(".egg-info") for part in rel_parts):
            continue
        if path.suffix not in TEXT_SUFFIXES and path.name not in TEXT_FILENAMES:
            continue
        for lineno, line in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), start=1):
            if line.startswith("<<<<<<< ") or line.startswith(">>>>>>> "):
                raise AssertionError(f"发现未处理的 Git 冲突标记：{path}:{lineno}")


def validate_release_consistency(repo_root: Path) -> str:
    """校验项目版本号、更新日志、部署示例、锁文件及无冲突标记的一致性。"""
    pyproject_path = repo_root / "pyproject.toml"
    if not pyproject_path.is_file():
        raise AssertionError(f"缺少 pyproject.toml：{pyproject_path}")
    pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = pyproject.get("project", {})
    version = str(project.get("version") or "").strip()
    if not SEMVER_RE.match(version):
        raise AssertionError(f"pyproject.toml 版本号格式不合法：{version!r}")

    init_version = _extract_init_version(repo_root / "src/notifyhub/__init__.py")
    if init_version != version:
        raise AssertionError(
            f"src/notifyhub/__init__.py __version__ ({init_version}) 与 pyproject.toml ({version}) 不一致"
        )

    _validate_changelog(repo_root / "CHANGELOG.md", version)

    expected_compose_tag = f"${{NOTIFY_VERSION:-{version}}}"
    for rel_compose in ("compose.yaml", "deploy/compose.sg.yaml"):
        compose_path = repo_root / rel_compose
        if not compose_path.is_file():
            raise AssertionError(f"缺少 Compose 文件：{compose_path}")
        if expected_compose_tag not in compose_path.read_text(encoding="utf-8"):
            raise AssertionError(f"{rel_compose} 未同步默认镜像标签 {expected_compose_tag}")

    env_path = repo_root / ".env.example"
    if not env_path.is_file():
        raise AssertionError(f"缺少环境变量示例文件：{env_path}")
    env_lines = env_path.read_text(encoding="utf-8").splitlines()
    if f"NOTIFY_VERSION={version}" not in env_lines:
        raise AssertionError(f".env.example 未包含配置行 NOTIFY_VERSION={version}")

    uv_packages = _parse_uv_lock(repo_root / "uv.lock")
    project_name = _normalize_pkg_name(str(project.get("name") or "notify-router"))
    uv_self_versions = uv_packages.get(project_name, set())
    if version not in uv_self_versions:
        raise AssertionError(
            f"uv.lock 中 {project_name} 版本 ({sorted(uv_self_versions)}) 与 pyproject.toml ({version}) 不一致，请运行 uv lock"
        )

    req_locked = _parse_requirements_lock(repo_root / "requirements.lock")
    for dep in project.get("dependencies", []):
        match = REQ_NAME_RE.match(str(dep))
        if not match:
            raise AssertionError(f"无法解析 pyproject.toml 依赖声明：{dep!r}")
        dep_name = _normalize_pkg_name(match.group(1))
        if dep_name not in req_locked:
            raise AssertionError(f"requirements.lock 缺少 pyproject.toml 直接依赖：{dep_name}")

    for pkg_name, pkg_ver in req_locked.items():
        uv_vers = uv_packages.get(pkg_name)
        if not uv_vers or pkg_ver not in uv_vers:
            raise AssertionError(
                f"requirements.lock 中 {pkg_name}=={pkg_ver} 与 uv.lock ({sorted(uv_vers or [])}) 不一致"
            )

    _scan_conflict_markers(repo_root)
    return version


def _build_valid_fixture(root: Path, version: str = "0.7.0") -> None:
    (root / "src/notifyhub").mkdir(parents=True)
    (root / "deploy").mkdir(parents=True)
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "notify-router"\nversion = "{version}"\ndependencies = ["fastapi>=0.115,<1"]\n',
        encoding="utf-8",
    )
    (root / "src/notifyhub/__init__.py").write_text(
        f'__version__ = "{version}"\n',
        encoding="utf-8",
    )
    (root / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## {version} - 2026-12-10\n\n- 架构重构验证。\n",
        encoding="utf-8",
    )
    compose_body = f"services:\n  notify-router:\n    image: ${{NOTIFY_IMAGE:-anlostyle/notify-router}}:${{NOTIFY_VERSION:-{version}}}\n"
    (root / "compose.yaml").write_text(compose_body, encoding="utf-8")
    (root / "deploy/compose.sg.yaml").write_text(compose_body, encoding="utf-8")
    (root / ".env.example").write_text(f"NH_USER=admin\nNOTIFY_VERSION={version}\n", encoding="utf-8")
    (root / "uv.lock").write_text(
        f'version = 1\n\n[[package]]\nname = "notify-router"\nversion = "{version}"\n\n[[package]]\nname = "fastapi"\nversion = "0.139.0"\n',
        encoding="utf-8",
    )
    (root / "requirements.lock").write_text("fastapi==0.139.0\n", encoding="utf-8")


def test_current_repo_release_consistency():
    version = validate_release_consistency(REPO_ROOT)
    assert SEMVER_RE.match(version)


def test_release_consistency_rejects_init_version_mismatch(tmp_path):
    _build_valid_fixture(tmp_path)
    (tmp_path / "src/notifyhub/__init__.py").write_text('__version__ = "0.6.99"\n', encoding="utf-8")
    with pytest.raises(AssertionError, match="__version__"):
        validate_release_consistency(tmp_path)


@pytest.mark.parametrize(
    "changelog_text",
    [
        "# Changelog\n\n## 0.6.99 - 2026-12-10\n\n- 旧版本。\n",
        "# Changelog\n\n## 0.7.0 - 2026-12-10\n\n## 0.6.99 - 2026-12-01\n\n- 旧版本。\n",
    ],
)
def test_release_consistency_rejects_missing_or_empty_changelog(tmp_path, changelog_text):
    _build_valid_fixture(tmp_path)
    (tmp_path / "CHANGELOG.md").write_text(changelog_text, encoding="utf-8")
    with pytest.raises(AssertionError, match="CHANGELOG.md"):
        validate_release_consistency(tmp_path)


@pytest.mark.parametrize(
    ("rel_path", "bad_content"),
    [
        ("compose.yaml", "services:\n  notify-router:\n    image: anlostyle/notify-router:${NOTIFY_VERSION:-0.6.0}\n"),
        ("deploy/compose.sg.yaml", "services:\n  notify-router:\n    image: anlostyle/notify-router:${NOTIFY_VERSION:-0.6.0}\n"),
        (".env.example", "NH_USER=admin\nNOTIFY_VERSION=0.6.0\n"),
    ],
)
def test_release_consistency_rejects_compose_and_env_drift(tmp_path, rel_path, bad_content):
    _build_valid_fixture(tmp_path)
    (tmp_path / rel_path).write_text(bad_content, encoding="utf-8")
    with pytest.raises(AssertionError, match=re.escape(rel_path)):
        validate_release_consistency(tmp_path)


def test_release_consistency_rejects_stale_uv_lock(tmp_path):
    _build_valid_fixture(tmp_path)
    (tmp_path / "uv.lock").write_text(
        'version = 1\n\n[[package]]\nname = "notify-router"\nversion = "0.6.21"\n\n[[package]]\nname = "fastapi"\nversion = "0.139.0"\n',
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="uv.lock"):
        validate_release_consistency(tmp_path)


def test_release_consistency_rejects_missing_dep_in_requirements_lock(tmp_path):
    _build_valid_fixture(tmp_path)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "notify-router"\nversion = "0.7.0"\ndependencies = ["fastapi>=0.115,<1", "httpx>=0.27,<1"]\n',
        encoding="utf-8",
    )
    with pytest.raises(AssertionError, match="requirements.lock 缺少 pyproject.toml 直接依赖：httpx"):
        validate_release_consistency(tmp_path)


def test_release_consistency_rejects_conflict_markers(tmp_path):
    _build_valid_fixture(tmp_path)
    marker = "<" * 7 + " HEAD"
    (tmp_path / "src/notifyhub/broken.py").write_text(f"{marker}\nx = 1\n", encoding="utf-8")
    with pytest.raises(AssertionError, match="冲突标记"):
        validate_release_consistency(tmp_path)


RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"


def _release_workflow_text() -> str:
    assert RELEASE_WORKFLOW.is_file(), f"缺少发版流水线：{RELEASE_WORKFLOW}"
    return RELEASE_WORKFLOW.read_text(encoding="utf-8")


def _image_job_text(text: str) -> str:
    marker = "\n  image:\n"
    assert marker in text, "release.yml 缺少 image job"
    return text.split(marker, 1)[1]


def test_release_workflow_is_valid_yaml_when_pyyaml_available():
    yaml = pytest.importorskip("yaml")
    data = yaml.safe_load(_release_workflow_text())
    jobs = data["jobs"]
    assert jobs["image"]["needs"] == "verify"
    assert jobs["image"]["permissions"] == {"contents": "read"}


def test_release_workflow_pushes_docker_hub_not_ghcr():
    text = _release_workflow_text()
    assert "ghcr.io" not in text
    assert "packages: write" not in text
    for needle in (
        "DOCKERHUB_USERNAME",
        "DOCKERHUB_TOKEN",
        "docker/login-action",
        "docker/setup-buildx-action",
        "docker/build-push-action",
        "docker/metadata-action",
    ):
        assert needle in text, f"release.yml 缺少 {needle}"


def test_release_workflow_image_job_gates_and_metadata():
    text = _release_workflow_text()
    # 触发条件与 verify 门禁保持不变
    assert "workflow_dispatch:" in text
    assert 'tags: ["v*"]' in text
    assert "uv run --frozen pytest -v" in text

    image = _image_job_text(text)
    assert "needs: verify" in image
    assert (
        "if: github.ref_type == 'tag' || (github.event_name == 'workflow_dispatch' && "
        "(github.ref == 'refs/heads/master' || github.ref == 'refs/heads/main'))"
    ) in image
    # 解析步骤内对非 tag 触发再做一层分支守门
    assert 'allowed_refs = {"refs/heads/master", "refs/heads/main"}' in image
    assert 'os.environ.get("GITHUB_REF", "")' in image
    assert "if actual_ref not in allowed_refs:" in image
    assert "    permissions:\n      contents: read\n    steps:" in image

    # 版本从 pyproject.toml 解析并校验 SemVer / Tag 一致
    assert 'tomllib.loads(Path("pyproject.toml")' in image
    assert '["project"]["version"]' in image
    assert r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?" in image
    assert 'f"v{version}"' in image
    assert "GITHUB_OUTPUT" in image
    for key in ("version=", "major_minor=", "is_stable=", "image_name="):
        assert key in image
    assert '/notify-router"' in image and ".lower()" in image

    # 登录 Docker Hub（无 registry 字段），secrets 只经 env/with 传入
    assert "registry:" not in image
    assert "password: ${{ secrets.DOCKERHUB_TOKEN }}" in image
    assert "username: ${{ secrets.DOCKERHUB_USERNAME }}" in image

    # 标签：正式版 version + major.minor + latest；预发布仅 version
    assert "images: ${{ steps.release.outputs.image_name }}" in image
    assert "type=raw,value=${{ steps.release.outputs.version }}\n" in image
    assert (
        "type=raw,value=${{ steps.release.outputs.major_minor }},"
        "enable=${{ steps.release.outputs.is_stable == 'true' }}"
    ) in image
    assert "type=raw,value=latest,enable=${{ steps.release.outputs.is_stable == 'true' }}" in image

    for needle in ("context: .", "push: true", "platforms: linux/amd64"):
        assert needle in image


def test_release_workflow_never_echoes_secrets():
    image = _image_job_text(_release_workflow_text())
    for line in image.splitlines():
        stripped = line.strip()
        if stripped.startswith(("echo", "print(")):
            assert "TOKEN" not in stripped, f"疑似打印 secret：{stripped}"
            assert "secrets." not in stripped, f"疑似打印 secret：{stripped}"
