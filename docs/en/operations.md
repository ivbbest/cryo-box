# Operations: installation, commands, recovery, failures

**as_of:** 2026-11-01. Runbook for `cryo-box`.

> English translation of [docs/operations.md](../operations.md); the Russian
> original stays canonical. If the two ever diverge, trust the original.

---

## 1. Installation

### 1.1 WSL / Linux

The project targets WSL2/Linux. Tools install into `~/.local/bin` without
`sudo` (see `scripts/bootstrap.sh` and `.agents/history/plan-autonomous.md`
§7):

```bash
python3 -V          # you need 3.12+
7zz i | head -3
rclone version
git --version
```

If 7z/rclone are already on the system, just make sure they are on `PATH`.
`scripts/bootstrap.sh` checks `7zz`/`7z`, `rclone`, `git`, `gitleaks`,
`actionlint` and needs no root.

### 1.2 Windows-native

**Not supported in v1.** The code uses `fcntl` (flock),
`rclone --config /dev/null` and bash scripts; the native-Windows path has
never been tested. Work through WSL2. The limitation is recorded in
`docs/review.md`.

### 1.3 Environment check

```bash
bh doctor
# expect a table: python ok, 7z ok, rclone ok, git ok,
# secrets ok/missing, quotas ok/skip
```

---

## 2. Secrets

`~/.config/cryo-box/secrets.env`, `chmod 600`, outside any git tree:

```
ARCHIVE_PASSPHRASE=
ARCHIVE_PASSPHRASE_VERSION=1   # set to 2 when rotating
ARCHIVE_PASSPHRASE_V1=         # old passphrase while old snapshots exist
MAIL_APP_PASSWORD=
MAIL_USER=
S3_RW_KEY=
S3_RW_SECRET=
S3_RO_KEY=
S3_RO_SECRET=
S3_ADMIN_KEY=
S3_ADMIN_SECRET=
TG_BOT_TOKEN=
TG_CHAT_ID=
GH_DISPATCH_TOKEN=       # optional
```

`bh doctor` checks presence but **never prints values**. `pass_v` is recorded
in the manifest and `LATEST.json`; `restore`/`drill` use `ARCHIVE_PASSPHRASE`
for the current version and `ARCHIVE_PASSPHRASE_V<n>` for older ones.

**How to wire it into the process.** The engine reads variables from the
process environment; it never opens `secrets.env` itself. Before runs in the
owner's session:

```bash
set -a; source ~/.config/cryo-box/secrets.env; set +a
uv run bh run <project> --config registry.yaml
```

Or a single `source` line in `~/.bashrc` so every session is ready (the file
stays 0600, values are not printed). An AI agent neither reads nor sources
`secrets.env` — the owner runs commands that need the passphrase (the
`opencode.json` guardrails block them on purpose).

**Never commit, never paste into a chat, never put into an issue.** If a
secret appears in a conversation — treat it as compromised and rotate.

---

## 3. Initialization

```bash
git clone <repo> cryo-box && cd cryo-box
cp registry.example.yaml registry.yaml
$EDITOR registry.yaml          # fill in projects and paths
bh validate                    # schema + errors
bh doctor
```

`registry.yaml` is the single source of truth about projects. It holds no
secrets.

---

## 4. The first run

```bash
# first look at what will end up in the snapshot
bh scan example-app --explain
bh run example-app --targets disk

# with upload to both clouds
bh run example-app

# check what appeared
bh status
rclone lsf mail:My-AI-Projects/example-app/
rclone lsf s3:cryo-box/example-app/
```

Expected: 🟢, an archive of ~80 MB, `INDEX.jsonl` and `LATEST.json` on both
targets.

---

## 5. Commands

```text
bh validate [--strict]
bh doctor
bh scan <project> [--explain] [--json]
bh run <project> [--targets mail,s3,disk] [--if-changed] [--json]
bh status [--remote] [--json]      # --remote reads LATEST from the targets
bh queue [--json]
bh worker [--once|--forever] [--max-jobs N]
bh catch-up [<project>|--all] [--max-jobs N]
bh prune <project> [--apply [--yes]] [--targets …] # dry-run; --apply asks first
bh restore <project> --dest DIR [--snapshot ID] [--target …] [--check]
bh drill <project> [--target …] [--check] [--json]
```

The A7/A8 target commands (`verify`, `pause`, `notify`) are not implemented
as CLI yet. `catch-up` enqueues projects and drains the queue immediately;
the outbox is redelivered automatically.

