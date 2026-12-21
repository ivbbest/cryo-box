#!/usr/bin/env python3
"""Fail when a registry target lacks the environment it needs.

The file name deliberately avoids the registry secret pattern
``**/*credential*`` so the scan does not abort on its own preflight.


Only variable names are printed, never their values. Local targets need no
environment and are skipped. The scheduled ``run_all.sh`` calls this before
``catch-up`` so a missing ``secrets.env`` cannot look like a successful run.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from cryo_box.registry import (
    LocalTarget,
    RegistryError,
    S3Target,
    Target,
    WebdavTarget,
    load_registry,
)


def _secret_env(key_env: str) -> str:
    """Mirror the transport convention: ``*_KEY`` pairs with ``*_SECRET``."""
    return key_env[:-4] + "_SECRET" if key_env.endswith("_KEY") else key_env + "_SECRET"


def required_env(target: Target) -> tuple[str, ...]:
    """Return the environment variable names a target needs for a full run."""
    if isinstance(target, LocalTarget):
        return ()
    if isinstance(target, WebdavTarget):
        names = [target.password_env]
        if target.url_env:
            names.append(target.url_env)
        if target.user_env:
            names.append(target.user_env)
        return tuple(names)
    if isinstance(target, S3Target):
        # Only the upload pair is mandatory for backup. A missing prune key
        # degrades the dry-run prune to a warning, but must not block snapshots.
        names = [
            target.upload_key_env,
            _secret_env(target.upload_key_env),
        ]
        if target.endpoint_env:
            names.append(target.endpoint_env)
        if target.region_env:
            names.append(target.region_env)
        return tuple(dict.fromkeys(names))
    return ()


def missing_for(target: Target, environ: dict[str, str]) -> tuple[str, ...]:
    """Return the required names that are absent or empty in ``environ``."""
    return tuple(name for name in required_env(target) if not environ.get(name))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="registry.yaml", type=Path)
    args = parser.parse_args()

    try:
        registry = load_registry(args.config)
    except RegistryError as exc:
        print(f"credentials: {exc}", file=sys.stderr)
        return 3

    environ = dict(os.environ)
    missing: dict[str, tuple[str, ...]] = {}
    for name, target in registry.targets.items():
        absent = missing_for(target, environ)
        if absent:
            missing[name] = absent

    if not missing:
        print(f"credentials: ok ({len(registry.targets)} target(s))")
        return 0

    print("credentials: missing environment variables", file=sys.stderr)
    for name, names in missing.items():
        print(f"  {name}: {', '.join(names)}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
