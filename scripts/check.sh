#!/usr/bin/env bash
# Public quality gate: code, tests, links and supply-chain scans.
# The private repository uses scripts/check.sh, which also validates the
# internal context (.agents, memory digest). Those files are not exported, so
# the public tree gets its own gate. In the export this file is named
# scripts/check.sh.
set -euo pipefail

repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
cd "$repo_root"

echo "==> ruff check"
uv run ruff check .

echo "==> ruff format --check"
uv run ruff format --check .

echo "==> mypy src"
uv run mypy src

echo "==> pytest"
uv run pytest -q \
  --cov=cryo_box.scan \
  --cov=cryo_box.archive \
  --cov-report=term-missing \
  --cov-fail-under=70

echo "==> links"
uv run python scripts/check_links.py

if command -v gitleaks >/dev/null 2>&1; then
  echo "==> gitleaks"
  gitleaks dir . \
    --config .gitleaks.toml \
    --redact \
    --no-banner \
    --max-target-megabytes 5
else
  echo "warning: gitleaks not found, skipped (CI installs it)" >&2
fi

if command -v actionlint >/dev/null 2>&1; then
  echo "==> actionlint"
  actionlint
else
  echo "warning: actionlint not found, skipped (CI installs it)" >&2
fi

echo "public gate: green"
