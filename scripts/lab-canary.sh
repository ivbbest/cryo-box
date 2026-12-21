#!/usr/bin/env bash
# Run the full-path canary against the local lab S3.
set -euo pipefail

repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "$repo_root"

export LAB_S3_KEY=ACCESS
export LAB_S3_SECRET=SECRET
export LAB_S3_ADMIN_KEY=ACCESS
export LAB_S3_ADMIN_SECRET=SECRET
export LAB_WEBDAV_PASS=lab
export ARCHIVE_PASSPHRASE=lab-passphrase-not-real

uv run python scripts/canary.py \
  --config lab/registry.lab.yaml \
  --target s3 \
  --json
