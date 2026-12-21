#!/usr/bin/env bash
# Incremental delivery to the owner's external disk.
#
# Safety boundary (owner rule 2026-11-03): on D: the only folder ever looked
# at is the My-AI-Projects root; sibling directories are never enumerated or
# read. Inside My-AI-Projects the script may create the project folder and
# any subfolders the backup needs. A missing disk or missing My-AI-Projects
# root is an opt-out: print SKIP and exit 0; the root itself is never created.
set -euo pipefail

repo_root="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
source_dir="${CRYO_BOX_SOURCE:-$repo_root}"
external_root="${CRYO_BOX_EXTERNAL_ROOT:-/mnt/d/My-AI-Projects}"
project_name="${CRYO_BOX_PROJECT_NAME:-cryo-box}"
destination="$external_root/$project_name"
# Own marker: non-cryo-box projects have no pyproject.toml, so a repeat run
# needs another way to prove the folder was created by this script.
marker=".cryo-box-mirror"

# Test-only overrides. In production the only allowed root is
# /mnt/d/My-AI-Projects; inside it any plain project folder name is allowed.
if [[ -n "${CRYO_BOX_EXTERNAL_ROOT:-}" ]]; then
  case "$external_root" in
    /tmp/opencode/*|/mnt/d/My-AI-Projects) ;;
    *) echo "ERROR: external root override is not allowed: $external_root" >&2; exit 2 ;;
  esac
fi
if [[ -z "$project_name" || "$project_name" == */* || "$project_name" == .* ]]; then
  echo "ERROR: project folder name must be a plain name under My-AI-Projects" >&2
  exit 2
fi
if [[ -n "${CRYO_BOX_SOURCE:-}" ]]; then
  case "$(realpath -e "$source_dir")" in
    /tmp/opencode/*|"$(realpath -e "$repo_root")") ;;
    *) echo "ERROR: source override is not allowed: $source_dir" >&2; exit 2 ;;
  esac
fi

skip() {
  echo "SKIP: $*"
  exit 0
}

fail() {
  echo "ERROR: $*" >&2
  exit 2
}

[[ -d "$source_dir" ]] || fail "source is not a directory: $source_dir"
[[ -d "$external_root" ]] || skip "external disk or My-AI-Projects is not available"

# A plain directory at /mnt/d is not an external disk: after an unmount its
# old contents reappear on the root filesystem. Only a real mount counts when
# the production root is used (test overrides under /tmp are exempt).
if [[ -z "${CRYO_BOX_EXTERNAL_ROOT:-}" ]]; then
  command -v mountpoint >/dev/null 2>&1 \
    || fail "mountpoint is not installed; cannot prove that D: is mounted"
  mountpoint -q /mnt/d || skip "external disk is not mounted: /mnt/d"
fi

# Inside My-AI-Projects the backup may create the project folder and any
# subfolders it needs; only the root itself is owner territory (never created).
[[ -e "$destination" ]] || mkdir -p "$destination" \
  || fail "cannot create project folder under My-AI-Projects: $destination"
[[ -d "$destination" ]] || fail "destination is not a directory: $destination"

# The drive may disappear between checks (USB/eSATA unplug). Treat that as a
# normal SKIP, not as a failed close.
root_real="$(realpath -e "$external_root" 2>/dev/null)" \
  || skip "external disk disappeared before copy: $external_root"
destination_real="$(realpath -e "$destination" 2>/dev/null)" \
  || skip "project folder disappeared before copy: $destination"
case "$destination_real" in
  "$root_real"/*) ;;
  *) fail "destination escapes My-AI-Projects: $destination_real" ;;
esac

# Never overwrite a foreign folder that happens to have the same name.
entries="$(ls -A "$destination" 2>/dev/null)" \
  || skip "project folder is not readable (disk disconnected?): $destination"
if [[ -n "$entries" ]]; then
  [[ -f "$destination/pyproject.toml" || -f "$destination/$marker" ]] \
    || fail "destination does not look like a cryo-box copy: $destination"
fi
printf 'cryo-box external mirror\n' >"$destination/$marker" \
  || fail "cannot write marker under My-AI-Projects: $destination"

command -v rsync >/dev/null 2>&1 || fail "rsync is not installed"

# Patterns are checked in order. Keep the safe template, drop local state,
# secrets, caches and reviewer notes.
excludes=(
  "--include=.env.example"
  "--exclude=$marker"
  "--exclude=.env"
  "--exclude=.env.*"
  "--exclude=*.env"
  "--exclude=secrets.env"
  "--exclude=secrets.env.*"
  "--exclude=registry.yaml"
  "--exclude=registry.y*ml*"
  "--exclude=Registry.y*ml*"
  "--exclude=REGISTRY.y*ml*"
  "--exclude=/.git/"
  "--exclude=/.agents/local/"
  "--exclude=/review/"
  "--exclude=/archive/"
  "--exclude=/state/"
  "--exclude=/logs/"
  "--exclude=/outbox/"
  "--exclude=/.venv"
  "--exclude=/.cache/"
  "--exclude=/node_modules/"
  "--exclude=/lab/data/"
  "--exclude=/dist/"
  "--exclude=/build/"
  "--exclude=/htmlcov/"
  "--exclude=**/__pycache__/"
  "--exclude=**/.pytest_cache/"
  "--exclude=**/.mypy_cache/"
  "--exclude=**/.ruff_cache/"
  "--exclude=**/.tox/"
  "--exclude=**/.nox/"
  "--exclude=**/.hypothesis/"
  "--exclude=**/*.egg-info/"
  "--exclude=.coverage*"
  "--exclude=coverage.xml"
  "--exclude=*.log"
  "--exclude=*.7z"
  "--exclude=*.7z.sha256"
  "--exclude=*.bundle"
  "--exclude=*.db"
  "--exclude=*.db-wal"
  "--exclude=*.db-shm"
  "--exclude=*.sqlite"
  "--exclude=*.sqlite3"
  "--exclude=*.sqlite-wal"
  "--exclude=*.sqlite-shm"
  "--exclude=*.pem"
  "--exclude=*.key"
  "--exclude=*.p12"
  "--exclude=*.pfx"
  "--exclude=*.jks"
  "--exclude=*.keystore"
  "--exclude=*.kdbx"
  "--exclude=id_rsa*"
  "--exclude=id_ed25519*"
  "--exclude=id_ecdsa*"
  "--exclude=id_dsa*"
  "--exclude=.ssh/"
  "--exclude=.netrc"
  "--exclude=.npmrc"
  "--exclude=.pypirc"
  "--exclude=rclone.conf"
  "--exclude=.rclone/"
  "--exclude=.aws/"
  "--exclude=.config/gcloud/"
  "--exclude=.config/gh/"
  "--exclude=.docker/"
  "--exclude=.kube/"
  "--exclude=.terraform/"
  "--exclude=*.tfstate"
  "--exclude=*.tfstate.*"
  "--exclude=*.tfvars"
  "--exclude=*.tfvars.*"
  "--exclude=*.ovpn"
  "--exclude=*.pcap"
  "--exclude=*.pcapng"
  "--exclude=*.ppk"
  "--exclude=*~"
  "--exclude=*.orig"
  "--exclude=*.rej"
  "--exclude=*.tar"
  "--exclude=*.tar.*"
  "--exclude=*.tgz"
  "--exclude=*.zip"
  "--exclude=*.tmp"
  "--exclude=*.bak"
  "--exclude=*.pid"
)

