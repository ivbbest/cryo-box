"""Filesystem locations for staging, state and logs.

Staging must live on ext4, not on the Windows mount. All paths are injectable
so tests never touch the real cache directory.
"""

from __future__ import annotations

import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Paths:
    """Rooted layout under one cache directory."""

    root: Path

    def outbox_dir(self, project: str) -> Path:
        return self.root / "outbox" / project

    def state_dir(self) -> Path:
        return self.root / "state"

    def logs_dir(self) -> Path:
        return self.root / "logs"

    def locks_dir(self) -> Path:
        return self.root / "locks"

    def restore_dir(self) -> Path:
        return self.root / "restore"

    def ensure(self) -> None:
        for path in (
            self.root,
            self.root / "outbox",
            self.state_dir(),
            self.logs_dir(),
            self.locks_dir(),
            self.restore_dir(),
        ):
            path.mkdir(parents=True, exist_ok=True, mode=0o700)
            with suppress(OSError):
                os.chmod(path, 0o700)


def default_paths() -> Paths:
    """Default cache root, overridable with CRYO_BOX_CACHE for tests/tools."""
    override = os.environ.get("CRYO_BOX_CACHE")
    root = Path(override).expanduser() if override else Path.home() / ".cache" / "cryo-box"
    return Paths(root=root)
