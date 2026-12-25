# Security: secrets, keys, hard rules

**as_of:** 2026-11-04. Answers to "where to keep secrets", "vault or env",
"what is absolutely forbidden".

> English translation of [docs/security.md](../security.md); the Russian
> original stays canonical. If the two ever diverge, trust the original.

---

## 1. Threat model

| Threat | Likelihood | What protects |
|---|---|---|
| GitHub scanners look for keys in public/private repos | high | push protection, gitleaks, secrets outside git |
| Laptop theft | medium | no plaintext keys on disk, password manager, 2FA |
| GitHub account compromise | medium | 2FA, fine-grained tokens, minimal permissions |
| Malicious dependency/action | medium | SHA pinning, minimal `permissions` |
| Our own bug (prune deleted too much) | medium | guard, dry-run, `_trash`, versioning |
| Leak through logs/artifacts | medium | masking, ban on data-carrying artifacts |
| Insider/collaborator | low | private repo, environments with review |
| Cloud compromise | medium | the tree **and `repo_*.bundle.7z`** are encrypted before upload, a second copy exists; plain legacy bundles are re-encrypted by T-BUNDLE-2 (§3.5) |

**Private names in git (T-SEC-3-06, D-056).** The private history and commits
may contain registry project names; that history is never published. The public
mirror is built by an allowlist export, and its marker guard rejects private
names, owner paths and tokens. Rewriting history was rejected: it is
irreversible and breaks already published git bundles; privacy of the source
repository plus the export guard is the compensation.

---

## 2. Secret inventory

| Secret | Where it lives | Who uses it | Rotation |
|---|---|---|---|
| `ARCHIVE_PASSPHRASE` | PM + paper + `secrets.env` | CLI | yearly |
| `MAIL_APP_PASSWORD` | PM + `secrets.env` | CLI (write) | 90 days / on suspicion |
| `MAIL_APP_PASSWORD_RO` | PM + Actions secrets | GitHub `watch`/`drill` (read) | 90 days |
| — | *Mail offers no scopes: "RO" is a separate app password for revocation/rotation, not a real permission limit* | — | — |
| `S3_RW_KEY/SECRET` | PM + `secrets.env` | CLI | 90 days |
| `S3_RO_KEY/SECRET` | GitHub Actions secret | `watch`, `drill` | 90 days |
| `S3_ADMIN_KEY/SECRET` | PM + `secrets.env`, **local only** | `prune`, `reencrypt --apply` | 90 days |
| `TG_BOT_TOKEN` | PM + `secrets.env` + Actions secret | CLI, `watch` | on leak |
| `GH_DISPATCH_TOKEN` *(optional)* | PM + `secrets.env` | CLI | 90 days, one repository |
| `OPENCODE_API_KEY` *(optional)* | GitHub Actions secret | agents | as needed |

**Rule:** one key per purpose. A single "universal" key is forbidden.
`bh run` uses `upload_key_env` (no DeleteObject), `bh prune` and
`bh reencrypt --apply` use `prune_key_env` (admin, DeleteObject for `_trash`);
these are different target env
variables.

---

## 3. Where to store: four levels

| Level | What | Pros | Cons |
|---|---|---|---|
| **1. Password manager** (KeePassXC / Bitwarden) | the source of truth, master copy | offline/encrypted, history, no sharing | a human is needed to hand out secrets |
| **2. Local env file** `~/.config/cryo-box/secrets.env` (0600) | for automation | simple, works offline | a file on disk; must never be backed up |
| **3. GitHub Actions secrets** (+ Environments) | for CI | encryption, log masking, audit | GitHub sees the values at use time |
| **4. Provider keys** | S3/Mail | least privilege on the service side | requires discipline |

**Recommendation for this project:** PM as the truth → `secrets.env` 0600 on
the machine → Actions secrets read-only only → provider keys with minimal
permissions.

**Why not inside the repository:** even with `.gitignore` and `0600` the file
lives in the working tree, gets into `rsync`/archives/screenshots and is easy
to commit by mistake. `~/.config/cryo-box/` is outside any git tree.

### 3.1 The WebDAV provider's app password — exactly where

