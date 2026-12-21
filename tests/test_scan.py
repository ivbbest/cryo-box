"""Tests for include/exclude scanning and scan.json."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from cryo_box.cli import app
from cryo_box.registry import Defaults, Project, load_registry
from cryo_box.scan import (
    ScanError,
    format_explain,
    matches,
    scan_project,
    write_scan,
)

runner = CliRunner()


def _touch(root: Path, relative: str, payload: bytes = b"x") -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)


def test_symlinked_directory_is_reported_and_not_followed(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py")
    (root / "linked").symlink_to(root / "src", target_is_directory=True)

    result = scan_project("demo", _project(root, include=["**/*"]), _defaults())

    assert [item.path for item in result.files] == ["src/main.py"]
    assert result.skipped_symlinks == ("linked",)


def test_symlinked_directory_escaping_root_aborts(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py")
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "linked").symlink_to(outside, target_is_directory=True)

    with pytest.raises(ScanError, match="escapes project root"):
        scan_project("demo", _project(root, include=["**/*"]), _defaults())


def test_excluded_symlinked_directory_is_silent(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py")
    cache = root / ".venv" / "lib64"
    cache.parent.mkdir(parents=True)
    cache.symlink_to(root / "src", target_is_directory=True)
    defaults = Defaults(exclude=["**/.venv/**"])

    result = scan_project("demo", _project(root, include=["**/*"]), defaults)

    assert result.skipped_symlinks == ()


def _defaults() -> Defaults:
    return Defaults(
        exclude=["**/node_modules/**", "**/__pycache__/**", "**/*.log"],
        secret_patterns=["**/.env"],
    )


def _project(
    root: Path, *, include: list[str] | None = None, extra: list[str] | None = None
) -> Project:
    return Project(
        path=str(root),
        include=include or ["src/**", "docs/**", "data/raw/**", ".git"],
        exclude_extra=extra or ["data/tmp/**"],
        targets=["disk"],
    )


def test_hard_directories_fold_only_on_case_insensitive_filesystems(tmp_path: Path) -> None:
    root = tmp_path / "demo"
    _touch(root, "src/main.py", b"ok")
    _touch(root, "Node_Modules/pkg/index.js", b"js")
    _touch(root, "node_modules/pkg/index.js", b"js2")

    result = scan_project("demo", _project(root, include=["**/*"]), _defaults())
    paths = [item.path for item in result.files]

    # ext4: Node_Modules is a different directory and must not disappear.
    assert "Node_Modules/pkg/index.js" in paths
    assert "node_modules/pkg/index.js" not in paths


def test_hard_directories_fold_on_case_insensitive_filesystems(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("cryo_box.scan._is_case_insensitive", lambda root: True)
    root = tmp_path / "demo"
    _touch(root, "src/main.py", b"ok")
    _touch(root, "Node_Modules/pkg/index.js", b"js")

    result = scan_project("demo", _project(root, include=["**/*"]), _defaults())

    assert "Node_Modules/pkg/index.js" not in [item.path for item in result.files]


def test_scan_selects_include_and_applies_excludes(tmp_path: Path) -> None:
    root = tmp_path / "demo"
    _touch(root, "src/main.py", b"print('x')\n")
    _touch(root, "src/nested/util.py", b"util\n")
    _touch(root, "docs/guide.md", b"# guide\n")
    _touch(root, "data/raw/blob.bin", b"0123456789")
    _touch(root, "data/tmp/scratch.txt", b"scratch")
    _touch(root, "node_modules/pkg/index.js", b"js")
    _touch(root, "src/__pycache__/x.pyc", b"pyc")
    _touch(root, "debug.log", b"log")

    project = _project(root, include=["src/**", "docs/**", "data/**", ".git"])
    result = scan_project("demo", project, _defaults())

    assert [item.path for item in result.files] == [
        "data/raw/blob.bin",
        "docs/guide.md",
        "src/main.py",
        "src/nested/util.py",
    ]
    assert result.total_files == 4
    assert result.total_bytes == sum(
        len(item) for item in (b"0123456789", b"# guide\n", b"print('x')\n", b"util\n")
    )
    assert result.git_requested is True
    assert result.mode == "single"
    stats = {item.pattern: item for item in result.excluded}
    assert stats["data/tmp/**"].files == 1
    assert stats["data/tmp/**"].bytes == len(b"scratch")
    assert result.not_included_files >= 1
    # Hard-list directories are pruned before walking (F-21): their bytes do not
    # appear in per-pattern statistics, but they never enter the snapshot.
    assert all("__pycache__" not in item.path for item in result.files)


def test_hard_list_can_be_reincluded_by_negation(tmp_path: Path) -> None:
    root = tmp_path / "demo"
    _touch(root, "keep.txt", b"keep")
    _touch(root, "x.log", b"log")
    _touch(root, "node_modules/a.js", b"js")
    project = _project(root, include=["**"], extra=["!x.log"])

    result = scan_project("demo", project, _defaults())

    assert [item.path for item in result.files] == ["keep.txt", "x.log"]
    stats = {item.pattern: item for item in result.excluded}
    assert stats["**/node_modules/**"].files == 1


def test_scan_missing_root_raises(tmp_path: Path) -> None:
    with pytest.raises(ScanError, match="not accessible"):
        scan_project("demo", _project(tmp_path / "absent"), _defaults())


def test_write_scan_is_valid_json(tmp_path: Path) -> None:
    root = tmp_path / "demo"
    _touch(root, "src/a.py", b"a")
    result = scan_project("demo", _project(root), _defaults())
    destination = tmp_path / "scan.json"

    write_scan(result, destination)

    data = json.loads(destination.read_text(encoding="utf-8"))
    assert data["project"] == "demo"
    assert data["totals"] == {"files": 1, "bytes": 1}
    assert data["files"][0]["path"] == "src/a.py"
    assert "excluded" in data
    assert "top_dirs" in data
    assert "excluded by pattern" in format_explain(result)


def test_glob_semantics() -> None:
    assert matches("src/a.py", "src/**")
    assert matches("src/nested/a.py", "src/**")
    assert not matches("srcx/a.py", "src/**")
    assert matches("a.log", "**/*.log")
    assert matches("x/a.log", "**/*.log")
    assert matches("data/tmp/x", "data/tmp/**")
    assert matches("anything/here", "**")
    assert not matches("src/a.py", "*.py")


def test_invalid_glob_pattern_is_a_scan_error() -> None:
    with pytest.raises(ScanError, match="invalid glob pattern"):
        matches("x", "[z-a]")


def _registry_yaml(root: Path) -> dict[str, object]:
    return {
        "version": 1,
        "defaults": {"exclude": ["**/*.log"], "secret_patterns": ["**/.env"]},
        "targets": {"disk": {"type": "local", "path": str(root / "backup")}},
        "projects": {
            "demo": {
                "path": str(root),
                "include": ["src/**"],
                "targets": ["disk"],
            }
        },
    }


def test_cli_scan_writes_output_and_explains(tmp_path: Path) -> None:
    root = tmp_path / "demo"
    _touch(root, "src/a.py", b"a")
    _touch(root, "src/b.log", b"log")
    config = tmp_path / "registry.yaml"
    config.write_text(yaml.safe_dump(_registry_yaml(root)), encoding="utf-8")
    output = tmp_path / "scan.json"

    result = runner.invoke(
        app,
        ["scan", "demo", "--config", str(config), "--output", str(output), "--explain"],
    )

    assert result.exit_code == 0, result.output
    assert output.is_file()
    assert "demo: 1 file(s)" in result.output
    assert "excluded by pattern" in result.output


def test_cli_scan_unknown_project_exits_two(tmp_path: Path) -> None:
    root = tmp_path / "demo"
    root.mkdir()
    _touch(root, "src/a.py")
    config = tmp_path / "registry.yaml"
    config.write_text(yaml.safe_dump(_registry_yaml(root)), encoding="utf-8")

    result = runner.invoke(app, ["scan", "nope", "--config", str(config)])

    assert result.exit_code == 2
    assert "unknown project" in result.output


def test_load_registry_example_still_valid() -> None:
    example = Path(__file__).resolve().parents[1] / "registry.example.yaml"
    registry = load_registry(example)
    assert "example-app" in registry.projects


def test_registry_yaml_is_hard_excluded_even_with_wildcard(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py")
    _touch(root, "registry.yaml")

    result = scan_project("demo", _project(root, include=["**/*"]), _defaults())

    paths = [item.path for item in result.files]
    assert paths == ["src/main.py"]


def test_registry_yaml_can_be_reincluded_by_explicit_negation(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py")
    _touch(root, "registry.yaml")

    project = _project(root, include=["**/*"])
    project.exclude_extra = ["!**/registry.yaml"]
    result = scan_project("demo", project, _defaults())

    paths = sorted(item.path for item in result.files)
    assert paths == ["registry.yaml", "src/main.py"]


def test_registry_variants_and_case_are_hard_excluded(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py")
    for name in (
        "registry.yaml",
        "Registry.yaml",
        "REGISTRY.YAML",
        "registry.yml",
        "registry.yaml.bak",
        "registry.yaml~",
        "sub/Registry.yaml",
    ):
        _touch(root, name)

    result = scan_project("demo", _project(root, include=["**"]), _defaults())

    assert [item.path for item in result.files] == ["src/main.py"]


def test_editor_and_patch_backups_are_hard_excluded(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py")
    for name in ("src/main.py~", "src/main.py.orig", "src/main.py.rej"):
        _touch(root, name)

    result = scan_project("demo", _project(root, include=["**"]), _defaults())

    assert [item.path for item in result.files] == ["src/main.py"]
