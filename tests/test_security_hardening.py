"""Security hardening: bundle verification, LATEST anchor, outbox retention, worker retry."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal

import pytest

from cryo_box.archive import find_seven_zip
from cryo_box.paths import Paths
from cryo_box.queue import QueueStore
from cryo_box.registry import Defaults, LocalTarget, Project
from cryo_box.restore import RestoreError, restore_project
from cryo_box.run import RunResult, run_project
from cryo_box.secrets import DEFAULT_SECRET_PATTERNS, SecretFoundError
from cryo_box.worker import run_one

SEVEN_ZIP = find_seven_zip() if shutil.which("7zz") or shutil.which("7z") else None
pytestmark = pytest.mark.skipif(SEVEN_ZIP is None, reason="7z/7zz is not installed")

PASSWORD = "test-passphrase-not-real"
MOMENT = datetime(2026, 11, 6, 12, 0, 0, tzinfo=UTC)


class FixedClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


def _defaults() -> Defaults:
    return Defaults(secret_patterns=list(DEFAULT_SECRET_PATTERNS))


def _touch(root: Path, relative: str, payload: bytes = b"x") -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)


def _targets(disk: Path) -> dict[str, LocalTarget]:
    return {"disk": LocalTarget(type="local", path=str(disk), enabled="always")}


def _run_demo(
    tmp_path: Path,
    *,
    with_git: bool = False,
    bundle_encryption: Literal["encrypt", "plain"] = "encrypt",
) -> tuple[Path, Path, str]:
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"print('hi')\n")
    include = ["src/**", ".git"] if with_git else ["src/**"]
    if with_git:
        if shutil.which("git") is None:
            pytest.skip("git is not installed")
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        subprocess.run(
            ["git", "-C", str(root), "config", "user.email", "test@example.invalid"], check=True
        )
        subprocess.run(["git", "-C", str(root), "config", "user.name", "test"], check=True)
        subprocess.run(["git", "-C", str(root), "add", "."], check=True)
        subprocess.run(["git", "-C", str(root), "commit", "-qm", "init"], check=True)
    disk = tmp_path / "disk"
    disk.mkdir()
    defaults = Defaults(
        secret_patterns=list(DEFAULT_SECRET_PATTERNS),
        bundle_encryption=bundle_encryption,
    )
    result = run_project(
        "demo",
        Project(path=str(root), include=include, targets=["disk"]),
        defaults,
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets=_targets(disk),
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )
    assert result.status == "green"
    snapshot = result.snapshot
    assert snapshot is not None
    return root, disk / "demo", snapshot


def test_restore_rejects_bundle_that_does_not_match_sidecar(tmp_path: Path) -> None:
    root, snapshot_dir, _ = _run_demo(tmp_path, with_git=True)
    bundles = list(snapshot_dir.glob("repo_*.bundle.7z"))
    assert len(bundles) == 1
    assert bundles[0].with_name(bundles[0].name + ".sha256").is_file()

    bundles[0].write_bytes(bundles[0].read_bytes() + b"tampered")

    with pytest.raises(RestoreError, match="sha256 mismatch: repo_"):
        restore_project(
            "demo",
            Project(path=str(root), include=["src/**", ".git"], targets=["disk"]),
            _targets(tmp_path / "disk"),
            destination=tmp_path / "restore",
            passphrase=PASSWORD,
            seven_zip=SEVEN_ZIP,
        )


def test_restore_still_works_for_legacy_bundle_without_sidecar(tmp_path: Path) -> None:
    """Pre-sidecar legacy snapshots: `git clone` still checks the plain bundle."""
    root, snapshot_dir, _ = _run_demo(tmp_path, with_git=True, bundle_encryption="plain")
    bundle = next(iter(snapshot_dir.glob("repo_*.bundle")))
    bundle.with_name(bundle.name + ".sha256").unlink()

    restored = restore_project(
        "demo",
        Project(path=str(root), include=["src/**", ".git"], targets=["disk"]),
        _targets(tmp_path / "disk"),
        destination=tmp_path / "restore",
        passphrase=PASSWORD,
        seven_zip=SEVEN_ZIP,
    )

    assert restored.bundle == "cloned"
    assert (restored.tree / "src" / "main.py").is_file()


def test_restore_rejects_sidecar_conflicting_with_latest(tmp_path: Path) -> None:
    root, snapshot_dir, snapshot = _run_demo(tmp_path)
    latest_path = snapshot_dir / "LATEST.json"
    latest = json.loads(latest_path.read_text(encoding="utf-8"))
    archive = snapshot_dir / f"{snapshot}.7z"
    sidecar = snapshot_dir / f"{snapshot}.7z.sha256"
    original = archive.read_bytes()
    assert hashlib.sha256(original).hexdigest() == latest["sha256"]

    # Archive and sidecar replaced consistently: the LATEST anchor must still abort.
    tampered = original + b"extra"
    archive.write_bytes(tampered)
    digest = hashlib.sha256(tampered).hexdigest()
    sidecar.write_text(f"{digest}  {archive.name}\n", encoding="utf-8")

    with pytest.raises(RestoreError, match=r"does not match the recorded sha256"):
        restore_project(
            "demo",
            Project(path=str(root), include=["src/**"], targets=["disk"]),
            _targets(tmp_path / "disk"),
            destination=tmp_path / "restore",
            passphrase=PASSWORD,
            seven_zip=SEVEN_ZIP,
        )


def test_failed_run_keeps_undelivered_outbox(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"print('hi')\n")
    paths = Paths(tmp_path / "cache")
    project = Project(path=str(root), include=["src/**"], targets=["disk"])
    absent = tmp_path / "absent"
    unreachable = {"disk": LocalTarget(type="local", path=str(absent), enabled="always")}

    first = run_project(
        "demo",
        project,
        _defaults(),
        paths,
        passphrase=PASSWORD,
        targets=unreachable,
        clock=FixedClock(MOMENT),
        seven_zip=SEVEN_ZIP,
    )
    assert first.status == "red"
    outbox = paths.outbox_dir("demo")
    assert (outbox / "manifest.json").is_file()

    # The next run fails before it can resend: the pending snapshot must survive.
    _touch(root, "src/.env", b"API_SECRET=abc\n")
    with pytest.raises(SecretFoundError):
        run_project(
            "demo",
            project,
            _defaults(),
            paths,
            passphrase=PASSWORD,
            targets=unreachable,
            clock=FixedClock(MOMENT + timedelta(minutes=1)),
            seven_zip=SEVEN_ZIP,
        )

    assert (outbox / "manifest.json").is_file()
    assert list(outbox.glob("*.7z"))


def test_worker_requeues_a_skipped_run(tmp_path: Path) -> None:
    queue = QueueStore(tmp_path / "state")
    queue.enqueue("demo")

    def busy_runner(project: str) -> RunResult:
        return RunResult(
            project=project,
            status="skip",
            snapshot=None,
            tree_hash=None,
            archives=(),
            manifest_path=None,
            message="project is busy",
        )

    outcome = run_one(
        queue,
        worker="test",
        projects={"demo": Project(path=str(tmp_path), include=["src/**"], targets=["disk"])},
        defaults=_defaults(),
        targets={},
        paths=Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        runner=busy_runner,
    )

    assert outcome is not None
    assert outcome.error is not None and "skipped run" in outcome.error
    counts = queue.counts()
    assert counts["queued"] == 1
    assert counts["ok"] == 0
    assert counts["dead"] == 0


def _covers(denied: set[str], pattern: str) -> bool:
    """A deny entry covers an engine pattern if it is the same or a parent glob."""
    stem = pattern
    for _ in range(8):
        if stem in denied:
            return True
        if not stem.endswith("/**") and "/" not in stem:
            break
        parent = stem.rsplit("/", 1)[0]
        if parent.endswith("/**"):
            parent = parent[: -len("/**")]
        if not parent or parent == stem:
            break
        stem = f"{parent}/**"
    return False


def test_agent_read_permissions_cover_engine_secret_patterns() -> None:
    opencode = Path(__file__).resolve().parents[1] / "opencode.json"
    if not opencode.is_file():
        pytest.skip("opencode.json is private-only and not part of the public export")
    config = json.loads(opencode.read_text())
    denied = {key for key, value in config["permission"]["read"].items() if value == "deny"}

    uncovered = [pattern for pattern in DEFAULT_SECRET_PATTERNS if not _covers(denied, pattern)]
    assert uncovered == [], f"opencode.json must deny reading {uncovered}"
    assert {"registry.yaml", "**/registry.y*ml*", "**/*.7z", "**/*.bundle"} <= denied