1. **Primary storage:** the password manager (entry "WebDAV — app password —
   cryo-box").
2. **For automation:** `MAIL_APP_PASSWORD=` in
   `~/.config/cryo-box/secrets.env`, `chmod 600`.
3. **For rclone:** the password in `rclone.conf` is stored **obscured** —
   that is reversible encoding, not encryption. Therefore:

```bash
# do not put the password into rclone.conf at all:
export RCLONE_CONFIG_MAIL_TYPE=webdav
export RCLONE_CONFIG_MAIL_URL=https://webdav.example.com/
export RCLONE_CONFIG_MAIL_VENDOR=other
export RCLONE_CONFIG_MAIL_USER=you@example.com
# Never pass the password as an argv (it is visible in ps). rclone obscure -
# reads it from stdin; the obscured value is reversible, so treat it as secret.
export RCLONE_CONFIG_MAIL_PASS="$(printf '%s\n' "$MAIL_APP_PASSWORD" | rclone obscure -)"
rclone --config /dev/null lsd mail:
```

Pros: neither a password-bearing `rclone.conf` nor a plaintext password is
ever on disk — only `secrets.env` (600) and process variables.
Con: `rclone obscure` is reversible, so `secrets.env` must still be protected
as a secret.

**A simpler alternative:** `rclone config` →
`~/.config/rclone/rclone.conf` with `chmod 600`, excluded from backups and
syncs. Acceptable, but the file itself is a secret.

**What you must not do:** put `rclone.conf` or the password into the project
repository, `registry.yaml`, the Docker image, CI artifacts, issues or
screenshots. When the password changes, revoke the old one in the provider's
web interface.

### 3.2 Filesystem: ext4 versus 9p/drvfs

- Secrets (`secrets.env`, passphrase) live only on ext4 (`~/.config/cryo-box`,
  `0600`) — there `chmod` works and `bh doctor` can verify it.
- On a 9p/drvfs volume (a Windows disk mounted into WSL; `/mnt/d` is the
  example) without the `metadata` option: `chmod` does nothing, every file
  reports `0777`, and real access is governed by the volume's Windows ACL.
  So `0777` here means "the mask is not expressed", not "everyone has access".
- A consequence that is already in force: no secret values and no
  secret-bearing `registry.yaml` live on a 9p volume. `registry.yaml` contains
  only paths and env-variable names (M-026) and is hard-excluded from git and
  snapshots.
- To check the actual picture:
  ```bash
  stat -c '%a %n' ~/.config/cryo-box/secrets.env   # expect 600
  mount | grep ' /mnt/d '                          # 9p/aname=drvfs
  powershell.exe -NoProfile -Command "icacls '<repo>'"   # volume ACL
  ```
- If you need it stricter (by owner decision only, never by an agent):
  1. `icacls '<repo>' /inheritance:r /grant:r "$env:USERNAME:(OI)(CI)F" /T`
     — access for the current Windows account only; first save
     `icacls ... > acl-backup.txt` and make sure other accounts you need do
     not lose access.
  2. Enable metadata in `/etc/wsl.conf`:
     `[automount]` → `options = "metadata,umask=22,fmask=11"`, then
     `wsl --shutdown` — this changes permissions on the whole 9p volume and
     can break other tools; not recommended by default.
  3. Move `registry.yaml` to ext4 (a symlink from the repository to
     `~/.config/cryo-box/registry.yaml`, `chmod 600`) — then the owner's paths
     are invisible to other Windows accounts too. Requires owner confirmation:
     the location of the single source of paths changes.

### 3.5 `git bundle` inside a snapshot — encrypted since T-BUNDLE-1

Git history no longer leaves the machine in plaintext: after
`git bundle create` the pipeline packs it into `repo_<sha7>.bundle.7z`
(AES-256 + `-mhe=on`, same `ARCHIVE_PASSPHRASE`) and deletes the plain bundle
from the outbox before publication. `LATEST.files`, `INDEX.files` and the
manifest carry the new name (`extras[].kind = git-bundle-encrypted`);
restore/drill/prune also read legacy `repo_<sha7>.bundle`, so old snapshots
still restore.

The emergency switch `defaults.bundle_encryption: "plain"` restores the old
behaviour only for the duration of diagnostics; `bh validate` prints a
warning and `--strict` fails. A rollback is not the norm: snapshots taken in
this mode contain open history again.

Residual risk: **already published** plain bundles: the 2026-12-01 inventory
found 120 `repo_*.bundle` objects in 9 projects — all referenced by live
`INDEX.jsonl` entries, 0 orphans, no encrypted twins; no new ones appeared over
the previous two weeks. That is T-BUNDLE-2: re-encrypt into
`repo_<sha7>.bundle.7z` (dry-run by default, round-trip and sidecar
verification, INDEX/LATEST reference rewrite, then the plain object and its
sidecar move to `_trash/<run_id>/`; purge stays separate). The tool is
implemented, but running it on real targets and any deletion happen only with
owner confirmation (invariants 3 and 8). Until T-BUNDLE-2 completes, an
account compromise still reveals the old history.

---

## 4. Vault: do we need it

**What HashiCorp Vault brings:** dynamic secrets (short-lived credentials),
leases and auto-renewal, centralized audit, revocation, transit encryption,
PKI.

**What it costs:** a separate server (another VDS), unsealing (Shamir keys),
a storage backend, updates, HA, monitoring. And most importantly — **it sits
on the critical path**: if Vault is unreachable, the backup does not start.

**Why not now:**
1. One user and one runner — there is nobody to hand dynamic secrets to.
2. The killer feature (STS/dynamic credentials) requires S3-provider support;
  Russian providers usually do not offer it.
3. Vault is one more failure point right in front of the backup. The invariant
  "the core runs without a platform" forbids it.
4. Cost/complexity exceeds the risk it covers.

**When it is justified:** a team of ≥3, dozens of services, audit/compliance
requirements, dynamic database credentials.

**If you want to try it:** `docker run --cap-add=IPC_LOCK
-e VAULT_DEV_ROOT_TOKEN_ID=root -p 8200:8200 hashicorp/vault server -dev` —
a learning stand, not production.

**A middle ground if secrets need versioning:** **SOPS + age** — the secret
file is encrypted and committed, the age key lives in the PM. Safe for a
repository, no server needed.

---

## 5. Permission matrix (least privilege)

| Key | Allowed | Forbidden |
|---|---|---|
| `S3_RW` (the machine) | `PutObject`, `AbortMultipartUpload`, `ListBucket`, `GetObject` | `DeleteObject`, `DeleteObjectVersion`, changing the policy |
| `S3_ADMIN` (prune and reencrypt `--apply`) | + `DeleteObject` | changing bucket policy/versioning |
| `S3_RO` (GitHub) | `GetObject`, `ListBucket` | everything else |
| Mail app password | WebDAV into its own folder | the account's main password |
| `GH_DISPATCH` | `repository_dispatch` in one repository | access to code, issues, settings |

**Alternative to a dispatch token:** the client writes a heartbeat into S3 and
GitHub `watch` reads it. Then the machine holds **no GitHub token at all** —
a smaller attack surface.

---

## 6. Absolutely forbidden

1. ❌ **Committing keys to Git** — even into a private repo. Scanners find
  them in seconds, history keeps them forever.
2. ❌ Secrets in `Dockerfile`, `docker-compose`, configs, examples, tests.
3. ❌ Root/admin account keys for everyday tasks. Only a service key with
  minimal permissions on a specific bucket/folder.
4. ❌ One key for all projects and all operations.
5. ❌ Secrets in logs, artifacts, issues, screenshots, error messages.
6. ❌ Secrets inside backup archives (pre-check → ABORT).
7. ❌ Public buckets and public links to archives.
8. ❌ `pull_request_target` with secrets and checkout of untrusted code.
9. ❌ Disabling secret scanning / push protection "so it stops getting in the
  way".
10. ❌ `export SECRET=...` in an interactive shell history; only an env file
  or `read -s`.
11. ❌ Credentials in URLs (`https://user:pass@host`).
12. ❌ The same password on different providers.
13. ❌ Lifetime keys with no rotation date.
14. ❌ "Temporary" exceptions without a deadline and an owner.
15. ❌ Backing up secrets to the cloud. Offline only (PM + paper).
16. ❌ Running an agent with write/delete rights on production storage.
17. ❌ **Presigned URLs** and public links to archives — a temporary bypass of
  the whole ACL model.
18. ❌ An agent without a **spending cap** at the model provider — a loop can
  cost money.
19. ❌ `export`/`echo` of a password in an interactive history — use
  `set +o history` around the commands or `read -s`.
20. ❌ Disabling `actionlint`/`gitleaks --redact`/SHA-allow-listed actions
  "to make CI faster".

---

## 7. Technical barriers

- **gitleaks** in pre-commit and in CI (`--redact`), configured by
  `.gitleaks.toml`.
- **GitHub secret scanning + push protection** — enable on the public repo
  before the first release; unavailable on a private Free plan (403 on
  `security_and_analysis`, verified 2026-11-18, `docs/github.md` §8). The
  compensation is local gitleaks (`tree`, `staged`, `history`) and in CI, and
  the config also scans `*.example` files.
- **Scanner canaries** — `tests/test_secret_scanning.py` (outside the public
  export): synthetic AWS/GitHub/Slack values must turn the scan red, and the
  output must not print them (`--redact`). The AWS example from gitleaks' own
  documentation, which sits in the built-in rule allowlist, is useless as a
  check: the scanner stays silent on it and such "green" proves nothing —
  there is a separate test for that. No literal is quoted here on purpose:
  `docs/` is part of the public export and the marker guard of
  `scripts/export_public.py` would trip on it.
- `.gitignore` + `opencode.json` deny for `secrets.env`, `.env*`, `*.pem`,
  `.certs/`.
- In workflows: `persist-credentials: false`, actions pinned by SHA, minimal
  `permissions`, `timeout-minutes`, `concurrency`.
- In logs: `rclone --log-level INFO` (never `--dump`), token masking,
  `set +x` around secret commands.
- `repo_*.bundle.7z` is created before publication and verified as an AES
  archive; a plain bundle ends up neither in the outbox after encryption nor
  on a target.
- `LATEST.json` from a target is untrusted input: `sanitize_latest()` lets
  through only whitelisted fields in a verified shape; issue/Telegram bodies
  get the JSON inside a code block.
- `INDEX.jsonl` is re-read and reconciled after every write (line count + the
  last `snapshot`); `touch_latest` does not write when the snapshot belongs to
  someone else. One writer per target is a requirement.
- Objects larger than `defaults.verify_download_bytes` are proven with
  `rclone check --download`, not with a multipart ETag.
- A second scan runs after archiving: if `tree_hash` changed — red, no
  publication, the outbox is kept.
- Secret files are created atomically with mode `0600` (`write_private`), with
  no `umask` window.
- `bh status --remote` prints the target path; `bh doctor` warns when a
  `disk` target is not on a removable volume and is not the external D: copy.
- Inside the archive path: a path pre-check + a listing scan (`7z l` locally,
  before encryption) → ABORT on a match.
- Integrity is anchored: `LATEST.sha256` ↔ the main archive's sidecar, plus a
  sidecar for every bundle (`repo_*.bundle.7z` and legacy `repo_*.bundle`); a
  swapped "object+sidecar" pair on a single target no longer passes silently.
- Restore accepts only fully encrypted archives (`Encrypted = +`, `7zAES`);
  `check_cmd` gets a scrubbed env without provider keys and the passphrase.
- Every snapshot object is verified against its sidecar: archives via
  `verify_sidecar` plus the `sha256` from `LATEST.json`, bundles
  (`.bundle.7z`/legacy `.bundle`) via their own `.sha256` (restore and
  light-drill). The manifest anchor is therefore not "self-conditioned".
- 7z receives the passphrase through a stdin-prompt, not `-p<pass>`; the
  password is invisible in `ps`/`/proc/<pid>/cmdline`.
- Secrets and `registry.yaml` never live on 9p/drvfs: `chmod` does not work
  there, access is a Windows ACL; secrets are ext4 `0600` only (§3.2).
- `production` environments with required reviewers for workflows holding
  production keys.
- **Actions allow-listed by SHA**, `dependabot` + `pip-audit`, `GITHUB_TOKEN`
  with minimal permissions, never `write-all`.

---

## 8. Rotation and incidents

**Planned:** 90 days — S3 keys, the Mail app password, the dispatch token;
once a year — the passphrase.

**Passphrase rule:** a new password applies to new snapshots only; old ones
stay under the old one (`pass_v` in the manifest); keep at most 2 versions;
once a year run a "re-open drill": open the oldest archive with the
current/documented password. When rotating, also reissue the app passwords and
S3 keys (they are unrelated, but the rotation is synchronized).

Rotation also covers `repo_*.bundle.7z`: bundles of new snapshots are
encrypted with the current passphrase, old bundles open only with theirs. Do
not delete an old passphrase until the retention/restorability of legacy
snapshots expires; the new `pass_v` lands in the manifest exactly as it does
for the tree.

**On a leak:**
1. Revoke the key at the provider immediately.
2. Issue a new one, update the PM and `secrets.env`/Actions secrets.
3. Check access logs (S3/Mail/GitHub) for anomalies.
4. If the passphrase leaked — treat cloud copies as compromised: re-archive
  what matters, delete the old after verification.
5. Record the incident in `lessons.md`/`decision_log.md` (never with secret
  values).

**Quarterly hygiene check:** `gitleaks detect --no-git`, a key review at the
providers, a collaborator review of the repository, verification that old
keys are revoked.

---

## 9. Checklist before the first run

- [ ] PM created, master password ≥ 20 characters, 2FA.
- [ ] `secrets.env` is 0600, outside git, on the deny list.
- [ ] S3 keys: rw / ro / admin — separate, permissions verified.
- [ ] Push protection and secret scanning enabled.
- [ ] gitleaks passes on the current tree.
- [ ] The repository contains no `.env`, keys or tokens (verified with
  `git log -p | grep`).
- [ ] Agents (if enabled) — read-only, owner-only, `share: false`.
- [ ] The rotation plan is written down with dates.