Exit codes: `0` — the run completed (`green`/`unchanged`/`skip`), `2` —
error, `red`/`yellow` or `abort`/`partial` prune, `3` — skip (no
secrets/tools).

---

## 6. Schedule

| When | What | Where |
|---|---|---|
| task closure | `scripts/cloud_push.sh <project>` (a systemd unit with `EnvironmentFile`) | project hook |
| every 2 days (current setup) | `bh catch-up --all` | `cryo-box.timer` (§6.1) |
| every 6 h | `watch` (freshness; an issue on red, Telegram only on the first open) | GitHub Actions |
| weekly | `bh prune <project>` (dry-run; `--apply` after U4) | an external timer, not `bh run` |
| monthly | `bh drill` | GitHub + locally |
| quarterly | deep-drill | manually |

**Windows Task Scheduler:**

```
schtasks /Create /SC HOURLY /MO 6 /TN cryo-box-catchup /TR "wsl.exe -e bash -lc 'cd /path/to/cryo-box && bh catch-up --all'"
```

**systemd (if Linux):**

```ini
# ~/.config/systemd/user/cryo-box-catchup.timer
[Timer]
OnBootSec=10min
OnUnitActiveSec=6h
```

### 6.1 What runs on this machine (2026-11-03)

A user timer `cryo-box.timer` (every two days ~00:26, `Persistent=true`
catches up a missed run at the next WSL start) → `cryo-box.service` →
`scripts/run_all.sh registry.yaml`: `validate` → env check (`check_env.py`) →
`catch-up --all` (takes every registry project) → `prune` dry-run per
project. Without env for `s3`/`mail` the service fails instead of showing a
green `SKIP`; the explicit disk-only mode is `CRYO_ALLOW_MISSING_ENV=1`.
A regular prune guard-abort stays a warning.

```bash
systemctl --user status cryo-box.service      # result of the last run
journalctl --user -u cryo-box.service -n 20   # details/errors
systemctl --user list-timers                  # when the next run fires
systemctl --user disable --now cryo-box.timer # pause the automation
```

For a guaranteed wake-up even when WSL is not running — an optional
Windows layer: `schtasks /Create /SC WEEKLY ... /TR "wsl.exe systemctl
--user start cryo-box.service"`.

### 6.2 Push on project closure (2026-11-09)

Closure does not depend on the agent session's environment: the helper runs
a user unit that reads `secrets.env` itself.

```bash
scripts/install-systemd.sh --enable-timer  # once: push/status/timer
scripts/cloud_push.sh <project>     # push S3+Mail, exit 2 if not delivered
scripts/cloud_push.sh --allow-dirty <project>  # someone else's untracked files
scripts/cloud_status.sh             # bh status --remote without env in the session
```

- The push unit: `deploy/systemd/cryo-box-push@.service` →
  `EnvironmentFile=%h/.config/cryo-box/secrets.env`,
  `ExecStart=backup_cloud.py --project %i --require-credentials`.
- `--allow-dirty` selects `cryo-box-push-dirty@.service` with the same
  `EnvironmentFile` and `--allow-dirty`; it is needed when a project holds
  someone else's untracked files that must not be committed.
- The status unit: `deploy/systemd/cryo-box-status.service` →
  `bh status --remote`.
- Schedule: `deploy/systemd/cryo-box.service` and `cryo-box.timer`;
  `install-systemd.sh` installs them together with the other units, and
  `--enable-timer` enables the timer. Without the flag the timer is only
  installed.
- `--require-credentials` matters: without it, missing env is a silent `SKIP`
  with exit 0, and the unit would look green without publishing anything.
- Logs: `journalctl --user -u cryo-box-push@<project> -n 40`.
- In a session started through `with-secrets.sh opencode`, a direct
  `uv run python scripts/backup_cloud.py --project <project>` is acceptable.
- Delivery check: `scripts/cloud_status.sh`; `ok` on `s3` and `mail` with the
  same snapshot.

### 6.3 Re-encrypting legacy bundles (T-BUNDLE-2)

Already published plain `repo_<sha7>.bundle` objects are re-encrypted into
`repo_<sha7>.bundle.7z` without losing history: dry-run by default, round-trip
and sidecar verification, INDEX/LATEST reference rewrite, then the plain object
and its sidecar move to `_trash/<run_id>/` (purge stays separate).