# --delete-excluded matters: without it, an old registry.yaml/secrets.env that
# was copied by a previous version survives every new "clean" sync and the
# verification dry-run never mentions it (excluded paths are ignored).
rsync_args=(-rltD --delete --delete-excluded --human-readable --quiet)
for pattern in "${excludes[@]}"; do
  rsync_args+=("$pattern")
done
# Keep our ownership marker in place even though --delete-excluded removes
# excluded files; the protect rule must come after the exclude rule.
rsync_args+=("--filter=P $marker")

if ! rsync "${rsync_args[@]}" "$source_dir/" "$destination/"; then
  if [[ ! -d "$destination" ]]; then
    skip "external disk disconnected during copy; partial copy may remain"
  fi
  fail "rsync failed; external copy is incomplete"
fi

# A dry-run with itemized changes must be empty. This is the same proof as
# robocopy /L Copied=0, but works from WSL without Windows path conversion.
if ! changes="$(rsync "${rsync_args[@]}" --dry-run --itemize-changes \
  "$source_dir/" "$destination/" 2>/dev/null)"; then
  if [[ ! -d "$destination" ]]; then
    skip "external disk disconnected during verification; partial copy may remain"
  fi
  fail "cannot verify the external copy"
fi
if [[ -n "$changes" ]]; then
  printf '%s\n' "$changes" >&2
  fail "external copy is not identical after sync"
fi

# rsync globs are case-sensitive; prove the destination has no secret or key
# name in any casing (D-043 keeps .git out of this source-only mirror).
forbidden="$(find "$destination" -mindepth 1 \( \
  \( -iname 'registry.y*ml*' ! -name 'registry.example.yaml' \) -o \
  -iname 'secrets.env' -o -iname 'secrets.env.*' -o \
  \( \( -iname '.env' -o -iname '.env.*' -o -iname '*.env' \) ! -name '.env.example' \) -o \
  -iname '*.pem' -o -iname '*.key' -o -iname '*.p12' -o -iname '*.pfx' -o \
  -iname '*.jks' -o -iname '*.keystore' -o -iname '*.kdbx' -o -iname 'id_rsa*' -o \
  -iname 'id_ed25519*' -o -iname 'id_ecdsa*' -o -iname 'id_dsa*' -o -iname '*.ppk' -o \
  -iname '*.ovpn' -o -iname '.git' \
\) -print 2>/dev/null || true)"
if [[ -n "$forbidden" ]]; then
  printf '%s\n' "$forbidden" | sed "s#^$destination/##" >&2
  fail "forbidden file name survived the copy (case-insensitive check)"
fi

echo "OK: external backup verified: $destination"
