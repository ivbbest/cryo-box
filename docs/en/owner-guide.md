# Owner guide: reproduce the setup from zero

**as_of:** 2026-11-23. A step-by-step route from "an empty clone on my
machine" to the first real, verified snapshots. No secrets and no owner
paths appear here — everything is placeholders. Companion documents:
[operations.md](operations.md) (the full runbook) and
[security.md](security.md) (the hard rules).

---

## 1. Prerequisites

- Linux or WSL2 (v1 is not Windows-native: the code needs `fcntl`, ext4
  staging and bash);
- Python 3.12+, `uv`, `git`, and `7zz`/`7z` + `rclone` on `PATH`;
- a password manager — the source of truth for every secret below.

```bash
git clone <repository-url> cryo-box && cd cryo-box
python3 -V && 7zz i | head -3 && rclone version && git --version
uv sync
uv run bh doctor
```

Expect a table: `python ok, 7z ok, rclone ok, git ok, secrets missing,
quotas skip`. Missing secrets at this point is normal.

## 2. Secrets

Create `~/.config/cryo-box/secrets.env`, `chmod 600`, outside any git tree.
The engine reads the process environment; it never opens the file itself.

```
ARCHIVE_PASSPHRASE=
MAIL_APP_PASSWORD=
MAIL_USER=
S3_RW_KEY=
S3_RW_SECRET=
```

- `ARCHIVE_PASSPHRASE` alone is enough to start: a long random string from
  your password manager, also written down on paper.
- Add the Mail/S3 variables only when you enable those targets (§6).
- Never `export` a secret in an interactive shell; source the file instead:

```bash
set -a; source ~/.config/cryo-box/secrets.env; set +a
uv run bh doctor    # now: secrets ok — values are never printed
```

## 3. Registry

`registry.yaml` is the single source of truth about projects. Copy the
example and edit it — this is the only config file, and it stays outside git:

```bash
cp registry.example.yaml registry.yaml
$EDITOR registry.yaml
uv run bh validate --config registry.yaml
```

A minimal disk-only registry:

```yaml
version: 1
defaults:
  mode: single
  format: 7z
  exclude: ["**/node_modules/**", "**/__pycache__/**", "**/*.log"]
  secret_patterns: ["**/.env", "**/*.pem", "**/*.key", "**/id_rsa*"]
  retention: {disk: {daily: 3, weekly: 2, monthly: 2, prune: true}}
  guard: {max_age_hours: 72, keep_min: 3}
  dry_run_until: <ISO-date>      # dry-run protection for prune
targets:
  disk:
    type: local
    path: <backups-dir-on-ext4>
    enabled: auto
projects:
  <project-name>:
    path: <absolute-path-to-the-project>
    include: ["src/**", "docs/**", ".git"]
    targets: [disk]
    check_cmd: "<how to verify a restored project, e.g. pytest -q>"
```

`check_cmd` is a **project-level** field, not a hook entry — `bh validate`
warns if you put it in the wrong place. A good first project is unglamorous
but alive: it has git and a fast verification command.

## 4. The first snapshot (disk only)

Look first, then write:

```bash
uv run bh scan <project-name> --config registry.yaml --explain
uv run bh run  <project-name> --config registry.yaml --targets disk --json
```

Expected in the JSON: `status: green`. On the disk target you should see
`.7z` + `.sha256` + `.bundle`/`.bundle.7z` + `INDEX.jsonl` + `LATEST.json`
(+ `RESTORE.md`). A second run reports `unchanged` — that is the
`--if-changed` default, not a failure.

## 5. Prove it: restore and drill

A backup you have not restored is an intention, not a backup.

```bash
uv run bh restore <project-name> --config registry.yaml \
  --dest <empty-dir-on-ext4> --check
uv run bh drill   <project-name> --config registry.yaml --json
```

Rules: the destination must be an **empty** directory on ext4 (never a 9p
volume, never over the working tree); `--check` runs the project's
`check_cmd` in a scrubbed environment. Success: `check: ok` in both. The
passphrase is asked at a prompt — it never belongs on a command line.

## 6. Add the two clouds

1. Create the S3 bucket first and set it up while it is empty: **enable
   versioning** (Object Lock if your provider offers it) — both are hard to
   retrofit. Plan lifecycle rules from `docs/spec.md` §3.
2. Create an app password for the WebDAV (Mail) account and put it plus the
   S3 rw key into `secrets.env` (§2).
3. Add `mail` and `s3` targets to `registry.yaml` (env-variable names come
   from §2) and set `targets: [mail, s3, disk]` on the project, then:

```bash
uv run bh validate --config registry.yaml
uv run bh run <project-name> --config registry.yaml
uv run bh status --remote --config registry.yaml
uv run python scripts/divergence.py --config registry.yaml
```

Acceptance: `s3: ok` and `mail: ok` for the same snapshot in
`status --remote`. A silent `SKIP` or one target `ok` while the other failed
is **not** a green closure: fix the env or the target and rerun; nothing is
deleted in this process. Then drill from each cloud:

```bash
uv run bh drill <project-name> --config registry.yaml --target mail --check
uv run bh drill <project-name> --config registry.yaml --target s3 --check
```

## 7. Schedule

- Per project closure: one snapshot command with the credentials already in
  the environment (see `docs/operations.md` §6.2 for the systemd-based
  variant that does not depend on the agent session).
- Regularly: `uv run bh catch-up --all --config registry.yaml` from a user
  timer (systemd `OnUnitActiveSec=6h`, `Persistent=true`, or Windows
  `schtasks` calling `wsl.exe`). A missing cloud environment must fail the
  run, not print a green `SKIP` — that is what `--require-credentials` is
  for.
- Weekly: `bh prune <project>` in dry-run; monthly: `bh drill`; quarterly:
  a deep drill and a real login to the Mail account.

## 8. Rotation and incidents

- 90 days: S3 keys, the Mail app password, the dispatch token; yearly: the
  passphrase (new snapshots under the new one, old ones stay readable with
  the recorded `pass_v`).
- On any leak: revoke at the provider → reissue → update
  `secrets.env`/Actions secrets → check access logs → if the passphrase
  leaked, re-archive what matters.
- Quarterly: `gitleaks detect --no-git`, a key review at the providers, a
  collaborator review.

## 9. What the tool (and an agent) will not do without you

- read or print secret values — only presence and `0600` are checked;
- change your `registry.yaml` paths without confirmation;
- run `prune --apply` on real targets without the owner and `--yes`, and
  never before the dry-run period ends and a drill from every target passed;
- restore over a working directory — only an empty quarantine;
- push to a remote `main`;
- delete already-published objects (the `_trash` window is 7 days, and
  legacy-cleanup decisions stay with the owner).

When every step above is green on your machine, the setup you reproduced is
exactly the one described in [operations.md](operations.md).