```bash
scripts/bundle_reencrypt.sh            # dry-run through systemd, no secrets in the session
scripts/bundle_reencrypt.sh --apply    # owner only; report per object
```

- `reencrypt --apply` moves plain objects to `_trash`, so on S3 it uses
  `prune_key_env` (`S3_ADMIN`); dry-run uses the upload/read key.
- Units: `deploy/systemd/cryo-box-reencrypt.service` (dry-run) and
  `cryo-box-reencrypt-apply.service` (apply); both load credentials via systemd.
- After the run `scripts/bundle_inventory.sh` must report 0 plain bundles;
  restore/drill of the affected snapshots is green.
- A failed object leaves the plain bundle in place; a retry verifies the
  already uploaded `.bundle.7z` and finishes metadata and `_trash`.

---

## 7. Restore

```bash
bh restore example-app --dest /tmp/restore --check
# the restore directory must be on ext4 (not 9p/drvfs): permissions, case, speed
```

Under the hood: read `LATEST` → download the `files[]` objects (all layers +
the bundle) with a sidecar for every `.7z` → `sha256sum -c` → safe name
checks → `7z x -p` into `tree/` → for `repo_*.bundle.7z` unpack it, follow the
incremental chain via prerequisite hashes in the headers (base bundles come
from the same target with their own sidecar and versioned passphrase),
`git clone` the full bundle then `git fetch`/`reset --hard FETCH_HEAD` each
increment (a legacy plain bundle clones directly) → `check_cmd` in `tree/`
(with `--check` or `bh drill`).

Manually, if the CLI is unavailable:

```bash
rclone copy mail:My-AI-Projects/example-app/LATEST.json /tmp/
rclone copy mail:My-AI-Projects/example-app/<snapshot>.7z /tmp/
sha256sum -c <snapshot>.7z.sha256
7z x <snapshot>.7z -o/tmp/restore/tree
7z x repo_<sha7>.bundle.7z -o/tmp/restore/bundle
# type the password at the prompt; do not use -p<pwd> — it is visible in ps
cd /tmp/restore && git clone bundle/repo_<sha7>.bundle repo
# a legacy snapshot: git clone repo_<sha7>.bundle repo
```

Project secrets (`.env`, `.certs`) are not inside the archive — restore them
from the password manager.

**One writer per target.** `project_lock` is host-local and does not protect
a shared bucket/WebDAV. Never run two `bh run`/`bh prune` for one project
from different machines at the same time. The engine additionally re-reads
INDEX after writing and does not "re-young" LATEST when the snapshot belongs
to someone else; sharding into `index/<run_id>.jsonl` is deferred until a
second writer appears (D-036).

---

## 8. Drill

```bash
bh drill example-app                 # download + sha256 + extract + check_cmd
bh drill example-app --no-check      # without check_cmd
bh drill example-app --target s3 --json
scripts/drill.py --project example-app --light --all-targets --skip-local --json
```

| Type | Frequency | What it checks |
|---|---|---|
| light (`scripts/drill.py --light`) | weekly/monthly, in CI | `LATEST` parsed and sanitized, every archive downloaded and matched against its sidecar, the main archive also against the `sha256` anchor from `LATEST`, the bundle found (for a git project) and matched against its sidecar; the encrypted bundle is **not** decrypted |
| deep (`bh drill` / `drill.py --deep`) | monthly/quarterly, locally | the archive is extracted, the bundle is decrypted and cloned, `check_cmd` passes |

The light check **does not need** `ARCHIVE_PASSPHRASE`: the encrypted
`repo_<sha7>.bundle.7z` is authenticated by its sidecar, and its contents are
verified only in deep mode. Light still downloads archives in full — sha256
is computed over the bytes; "light" only means no decryption.

For a git project (`include` contains `.git`) a missing bundle in `LATEST`
and on the target is red, not a pass: otherwise deleting the bundle line from
`LATEST` would give a false green. `--all-targets` checks every enabled
target, not just the first successful one; CI uses
`--all-targets --skip-local` because the runner has no owner disk.
`--light --check` is rejected: `check_cmd` runs only after a deep restore, so
`drill.py --deep` executes it only with an explicit `--check` (in `bh drill`
the check is on by default).

The full upload → verify → prune → delete path is exercised by
`scripts/canary.py` or `scripts/lab-canary.sh`; CI does not run it — it needs
the delete key and the passphrase (D-041).

If layer C (corpus) is enabled, deep-drill **reconciles the rebuild against
the stored C**: a divergence means pipeline degradation, WARN.

