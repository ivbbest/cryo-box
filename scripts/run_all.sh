#!/usr/bin/env bash
# Drain all registry projects (catch-up) and dry-run prune each one.
# Safe by construction: no --apply, no deletions, secrets not read.
set -euo pipefail

repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "$repo_root"

config="${1:-registry.yaml}"
if [[ ! -f "$config" ]]; then
  echo "registry not found: $config" >&2
  exit 3
fi

uv run bh validate --config "$config"

# A missing secrets.env must not look like a successful backup run. The check
# prints names only; CRYO_ALLOW_MISSING_ENV=1 is the explicit disk-only escape.
if [[ "${CRYO_ALLOW_MISSING_ENV:-0}" == "1" ]]; then
  echo "warning: CRYO_ALLOW_MISSING_ENV=1, skipping credential preflight"
elif ! uv run python scripts/check_env.py --config "$config"; then
  echo "run_all: FAILED (target credentials are not configured)" >&2
  exit 2
fi

# Catch-up enqueues every project and drains the queue once. It exits 2 for a
# failed attempt (red/yellow/queued/dead); scan its output as a second layer:
# red/dead/queued fails the run. A skip is only a warning because the local disk
# may be absent; missing cloud credentials were already rejected above.
catch_log="$(mktemp)"
if uv run bh catch-up --all --config "$config" | tee "$catch_log"; then
  if grep -Eq ': (red|dead|queued)' "$catch_log"; then
    rm -f "$catch_log"
    echo "run_all: FAILED (red or dead job above)" >&2
    exit 2
  fi
  if grep -q ': skip' "$catch_log"; then
    echo "warning: some jobs were skipped (no disk or missing env?)"
  fi
else
  rc=$?
  rm -f "$catch_log"
  echo "run_all: FAILED (catch-up exit $rc)" >&2
  exit "$rc"
fi
rm -f "$catch_log"

# Prune stays dry-run: it only writes a RETENTION.json plan per target.
# A guard abort (e.g. fewer than keep_min verified copies) is normal early on
# and must not turn the whole weekly job red; it is reported instead.
while IFS= read -r project; do
  echo "== prune (dry-run): $project"
  if ! uv run bh prune "$project" --config "$config"; then
    echo "warning: prune $project finished non-zero (guard abort/partial? see above)"
  fi
done < <(uv run python - "$config" <<'PY'
import sys
from pathlib import Path

from cryo_box.registry import load_registry

for name in load_registry(Path(sys.argv[1])).projects:
    print(name)
PY
)

echo "run_all: ok"
