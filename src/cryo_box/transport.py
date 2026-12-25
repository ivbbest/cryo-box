"""rclone/local transport: upload, verify and metadata publication."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from cryo_box.clock import Clock, iso_utc, utc_now
from cryo_box.manifest import FileHashes, hash_file, write_private
from cryo_box.redact import redact
from cryo_box.registry import LocalTarget, S3Target, Target, WebdavTarget


class TransportError(Exception):
    """Transport configuration or command failure."""


@dataclass(frozen=True)
class TargetResult:
    """Outcome for one target."""

    target: str
    status: str
    detail: str
    verified_at: str | None = None
    bytes: int | None = None
    etag: str | None = None
    remote: str | None = None


_MULTIPART_ETAG = re.compile(r"^[0-9a-f]{32}-\d+$", re.IGNORECASE)


def _env_name(name: str, suffix: str) -> str:
    return f"RCLONE_CONFIG_{name.upper().replace('-', '_')}_{suffix}"


def _secret_env(key_env: str) -> str:
    if key_env.endswith("_KEY"):
        return key_env[:-4] + "_SECRET"
    return key_env + "_SECRET"


_SAFE_ENV_KEYS = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
)


def _base_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """Keep process essentials, but never unrelated credentials."""
    return {key: value for key, value in environ.items() if key in _SAFE_ENV_KEYS}


def _resolve_str(
    target_name: str, literal: str, env_name: str | None, env: Mapping[str, str]
) -> str:
    """Return the literal registry value or the value of the named env variable."""

    if env_name is None:
        return literal
    value = env.get(env_name, "")
    if not value:
        raise TransportError(f"target {target_name}: missing environment variable: {env_name}")
    return value


def _run_age_days(run_id: str, now: datetime) -> float | None:
    """Age of a ``_trash/<run_id>`` directory, or None for foreign names."""
    try:
        moment = datetime.strptime(run_id, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None
    return (now - moment).total_seconds() / 86400


def obscure_password(
    rclone: str,
    password: str,
    *,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Obscure a WebDAV password via stdin, never via argv."""
    result = subprocess.run(
        [rclone, "obscure", "-"],
        input=password + "\n",
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
        env=dict(environ) if environ is not None else None,
    )
    if result.returncode != 0:
        raise TransportError(f"rclone obscure failed: {redact(result.stderr.strip())}")
    return result.stdout.strip()


def target_environment(
    name: str,
    target: Target,
    environ: Mapping[str, str] | None = None,
    *,
    rclone: str | None = None,
    purpose: Literal["upload", "prune", "read"] = "upload",
) -> dict[str, str]:
    """Build a per-target rclone environment without writing a config file."""
    source = dict(os.environ if environ is None else environ)
    env = _base_environment(source)
    executable = rclone or shutil.which("rclone")
    if not executable:
        raise TransportError("rclone not found")

    if isinstance(target, WebdavTarget):
        password = source.get(target.password_env)
        if not password:
            raise TransportError(f"missing environment variable: {target.password_env}")
        env[_env_name(name, "TYPE")] = "webdav"
        env[_env_name(name, "URL")] = _resolve_str(name, target.url, target.url_env, source)
        env[_env_name(name, "VENDOR")] = "other"
        env[_env_name(name, "USER")] = _resolve_str(name, target.user, target.user_env, source)
        env[_env_name(name, "PASS")] = obscure_password(executable, password, environ=env)
    elif isinstance(target, S3Target):
        key_env = target.prune_key_env if purpose == "prune" else target.upload_key_env
        key_id = source.get(key_env)
        secret = source.get(_secret_env(key_env))
        if not key_id or not secret:
            raise TransportError(
                f"missing environment variables: {key_env}, {_secret_env(key_env)}"
            )
        env[_env_name(name, "TYPE")] = "s3"
        env[_env_name(name, "PROVIDER")] = target.provider or "Other"
        env[_env_name(name, "ENDPOINT")] = _resolve_str(
            name, target.endpoint, target.endpoint_env, source
        )
        env[_env_name(name, "REGION")] = _resolve_str(
            name, target.region, target.region_env, source
        )
        env[_env_name(name, "ACCESS_KEY_ID")] = key_id
        env[_env_name(name, "SECRET_ACCESS_KEY")] = secret
        env[_env_name(name, "FORCE_PATH_STYLE")] = "true"
    else:
        raise TransportError(f"target {name} is local; no rclone environment")
    return env