Results go into `lessons.md`/`review.md`: date, RTO, what broke.

---

## 9. Troubleshooting

| Symptom | Cause | What to do |
|---|---|---|
| `SKIP: no secrets` | no `secrets.env` | fill it in, `chmod 600` |
| `SKIP: no 7z/rclone` | not installed | §1.1 |
| Mail `403` | expired app password | reissue it, update the env |
| S3 `SignatureDoesNotMatch` | key/endpoint/region | `bh doctor`, check the provider console |
| `ETag != MD5` | multipart (file > cutoff) | check `--s3-upload-cutoff 5G` |
| Slow (>10 min) | link/9p | `--bwlimit`, run natively |
| `dead` in the queue | 3 failed attempts | `bh queue`, read the log, retry manually |
| prune refuses | guard (72 h / <3) | this is normal, look at `bh prune <project> --json` (dry-run by default) |
| `7z: Cannot open encrypted archive` | missing/wrong password | check the PM, verify `ARCHIVE_PASSPHRASE` |
| Telegram silent | the bot never got `/start` | send the bot `/start` |
| S3 quota > 80 % | storage growth | GC the layers, raise the plan |

Logs: `~/.cache/cryo-box/logs/<project>-YYYYMMDD.jsonl`, status:
`~/.cache/cryo-box/state/last_run.json`.

---

## 10. Maintenance and rotation

| Period | Action |
|---|---|
| weekly | glance at the digest, the queue, quotas |
| monthly | `scripts/drill.py --light --skip-local` (CI), `bh prune` dry-run |
| quarterly | **a real login to Mail** (anti-inactivity), `drill --deep`, a review of keys and collaborators |
| every 90 days | rotation: S3 keys, the Mail app password, the dispatch token |
| yearly | the passphrase (new snapshots — the new password; old ones live out their retention) |
| on an incident | revoke the key, check logs, rotate, write the lesson |

**Traffic:** typically < 1–3 GB/month (push + the monthly read-back), budget
10 GB; a full restore is 15–25 GB — one-off. On Beget/Reg traffic is
unmetered.

---

## 11. Failure scenarios

| Scenario | Actions |
|---|---|
| **Passphrase lost** | cloud copies are unreadable; check the paper copy/PM; if none — use the unencrypted cold copy on disk (if enabled), otherwise the data is gone |
| **S3 key compromised** | revoke, issue a new one, check logs, check `versioning` (objects intact) |
| **GitHub compromised** | revoke dispatch/RO keys, check workflows, re-enable 2FA |
| **Laptop dies** | restore on a new machine: `bh restore` from Mail, secrets from the PM |
| **Mail blocked** | S3 remains; `watch` will see Mail staleness; switch the primary to S3 |
| **S3 unavailable** | Mail remains; 🟡, redelivery after recovery |
| **Disk not connected** | `skip`, not an error; the clouds keep working |
| **GitHub unavailable** | copies keep flowing, CLI alerts work; `watch` goes blind → run `bh status` manually once a week |
| **Worker died** | the 30-min lease returns the job to the queue; `bh queue` shows an overdue `running` |

---

## 12. External copy

Two different mechanisms must not be confused:

- **the registry disk target** (`targets: [..., disk]`) — a fast local copy
  in a directory from `registry.yaml`; it may sit on an ordinary (fixed)
  volume and is **not** the external copy. `bh doctor` prints its path and
  volume type and warns when it is not removable.
- **the external D: copy** — a separate task-closure ritual through
  `scripts/backup_disk.sh`; only this one proves a copy exists outside the
  machine.

The last step of closing a task:

```bash
./scripts/backup_disk.sh
```

The script works only inside `/mnt/d/My-AI-Projects`; it neither reads nor
lists other `D:` directories. For another project:

```bash
CRYO_BOX_PROJECT_NAME=example-app CRYO_BOX_SOURCE=/path/to/project \
  ./scripts/backup_disk.sh
```

The script creates the project folder inside `My-AI-Projects` and never
overwrites someone else's non-empty folder: the copy must contain
`pyproject.toml` or the `.cryo-box-mirror` marker the script itself writes.
In production `/mnt/d` must be a real mount point: a stub directory on the
root filesystem looks like a "disk" after an unmount and yields a fake
external copy. If there is no mount point, no disk or no root folder —
`SKIP`, exit 0. The disk may be unplugged at any moment: a vanished disk is
also `SKIP`, not an error; the next run catches the copy up. The copy is
incremental and verified by a dry-run with no changes.

