#!/usr/bin/env bash
# Start the Docker lab (MinIO + WebDAV mock).
set -euo pipefail

repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "$repo_root"

command -v docker >/dev/null || {
  echo "docker not found; use ./scripts/lab-local.sh" >&2
  exit 1
}

if ! docker compose -f lab/docker-compose.yml up -d; then
  echo "docker lab failed; use ./scripts/lab-local.sh (no image pull)" >&2
  exit 1
fi

export RCLONE_CONFIG_LAB_TYPE=s3
export RCLONE_CONFIG_LAB_PROVIDER=Other
export RCLONE_CONFIG_LAB_ENDPOINT=http://127.0.0.1:19010
export RCLONE_CONFIG_LAB_REGION=us-east-1
export RCLONE_CONFIG_LAB_ACCESS_KEY_ID=minioadmin
export RCLONE_CONFIG_LAB_SECRET_ACCESS_KEY=minioadmin
export RCLONE_CONFIG_LAB_FORCE_PATH_STYLE=true

ready=0
for _ in $(seq 1 30); do
  if rclone --config /dev/null lsd lab: >/dev/null 2>&1; then
    ready=1
    break
  fi
  sleep 1
done
if [[ "$ready" != "1" ]]; then
  echo "MinIO did not become ready; check docker compose logs" >&2
  exit 1
fi
rclone --config /dev/null mkdir lab:cryo-box
echo "lab ready: MinIO http://127.0.0.1:19010, WebDAV http://127.0.0.1:18090"
echo "run: ./scripts/lab-canary.sh"