def _run_rclone(
    rclone: str,
    args: Iterable[str],
    *,
    env: Mapping[str, str],
    timeout: float = 1200.0,
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            [rclone, "--config", "/dev/null", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=dict(env),
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TransportError(str(exc)) from exc


def about_target(
    name: str,
    target: Target,
    *,
    environ: Mapping[str, str] | None = None,
    rclone: str | None = None,
) -> TargetResult:
    """Check target reachability and quota when the backend supports it."""
    if isinstance(target, LocalTarget):
        path = Path(target.path).expanduser()
        if path.is_dir():
            return TargetResult(name, "ok", f"local: {path}")
        return TargetResult(name, "skip", f"local path missing: {path}")

    executable = rclone or shutil.which("rclone")
    if not executable:
        return TargetResult(name, "fail", "rclone not found")
    try:
        env = target_environment(name, target, environ, rclone=executable)
    except TransportError as exc:
        return TargetResult(name, "fail", str(exc))
    result = _run_rclone(executable, ["about", f"{name}:"], env=env)
    if result.returncode != 0:
        return TargetResult(name, "fail", redact(result.stderr.strip()))
    return TargetResult(name, "ok", result.stdout.strip() or "about: ok")


def _looks_missing(returncode: int, stderr: str) -> bool:
    """rclone uses 3/4 for missing directories/files; some backends differ."""
    if returncode in {3, 4}:
        return True
    text = stderr.lower()
    return any(
        marker in text
        for marker in ("not found", "doesn't exist", "does not exist", "no such file")
    )


class TargetStore:
    """One target: local directory or rclone remote."""

    def __init__(
        self,
        name: str,
        target: Target,
        project: str,
        *,
        environ: Mapping[str, str] | None = None,
        rclone: str | None = None,
        clock: Clock | None = None,
        purpose: Literal["upload", "prune", "read"] = "upload",
    ) -> None:
        self.name = name
        self.target = target
        self.project = project
        self.clock = clock
        self.purpose = purpose
        self.rclone = rclone or shutil.which("rclone")
        self.env = dict(os.environ if environ is None else environ)
        self.local_root: Path | None = None
        self.remote_root: str | None = None

        if isinstance(target, LocalTarget):
            self.local_root = Path(target.path).expanduser() / project
        else:
            if not self.rclone:
                raise TransportError("rclone not found")
            self.env = target_environment(
                name, target, self.env, rclone=self.rclone, purpose=purpose
            )
            if isinstance(target, WebdavTarget):
                root = target.root.strip("/")
                self.remote_root = f"{name}:{root + '/' if root else ''}{project}"
            else:
                root = target.root.strip("/")
                bucket = target.bucket.strip("/")
                prefix = f"{bucket}/" if bucket else ""
                self.remote_root = f"{name}:{prefix}{root + '/' if root else ''}{project}"

    @property
    def enabled(self) -> bool:
        if not isinstance(self.target, LocalTarget):
            return True
        if self.target.enabled == "never":
            return False
        if self.target.enabled == "always":
            return True
        assert self.local_root is not None
        return self.local_root.parent.is_dir()

    def _remote(self, filename: str) -> str:
        assert self.remote_root is not None
        return f"{self.remote_root}/{filename}"

    def _local(self, filename: str) -> Path:
        assert self.local_root is not None
        return self.local_root / filename

    def write_text(self, filename: str, payload: str) -> None:
        if self.local_root is not None:
            destination = self._local(filename)
            destination.parent.mkdir(parents=True, exist_ok=True)
            write_private(destination, payload)
            return
        assert self.rclone is not None
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", delete=False, suffix=".tmp"
        ) as handle:
            handle.write(payload)
            handle.flush()
            temporary = Path(handle.name)
        try:
            result = _run_rclone(
                self.rclone,
                ["copyto", "--ignore-times", str(temporary), self._remote(filename)],
                env=self.env,
            )
        finally:
            temporary.unlink(missing_ok=True)
        if result.returncode != 0:
            raise TransportError(f"rclone copyto failed: {redact(result.stderr.strip())}")

    def read_text(self, filename: str) -> str | None:
        if self.local_root is not None:
            path = self._local(filename)
            try:
                return path.read_text(encoding="utf-8") if path.is_file() else None
            except OSError as exc:
                raise TransportError(f"cannot read {filename}: {exc}") from exc
        assert self.rclone is not None
        result = _run_rclone(self.rclone, ["cat", self._remote(filename)], env=self.env)
        if result.returncode == 0:
            return result.stdout
        if _looks_missing(result.returncode, result.stderr):
            return None
        detail = redact(result.stderr.strip()) or f"exit {result.returncode}"
        raise TransportError(f"cannot read {filename}: {detail}")

    def publish_files(
        self,
        files: Mapping[str, FileHashes],
        *,
        verify_download_bytes: int = 0,
    ) -> TargetResult:
        """Upload files and verify each one; returns fail instead of raising.

        Above ``verify_download_bytes`` (0 disables) a remote object is proved
        with ``rclone check --download``. Multipart S3 ETags are not the MD5 of
        the whole object, so the normal check would only compare sizes.
        """
        if not isinstance(self.target, LocalTarget) and not self.enabled:
            return TargetResult(self.name, "skip", "target disabled", remote=self.remote_root)
        if isinstance(self.target, LocalTarget):
            assert self.local_root is not None
            if self.target.enabled == "never" or not self.enabled:
                return TargetResult(
                    self.name, "skip", f"disk not available: {self.local_root.parent}"
                )
            if self.target.enabled == "always" and not self.local_root.parent.is_dir():
                return TargetResult(
                    self.name, "fail", f"disk not mounted: {self.local_root.parent}"
                )
            self.local_root.mkdir(parents=True, exist_ok=True)
        else:
            assert self.rclone is not None

        for filename in files:
            source = Path(filename)
            if isinstance(self.target, LocalTarget):
                shutil.copy2(source, self._local(source.name))
            else:
                assert self.rclone is not None
                args = ["copyto", str(source), self._remote(source.name)]
                if isinstance(self.target, S3Target):
                    args.extend(["--s3-upload-cutoff", "5G"])
                args.extend(
                    [
                        "--ignore-times",
                        "--checksum",
                        "--retries",
                        "5",
                        "--low-level-retries",
                        "20",
                    ]
                )
                result = _run_rclone(self.rclone, args, env=self.env)
                if result.returncode != 0:
                    return TargetResult(
                        self.name,
                        "fail",
                        f"upload failed for {source.name}: {redact(result.stderr.strip())}",
                        remote=self.remote_root,
                    )

        for filename, hashes in files.items():
            source = Path(filename)
            if (
                verify_download_bytes > 0
                and hashes.size > verify_download_bytes
                and not isinstance(self.target, LocalTarget)
            ):
                assert self.rclone is not None
                proof = _run_rclone(
                    self.rclone,
                    ["check", "--download", str(source), self._remote(source.name)],
                    env=self.env,
                    timeout=3600.0,
                )
                if proof.returncode != 0:
                    return TargetResult(
                        self.name,
                        "fail",
                        f"byte check failed for {source.name}: {redact(proof.stderr.strip())}",
                        remote=self.remote_root,
                    )
            verification = self._verify_file(source.name, hashes, source_dir=source.parent)
            if verification is not None:
                return verification
        verified_at = iso_utc(utc_now(self.clock))
        return TargetResult(
            self.name,
            "ok",
            f"{len(files)} file(s) verified",
            verified_at=verified_at,
            bytes=sum(item.size for item in files.values()),
            remote=self.remote_root,
        )

    def _verify_file(
        self, filename: str, expected: FileHashes, *, source_dir: Path
    ) -> TargetResult | None:
        if self.local_root is not None:
            remote_path = self._local(filename)
            if not remote_path.is_file():
                return TargetResult(self.name, "fail", f"missing after upload: {filename}")
            actual = hash_file(remote_path)
            if actual.sha256 != expected.sha256:
                return TargetResult(self.name, "fail", f"sha256 mismatch: {filename}")
            return None

        assert self.rclone is not None
        if isinstance(self.target, S3Target):
            result = _run_rclone(
                self.rclone,
                ["lsjson", "--hash", self._remote(filename)],
                env=self.env,
            )
            if result.returncode != 0:
                return TargetResult(self.name, "fail", f"verify failed: {filename}")
            try:
                data = json.loads(result.stdout)
                if isinstance(data, list):
                    data = data[0] if data else {}
                hashes = data.get("Hashes") or {}
                md5 = hashes.get("md5") or hashes.get("MD5")
                remote_size = data.get("Size")
            except (json.JSONDecodeError, IndexError, AttributeError):
                return TargetResult(self.name, "fail", f"cannot parse ETag: {filename}")
            if md5 and _MULTIPART_ETAG.match(md5):
                # A multipart ETag is "<md5-of-parts>-<count>", not the MD5 of
                # the object; comparing it with the local MD5 fails a healthy
                # >5 GiB upload. Size is the only portable proof.
                if remote_size is not None and int(remote_size) == expected.size:
                    return None
                return TargetResult(self.name, "fail", f"multipart size mismatch: {filename}")
            if not md5:
                # rclone may not expose a hash for some backends; size remains.
                if remote_size is not None and int(remote_size) == expected.size:
                    return None
                return TargetResult(self.name, "fail", f"no ETag/MD5: {filename}")
            if md5.lower() != expected.md5.lower():
                return TargetResult(self.name, "fail", f"ETag != MD5: {filename}")
            return None

        # WebDAV: size + sidecar. The sidecar is uploaded in the same batch.
        result = _run_rclone(self.rclone, ["lsjson", self._remote(filename)], env=self.env)
        if result.returncode != 0:
            return TargetResult(self.name, "fail", f"verify failed: {filename}")
        try:
            data = json.loads(result.stdout)
            if isinstance(data, list):
                data = data[0] if data else {}
            size = int(data["Size"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError, IndexError):
            return TargetResult(self.name, "fail", f"cannot parse size: {filename}")
        if size != expected.size:
            return TargetResult(self.name, "fail", f"size mismatch: {filename}")
        if not filename.endswith(".sha256"):
            sidecar = source_dir / (filename + ".sha256")
            remote_sidecar = _run_rclone(
                self.rclone,
                ["cat", self._remote(filename + ".sha256")],
                env=self.env,
            )
            if remote_sidecar.returncode != 0:
                return TargetResult(self.name, "fail", f"sidecar missing: {sidecar.name}")
            if not sidecar.is_file() or remote_sidecar.stdout != sidecar.read_text(
                encoding="utf-8"
            ):
                return TargetResult(self.name, "fail", f"sidecar mismatch: {sidecar.name}")
        return None

    def touch_latest(self, checked_at: str, *, expected_snapshot: str | None = None) -> bool:
        """Refresh ``checked_at`` in LATEST.json without re-uploading data.

        Used by an ``unchanged`` run so freshness observers do not report a
        static project as stale. The file is re-read immediately before the
        write: if another writer changed it, or the snapshot is not the one the
        caller saw, nothing is written. Any failure is best-effort and returns
        False.
        """
        try:
            payload = self.read_text("LATEST.json")
        except (OSError, TransportError):
            return False
        if not payload:
            return False
        try:
            data = json.loads(payload)
        except json.JSONDecodeError:
            return False
        if not isinstance(data, dict):
            return False
        if expected_snapshot is not None and data.get("snapshot") != expected_snapshot:
            return False
        data["checked_at"] = checked_at
        updated = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        try:
            # Close the read-modify-write window as far as the backend allows.
            if self.read_text("LATEST.json") != payload:
                return False
            self.write_text("LATEST.json", updated)
            return self.read_text("LATEST.json") == updated
        except (OSError, TransportError):
            return False

    def publish_metadata(
        self,
        *,
        snapshot: str,
        verified_at: str,
        sha256: str,
        bytes_arch: int,
        latest: Mapping[str, object],
        restore: str,
    ) -> TargetResult:
        """Append INDEX.jsonl and write LATEST.json/RESTORE.md."""
        raw_files = latest.get("files")
        entry_files = [str(name) for name in raw_files] if isinstance(raw_files, list) else []
        raw_pass_v = latest.get("pass_v", 1)
        pass_v = (
            raw_pass_v
            if isinstance(raw_pass_v, int)
            and not isinstance(raw_pass_v, bool)
            and 1 <= raw_pass_v <= 9
            else 1
        )
        entry = {
            "version": 1,
            "snapshot": snapshot,
            "target": self.name,
            "status": "ok",
            "verified_at": verified_at,
            "sha256": sha256,
            "bytes": bytes_arch,
            "deleted": False,
            "files": entry_files,
            "pass_v": pass_v,
        }
        raw_base = latest.get("bundle_base")
        if (
            isinstance(raw_base, str)
            and len(raw_base) in {40, 64}
            and all(char in "0123456789abcdef" for char in raw_base.lower())
        ):
            entry["bundle_base"] = raw_base.lower()
        try:
            existing = self.read_text("INDEX.jsonl") or ""
            previous_lines = [line for line in existing.splitlines() if line.strip()]
            payload = existing
            if payload and not payload.endswith("\n"):
                payload += "\n"
            payload += json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
            self.write_text("INDEX.jsonl", payload)
            # INDEX is a read-concat-rewrite. A second writer, or a backend
            # that dropped the last block, must not silently pass as green.
            readback = self.read_text("INDEX.jsonl") or ""
            lines = [line for line in readback.splitlines() if line.strip()]
            if len(lines) != len(previous_lines) + 1:
                return TargetResult(self.name, "fail", "index read-back mismatch")
            try:
                last = json.loads(lines[-1])
            except json.JSONDecodeError:
                return TargetResult(self.name, "fail", "index read-back mismatch")
            if not isinstance(last, dict) or last.get("snapshot") != snapshot:
                return TargetResult(self.name, "fail", "index read-back mismatch")
            latest_payload = json.dumps(latest, ensure_ascii=False, indent=2) + "\n"
            self.write_text("LATEST.json", latest_payload)
            self.write_text("RESTORE.md", restore)
            # Metadata is small and same-size overwrites are exactly where rclone
            # may skip a transfer; a stale LATEST silently breaks drill/status.
            if self.read_text("LATEST.json") != latest_payload:
                return TargetResult(self.name, "fail", "metadata read-back mismatch: LATEST.json")
        except (OSError, TransportError) as exc:
            return TargetResult(self.name, "fail", f"metadata failed: {exc}")
        return TargetResult(
            self.name,
            "ok",
            "INDEX/LATEST/RESTORE written",
            verified_at=verified_at,
            bytes=bytes_arch,
            remote=self.remote_root,
        )

    def list_files(self, *, strict: bool = False) -> tuple[str, ...]:
        """List regular files in the project directory.

        ``strict`` raises ``TransportError`` when a remote listing fails instead
        of returning an empty tuple, so a security scan cannot mistake a
        backend failure for "nothing to clean".
        """
        if self.local_root is not None:
            if not self.local_root.is_dir():
                return ()
            return tuple(sorted(path.name for path in self.local_root.iterdir() if path.is_file()))
        assert self.rclone is not None and self.remote_root is not None
        result = _run_rclone(
            self.rclone,
            ["lsf", "--files-only", self.remote_root],
            env=self.env,
        )
        if result.returncode != 0:
            if strict:
                detail = redact(result.stderr.strip()) or f"exit {result.returncode}"
                raise TransportError(f"cannot list {self.remote_root}: {detail}")
            return ()
        return tuple(sorted(line.strip() for line in result.stdout.splitlines() if line.strip()))

    def move_to_trash(self, filename: str, run_id: str) -> None:
        """Move one object into _trash/<run_id>/ on this target."""
        if self.local_root is not None:
            source = self._local(filename)
            destination_path = self.local_root / "_trash" / run_id / filename
            destination_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(source), str(destination_path))
            return
        assert self.rclone is not None and self.remote_root is not None
        destination = f"{self.remote_root}/_trash/{run_id}/{filename}"
        result = _run_rclone(
            self.rclone,
            ["moveto", self._remote(filename), destination],
            env=self.env,
        )
        if result.returncode != 0:
            raise TransportError(f"rclone move to trash failed: {redact(result.stderr.strip())}")

    def download(self, filename: str, destination: Path) -> None:
        """Download one object to a local path."""
        destination.parent.mkdir(parents=True, exist_ok=True)
        if self.local_root is not None:
            shutil.copy2(self._local(filename), destination)
            return
        assert self.rclone is not None
        result = _run_rclone(
            self.rclone,
            ["copyto", self._remote(filename), str(destination)],
            env=self.env,
        )
        if result.returncode != 0:
            raise TransportError(f"rclone download failed: {redact(result.stderr.strip())}")

    def append_index(self, entry: Mapping[str, object]) -> None:
        """Append one INDEX.jsonl event (tombstones included).

        INDEX is a read-concat-rewrite, exactly like ``publish_metadata``. A
        second writer or a backend that dropped the last block must fail the
        caller instead of leaving a live archive without its tombstone.
        """
        existing = self.read_text("INDEX.jsonl") or ""
        previous = [line for line in existing.splitlines() if line.strip()]
        payload = existing
        if payload and not payload.endswith("\n"):
            payload += "\n"
        payload += json.dumps(dict(entry), ensure_ascii=False, separators=(",", ":")) + "\n"
        self.write_text("INDEX.jsonl", payload)
        readback = self.read_text("INDEX.jsonl") or ""
        lines = [line for line in readback.splitlines() if line.strip()]
        if len(lines) != len(previous) + 1:
            raise TransportError("index read-back mismatch: appended line was lost")
        try:
            last = json.loads(lines[-1])
        except json.JSONDecodeError as exc:
            raise TransportError("index read-back mismatch: unreadable line") from exc
        if not isinstance(last, dict) or last.get("snapshot") != entry.get("snapshot"):
            raise TransportError("index read-back mismatch: unexpected last event")

    def list_dirs(self) -> tuple[str, ...]:
        """List immediate sub-directories of the project directory."""
        if self.local_root is not None:
            if not self.local_root.is_dir():
                return ()
            return tuple(sorted(path.name for path in self.local_root.iterdir() if path.is_dir()))
        assert self.rclone is not None and self.remote_root is not None
        result = _run_rclone(
            self.rclone,
            ["lsf", "--dirs-only", self.remote_root],
            env=self.env,
        )
        if result.returncode != 0:
            return ()
        return tuple(
            sorted(line.strip().rstrip("/") for line in result.stdout.splitlines() if line.strip())
        )

    def remove_trash(self, run_id: str) -> bool:
        """Delete one ``_trash/<run_id>`` directory (used by canary cleanup)."""
        if self.local_root is not None:
            target = self.local_root / "_trash" / run_id
            if not target.is_dir():
                return False
            shutil.rmtree(target, ignore_errors=True)
            with suppress(OSError):
                target.parent.rmdir()
            return True
        assert self.rclone is not None and self.remote_root is not None
        result = _run_rclone(
            self.rclone,
            ["purge", f"{self.remote_root}/_trash/{run_id}"],
            env=self.env,
        )
        return result.returncode == 0

    def purge_trash(
        self,
        days: int = 7,
        *,
        clock: Clock | None = None,
        now: datetime | None = None,
    ) -> int:
        """Remove trash runs older than the retention window.

        The unit of storage is ``_trash/<run_id>``: the age of the run, not the
        mtime of the archived file, decides whether it is safe to delete. This
        keeps a just-moved 30-day-old snapshot recoverable for the whole window.

        ``now`` pins the age calculation to the same moment the caller used for
        planning; otherwise a long-running or injected ``now`` and the system
        clock can disagree.
        """
        current = now if now is not None else utc_now(clock)
        removed = 0
        if self.local_root is not None:
            trash = self.local_root / "_trash"
            if not trash.is_dir():
                return 0
            for entry in sorted(trash.iterdir()):
                if not entry.is_dir():
                    continue
                age = _run_age_days(entry.name, current)
                if age is not None and age > days:
                    shutil.rmtree(entry, ignore_errors=True)
                    removed += 1
            return removed

        assert self.rclone is not None and self.remote_root is not None
        for run_id in self.list_dirs_of("_trash"):
            age = _run_age_days(run_id, current)
            if age is None or age <= days:
                continue
            result = _run_rclone(
                self.rclone,
                ["purge", f"{self.remote_root}/_trash/{run_id}"],
                env=self.env,
            )
            if result.returncode == 0:
                removed += 1
        return removed

    def list_dirs_of(self, parent: str) -> tuple[str, ...]:
        """List immediate sub-directories of one remote sub-directory."""
        if self.local_root is not None:
            root = self.local_root / parent
            if not root.is_dir():
                return ()
            return tuple(sorted(path.name for path in root.iterdir() if path.is_dir()))
        assert self.rclone is not None and self.remote_root is not None
        result = _run_rclone(
            self.rclone,
            ["lsf", "--dirs-only", f"{self.remote_root}/{parent}"],
            env=self.env,
        )
        if result.returncode != 0:
            return ()
        return tuple(
            sorted(line.strip().rstrip("/") for line in result.stdout.splitlines() if line.strip())
        )


def restore_template(project: str) -> str:
    """Human-readable restore instructions placed on every target."""
    return f"""# Restore {project}

1. Read `LATEST.json` and choose a snapshot.
2. Download every object listed in `files[]` (all `.7z` layers and the bundle)
   together with each `.sha256` sidecar.
3. Verify: `sha256sum -c <object>.sha256` for every archive **and** for the
   bundle (`.bundle.7z` or legacy `.bundle`).
4. Extract the tree archives: `7zz x <archive>.7z -o<quarantine>` and type the
   passphrase at the prompt (never pass it in argv: `-p<pass>` is visible in
   `ps` and in shell history).
5. New snapshots carry `repo_<sha7>.bundle.7z`: extract it the same way
   (`7zz x repo_<sha7>.bundle.7z -o<bundle-dir>`) and then
   `git clone <bundle-dir>/repo_<sha7>.bundle repo`.
   Legacy snapshots carry a plain `repo_<sha7>.bundle`: clone it directly.
6. Run the project's `check_cmd` inside the quarantine.
7. Never extract over the working tree.
"""
