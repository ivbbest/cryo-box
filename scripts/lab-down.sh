#!/usr/bin/env bash
# Stop Docker and local rclone lab processes.
set -euo pipefail

repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "$repo_root"

if command -v docker >/dev/null 2>&1; then
  docker compose -f lab/docker-compose.yml down -v >/dev/null 2>&1 || true
fi

state_dir="${CRYO_BOX_LAB_DIR:-/tmp/opencode/cryo-box-lab}"
pid_file="$state_dir/pids"
if [[ -f "$pid_file" ]]; then
  while read -r pid; do
    kill "$pid" 2>/dev/null || true
  done < "$pid_file"
  rm -f "$pid_file"
fi
echo "lab stopped"
