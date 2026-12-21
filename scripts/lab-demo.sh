#!/usr/bin/env bash
# Snapshot the demo project into the local lab, verify the upload, drill a restore.
set -euo pipefail

repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "$repo_root"

state_dir="${CRYO_BOX_LAB_DIR:-/tmp/opencode/cryo-box-lab}"
if [[ ! -f "$state_dir/pids" ]]; then
  echo "lab is not running; start it first: ./scripts/lab-local.sh" >&2
  exit 1
fi

# Local lab credentials only; they are printed in lab/README.md on purpose.
export LAB_S3_KEY=ACCESS
export LAB_S3_SECRET=SECRET
export LAB_S3_ADMIN_KEY=ACCESS
export LAB_S3_ADMIN_SECRET=SECRET
export LAB_WEBDAV_PASS=lab
export ARCHIVE_PASSPHRASE=lab-passphrase-not-real
export CRYO_BOX_CACHE="${CRYO_BOX_CACHE:-/tmp/cryo-box-demo}"

echo "==> snapshot demo-app (lab/demo-project)"
uv run bh run demo-app --config lab/registry.lab.yaml --json

echo "==> remote state"
uv run bh status --config lab/registry.lab.yaml --remote

echo "==> restore drill (sha256 + extraction + check_cmd)"
uv run bh drill demo-app --config lab/registry.lab.yaml --json
