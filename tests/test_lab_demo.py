"""The public lab demo must stay runnable and wired to a real project."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "lab" / "demo-project"
CHECK_CMD = "python3 -m unittest discover -s tests -q"


def _load_export():
    spec = importlib.util.spec_from_file_location(
        "export_public", ROOT / "scripts" / "export_public.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["export_public"] = module
    spec.loader.exec_module(module)
    return module


def test_demo_project_suite_passes() -> None:
    """The drill runs this command on the restored tree; it has to pass here too."""
    result = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-q"],
        cwd=DEMO,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-2000:]


def test_demo_app_is_wired_into_the_lab_registry() -> None:
    registry = yaml.safe_load((ROOT / "lab" / "registry.lab.yaml").read_text(encoding="utf-8"))
    project = registry["projects"]["demo-app"]

    assert (ROOT / project["path"]).resolve() == DEMO.resolve()
    assert project["targets"] == ["s3"]
    assert project["check_cmd"] == CHECK_CMD
    assert "src/**" in project["include"]
    assert "tests/**" in project["include"]


def test_demo_project_reaches_the_public_export() -> None:
    """A demo that never leaves the private tree is not a public demo."""
    script = ROOT / "scripts" / "export_public.py"
    if not script.is_file():
        # The allowlist script is private tooling; in the exported tree the
        # demo either arrived or it did not.
        assert (DEMO / "src" / "focus.py").is_file()
        assert (ROOT / "scripts" / "lab-demo.sh").is_file()
        return

    export = _load_export()
    published = set(export.source_files())

    for rel in (
        "lab/demo-project/README.md",
        "lab/demo-project/AGENTS.md",
        "lab/demo-project/src/focus.py",
        "lab/demo-project/tests/test_focus.py",
        "lab/demo-project/tasks.txt",
        "scripts/lab-demo.sh",
    ):
        assert rel in published, rel
