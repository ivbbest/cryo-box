#!/usr/bin/env bash
# Start a no-Docker S3/WebDAV lab with rclone serve.
set -euo pipefail

repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "$repo_root"

command -v rclone >/dev/null || {
  echo "rclone not found in PATH (expected ~/.local/bin)" >&2
  exit 1
}

state_dir="${CRYO_BOX_LAB_DIR:-/tmp/opencode/cryo-box-lab}"
mkdir -p "$state_dir/s3" "$state_dir/webdav"
pid_file="$state_dir/pids"
if [[ -f "$pid_file" ]]; then
  while read -r pid; do
    kill "$pid" 2>/dev/null || true
  done < "$pid_file"
fi
: > "$pid_file"

rclone serve s3 "$state_dir/s3" \
  --addr 127.0.0.1:19010 \
  --auth-key ACCESS,SECRET \
  >"$state_dir/s3.log" 2>&1 &
echo "$!" >> "$pid_file"

rclone serve webdav "$state_dir/webdav" \
  --addr 127.0.0.1:18090 \
  --user lab --pass lab \
  >"$state_dir/webdav.log" 2>&1 &
echo "$!" >> "$pid_file"

ready=0
for _ in $(seq 1 30); do
  if python3 - "$state_dir" <<'PY'
import socket
import sys
for port in (19010, 18090):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.3):
            pass
    except OSError:
        raise SystemExit(1)
raise SystemExit(0)
PY
  then
    ready=1
    break
  fi
  sleep 1
done
if [[ "$ready" != "1" ]]; then
  echo "local lab did not start; see $state_dir/*.log" >&2
  exit 1
fi

export RCLONE_CONFIG_LAB_TYPE=s3
export RCLONE_CONFIG_LAB_PROVIDER=Other
export RCLONE_CONFIG_LAB_ENDPOINT=http://127.0.0.1:19010
export RCLONE_CONFIG_LAB_REGION=us-east-1
export RCLONE_CONFIG_LAB_ACCESS_KEY_ID=ACCESS
export RCLONE_CONFIG_LAB_SECRET_ACCESS_KEY=SECRET
export RCLONE_CONFIG_LAB_FORCE_PATH_STYLE=true
rclone --config /dev/null mkdir lab:cryo-box

echo "local lab ready: S3 http://127.0.0.1:19010, WebDAV http://127.0.0.1:18090"
echo "state: $state_dir"
