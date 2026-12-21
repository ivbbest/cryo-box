"""Transport tests: local disk, WebDAV mock and outbox resend."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from cryo_box.archive import find_seven_zip
from cryo_box.paths import Paths
from cryo_box.registry import Defaults, LocalTarget, Project, S3Target, WebdavTarget
from cryo_box.run import run_project
from cryo_box.transport import TargetStore, TransportError, target_environment

SEVEN_ZIP = find_seven_zip() if (shutil.which("7zz") or shutil.which("7z")) else None
pytestmark = pytest.mark.skipif(SEVEN_ZIP is None, reason="7z/7zz is not installed")
PASSWORD = "test-passphrase-not-real"


class FixedClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


def _touch(root: Path, relative: str, payload: bytes = b"x") -> None:
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)


def _project(root: Path, target_names: list[str]) -> Project:
    return Project(path=str(root), include=["src/**"], targets=target_names)


def _local(path: Path, enabled: str = "always") -> LocalTarget:
    return LocalTarget(type="local", path=str(path), enabled=enabled)


def test_local_target_publishes_and_writes_metadata(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"hi\n")
    disk = tmp_path / "disk"
    disk.mkdir()
    targets = {"disk": _local(disk)}
    assert SEVEN_ZIP is not None

    result = run_project(
        "demo",
        _project(root, ["disk"]),
        Defaults(),
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)),
        seven_zip=SEVEN_ZIP,
    )

    assert result.status == "green"
    assert result.targets[0].status == "ok"
    snapshot_dir = disk / "demo"
    archive = snapshot_dir / f"{result.snapshot}.7z"
    assert archive.is_file()
    assert archive.with_name(archive.name + ".sha256").is_file()
    index = (snapshot_dir / "INDEX.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(index) == 1
    assert json.loads(index[0])["target"] == "disk"
    latest = json.loads((snapshot_dir / "LATEST.json").read_text(encoding="utf-8"))
    assert latest["snapshot"] == result.snapshot
    assert latest["targets"] == ["disk"]
    assert (snapshot_dir / "RESTORE.md").is_file()
    assert not Paths(tmp_path / "cache").outbox_dir("demo").exists()


def test_disk_auto_without_disk_is_skip(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py")
    targets = {"disk": _local(tmp_path / "missing", enabled="auto")}
    assert SEVEN_ZIP is not None

    result = run_project(
        "demo",
        _project(root, ["disk"]),
        Defaults(),
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)),
        seven_zip=SEVEN_ZIP,
    )

    assert result.status == "skip"
    assert result.targets[0].status == "skip"
    assert not (tmp_path / "missing").exists()
    outbox = Paths(tmp_path / "cache").outbox_dir("demo")
    # A skipped target is not a delivery: the snapshot stays in outbox so a
    # later run can resend it instead of reporting `unchanged` forever (F-02).
    assert (outbox / "manifest.json").is_file()
    assert list(outbox.glob("*.7z"))


def test_failed_target_keeps_outbox_and_resends(tmp_path: Path) -> None:
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"hi\n")
    good = tmp_path / "good"
    good.mkdir()
    bad = tmp_path / "bad"
    bad.mkdir()
    moment = datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)
    cache = Paths(tmp_path / "cache")
    targets = {"good": _local(good), "bad": _local(bad / "nested")}
    assert SEVEN_ZIP is not None

    first = run_project(
        "demo",
        _project(root, ["good", "bad"]),
        Defaults(),
        cache,
        passphrase=PASSWORD,
        targets=targets,
        clock=FixedClock(moment),
        seven_zip=SEVEN_ZIP,
    )

    assert first.status == "yellow"
    assert {item.target: item.status for item in first.targets} == {
        "good": "ok",
        "bad": "fail",
    }
    assert (cache.outbox_dir("demo") / "manifest.json").is_file()

    repaired = {"good": _local(good), "bad": _local(bad)}
    second = run_project(
        "demo",
        _project(root, ["good", "bad"]),
        Defaults(),
        cache,
        passphrase=PASSWORD,
        targets=repaired,
        clock=FixedClock(moment + timedelta(minutes=1)),
        seven_zip=SEVEN_ZIP,
    )

    assert second.status == "green"
    assert second.message == "outbox resent"
    assert not cache.outbox_dir("demo").exists()
    assert (bad / "demo" / "LATEST.json").is_file()


@pytest.fixture
def webdav_server(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    if not shutil.which("rclone"):
        pytest.skip("rclone is not installed")
    data = tmp_path / "webdav-data"
    data.mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen(
        [
            shutil.which("rclone") or "rclone",
            "serve",
            "webdav",
            str(data),
            "--addr",
            f"127.0.0.1:{port}",
            "--user",
            "test",
            "--pass",
            "test",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.1)
    else:
        process.terminate()
        pytest.skip("webdav server did not start")
    try:
        yield f"http://127.0.0.1:{port}/", data
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_webdav_upload_and_metadata(tmp_path: Path, webdav_server: tuple[str, Path]) -> None:
    url, data = webdav_server
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"webdav\n")
    environ = dict(os.environ)
    environ["WEBDAV_PASS"] = "test"
    target = WebdavTarget(
        type="webdav",
        url=url,
        user="test",
        password_env="WEBDAV_PASS",
        root="/backup",
    )
    assert SEVEN_ZIP is not None

    result = run_project(
        "demo",
        _project(root, ["mail"]),
        Defaults(),
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets={"mail": target},
        environ=environ,
        clock=FixedClock(datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)),
        seven_zip=SEVEN_ZIP,
    )

    assert result.status == "green", result.targets
    snapshot_dir = data / "backup" / "demo"
    assert (snapshot_dir / f"{result.snapshot}.7z").is_file()
    assert (snapshot_dir / "INDEX.jsonl").is_file()
    assert (snapshot_dir / "LATEST.json").is_file()
    assert (snapshot_dir / "RESTORE.md").is_file()


@pytest.fixture
def s3_server(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    if not shutil.which("rclone"):
        pytest.skip("rclone is not installed")
    data = tmp_path / "s3-data"
    data.mkdir()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    process = subprocess.Popen(
        [
            shutil.which("rclone") or "rclone",
            "serve",
            "s3",
            str(data),
            "--addr",
            f"127.0.0.1:{port}",
            "--auth-key",
            "ACCESS,SECRET",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.1)
    else:
        process.terminate()
        pytest.skip("s3 server did not start")
    try:
        yield f"http://127.0.0.1:{port}", data
    finally:
        process.terminate()
        process.wait(timeout=10)


def test_remote_read_error_is_not_treated_as_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = S3Target(
        type="s3",
        provider="Other",
        endpoint="http://127.0.0.1:1",
        region="us-east-1",
        bucket="b",
        upload_key_env="S3_RW_KEY",
        prune_key_env="S3_ADMIN_KEY",
        root="r",
    )
    store = TargetStore(
        "s3",
        target,
        "demo",
        environ={"S3_RW_KEY": "key", "S3_RW_SECRET": "secret"},
        rclone="/bin/true",
    )

    def fake(rclone: str, args: object, *, env: object, timeout: float = 0) -> object:
        return subprocess.CompletedProcess([], 1, "", "503 transient backend error")

    monkeypatch.setattr("cryo_box.transport._run_rclone", fake)
    with pytest.raises(TransportError, match="transient"):
        store.read_text("INDEX.jsonl")


def test_remote_read_missing_file_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = S3Target(
        type="s3",
        provider="Other",
        endpoint="http://127.0.0.1:1",
        region="us-east-1",
        bucket="b",
        upload_key_env="S3_RW_KEY",
        prune_key_env="S3_ADMIN_KEY",
        root="r",
    )
    store = TargetStore(
        "s3",
        target,
        "demo",
        environ={"S3_RW_KEY": "key", "S3_RW_SECRET": "secret"},
        rclone="/bin/true",
    )

    def fake(rclone: str, args: object, *, env: object, timeout: float = 0) -> object:
        return subprocess.CompletedProcess([], 4, "", "file not found")

    monkeypatch.setattr("cryo_box.transport._run_rclone", fake)
    assert store.read_text("INDEX.jsonl") is None


def test_s3_etag_matches_md5(tmp_path: Path, s3_server: tuple[str, Path]) -> None:
    endpoint, data = s3_server
    root = tmp_path / "project"
    _touch(root, "src/main.py", b"s3\n")
    environ = dict(os.environ)
    environ["S3_RW_KEY"] = "ACCESS"
    environ["S3_RW_SECRET_ID"] = "SECRET"
    target = S3Target(
        type="s3",
        provider="Other",
        endpoint=endpoint,
        region="us-east-1",
        bucket="cryo-box",
        upload_key_env="S3_RW_KEY",
        prune_key_env="S3_RW_KEY",
        root="root",
    )
    rclone = shutil.which("rclone") or "rclone"
    # Derived secret env is S3_RW_KEY -> S3_RW_SECRET; set it via the model.
    environ["S3_RW_SECRET"] = environ.pop("S3_RW_SECRET_ID")
    client_env = target_environment("s3", target, environ, rclone=rclone)
    created = subprocess.run(
        [rclone, "--config", "/dev/null", "mkdir", "s3:cryo-box"],
        env=client_env,
        check=False,
        capture_output=True,
        text=True,
    )
    assert created.returncode == 0, created.stderr
    assert SEVEN_ZIP is not None

    result = run_project(
        "demo",
        _project(root, ["s3"]),
        Defaults(),
        Paths(tmp_path / "cache"),
        passphrase=PASSWORD,
        targets={"s3": target},
        environ=environ,
        clock=FixedClock(datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)),
        seven_zip=SEVEN_ZIP,
    )

    assert result.status == "green", result.targets
    archive = data / "cryo-box" / "root" / "demo" / f"{result.snapshot}.7z"
    assert archive.is_file()
    remote = f"s3:cryo-box/root/demo/{archive.name}"
    listing = subprocess.run(
        [rclone, "--config", "/dev/null", "lsjson", "--hash", remote],
        env=client_env,
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(listing.stdout)
    if isinstance(payload, list):
        payload = payload[0]
    assert payload["Hashes"]["md5"].lower() == hashlib.md5(archive.read_bytes()).hexdigest()


def test_s3_resolves_endpoint_and_region_from_env() -> None:
    target = S3Target(
        type="s3",
        provider="Other",
        endpoint_env="S3_ENDPOINT",
        region_env="S3_REGION",
        bucket="b",
        upload_key_env="K",
        prune_key_env="K",
        root="r",
    )
    env = target_environment(
        "s3",
        target,
        {"K": "key", "K_SECRET": "s", "S3_ENDPOINT": "https://e", "S3_REGION": "ru-1"},
        rclone="/bin/true",
    )
    assert env["RCLONE_CONFIG_S3_ENDPOINT"] == "https://e"
    assert env["RCLONE_CONFIG_S3_REGION"] == "ru-1"


def test_s3_missing_coordinate_env_is_a_transport_error() -> None:
    target = S3Target(
        type="s3",
        endpoint_env="S3_ENDPOINT",
        region_env="S3_REGION",
        bucket="b",
        upload_key_env="K",
        prune_key_env="K",
        root="r",
    )
    with pytest.raises(TransportError, match="S3_ENDPOINT"):
        target_environment(
            "s3",
            target,
            {"K": "key", "K_SECRET": "s", "S3_REGION": "ru-1"},
            rclone="/bin/true",
        )


def test_webdav_missing_user_env_is_a_transport_error() -> None:
    target = WebdavTarget(
        type="webdav",
        url="https://x/",
        user_env="MAIL_USER",
        password_env="PW",
        root="/r",
    )
    with pytest.raises(TransportError, match="MAIL_USER"):
        target_environment("mail", target, {"PW": "p"}, rclone="/bin/true")


def test_target_environment_drops_unrelated_secrets() -> None:
    target = S3Target(
        type="s3",
        endpoint="https://e",
        region="ru-1",
        bucket="b",
        upload_key_env="K",
        prune_key_env="K",
        root="r",
    )
    env = target_environment(
        "s3",
        target,
        {
            "K": "key",
            "K_SECRET": "s",
            "ARCHIVE_PASSPHRASE": "must-not-leak",
            "S3_ADMIN_KEY": "must-not-leak",
            "TG_BOT_TOKEN": "must-not-leak",
        },
        rclone="/bin/true",
    )
    assert env["RCLONE_CONFIG_S3_ACCESS_KEY_ID"] == "key"
    assert env["RCLONE_CONFIG_S3_SECRET_ACCESS_KEY"] == "s"
    assert "ARCHIVE_PASSPHRASE" not in env
    assert "S3_ADMIN_KEY" not in env
    assert "TG_BOT_TOKEN" not in env