---

## 13. Changing documentation and code

- Documents are the canon; code follows them.
- An architecture change is a separate commit in `docs/` + a record in
  `review.md` §5.
- A `registry.yaml` schema change ships with a migration and an update of
  `registry.example.yaml`.
- Before a release — run `bh doctor` + tests T1–T22 + one restore.

---

## 14. Scheduled market review (`bh review`)

A read-only headless run on a schedule: price snapshot → check screens → short
recommendation to Telegram. No orders are placed and project files are not
changed; names, tickers and limits live only in a config outside git.

### 14.1 Configuration

A name-free example is `deploy/reviews/review.example.yaml`. The real config is
`~/.config/cryo-box/reviews/<job>.yaml` (`0600`, directory `0700`); it is
trusted code (`context_command`, `agent.command`). Paths are absolute.

```yaml
name: <job>
project_dir: /abs/project
prompt_file: /abs/prompt.md
context_command: python3 work/review_context.py   # read-only stdout
agent: {command: <agent>, model: <provider/model>, timeout_min: 20}
quotes:
  source_priority: [moex_iss]
  ticker_map: {<T>: {board: TQBR, secid: <SECID>}}
  max_age_min: 30
  ca_bundle: /abs/corp-root.pem   # CA under TLS interception
delivery: {channel: telegram, title: <title>}
schedule:
  timezone: Europe/Moscow
  catchup_window_h: 24
  until: 2027-01-05
  slots:
    - {at: "2026-12-11 19:00", mode: full}
    - {at: "19:00", mode: silent}
state_dir: /abs/.local/state/cryo-box/reviews/<job>
```

`bh review <job> --check` validates absolute paths, duplicate slots, non-empty
`agent.model`, prompt presence, aware TZ and `until`.

### 14.2 Prices and freshness

The default source is MOEX ISS (stdlib, no token). Actionable only if
`trade_date == today`, `age <= max_age_min`, `TRADINGSTATUS in {T, C}`;
otherwise the ticker is `no_data` (`stale|holiday|closed`) and gets no
recommendation. TLS behind a corporate proxy — `quotes.ca_bundle`;
`allow_insecure` is only a temporary fallback (MITM risk). Manual snapshot:

```bash
uv run python scripts/market_prices.py --config ~/.config/cryo-box/reviews/<job>.yaml
```

At the 19:00 MSK slot, if `TRADINGSTATUS=closed`, move it to 18:45/19:10.

### 14.3 Running and exit codes

```bash
bh review <job> --check
bh review <job> --dry-run --at <ISO>          # text without sending
bh review <job> --mode full|silent --force    # manual run
bh review tick [--config DIR] [--dry-run]     # all due slots
```

`0` — success/silence; `2` — failure; `3` — config; `4` — not delivered.
`--force` ignores the ledger; dedup by `message_sha256` (10 min) still applies.

### 14.4 Delivery

Telegram (`TG_BOT_TOKEN`, `TG_CHAT_ID` from `secrets.env`; the child never sees
them). `full` always sends (including "no action" and failure), `silent` only on
`ACTIONABLE: yes` or a failure. Sentinel lines are stripped. An empty channel on
`full` is not-delivered (exit `4`).

### 14.5 Schedule (systemd)

`deploy/systemd/cryo-box-review.{service,timer}`: a oneshot `bh review tick`
every 10 minutes (`Persistent`), PATH with `%h/.opencode/bin`, HOME/XDG,
optional `secrets.env`.

```bash
scripts/install-systemd.sh --enable-review-timer   # owner only
systemctl --user start cryo-box-review             # one tick
journalctl --user -u cryo-box-review -n 40
```

Without `--enable-review-timer` the timer is not enabled; with no due slot
opencode does not run.

### 14.6 Ledger and diagnostics

- Ledger `<state_dir>/<slot>.json` (`0600`): `slot`, `mode`, `source`,
  `freshness`, `actionable`, `data_status`, `cost_usd`, `delivered`,
  `message_sha256`, `error`; a delivered slot is not re-sent.
- Logs `logs_dir()/reviews/<job>/<slot>.log` (ext4, after `redact`).
- A miss is caught up within `catchup_window_h` with a late-run note; `until`
  stops slots.
- `exit 4` → check `TG_*`; `exit 3` → `--check`; TLS/403/timeout →
  `ca_bundle`; no price → `no_data`, never invent one.
