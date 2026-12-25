# cryo-box

**Encrypted, verifiable snapshots for every project you cannot afford to lose.**

[![ci](https://github.com/ivbbest/cryo-box/actions/workflows/ci.yml/badge.svg)](https://github.com/ivbbest/cryo-box/actions/workflows/ci.yml)
[![license](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![python](https://img.shields.io/badge/python-3.12%2B-blue.svg)](pyproject.toml)

**Landing page:** https://ivbbest.github.io/cryo-box/ · **Docs:** [docs/overview.md](docs/overview.md) · **Русский:** [README.ru.md](README.ru.md)

`cryo-box` takes a snapshot of a project, encrypts it (7z AES-256, encrypted
file names), publishes it to two independent clouds and optionally an external
disk, then proves later that it is still intact. *cryo* — a frozen state,
*box* — the container the snapshots live in.

A backup you never restore is a hope. Here every snapshot is a verifiable
artifact: a ciphertext hash, a sidecar, a manifest anchor, an encrypted git
bundle and a restore drill.

## Why

- **Backups fail silently.** The dangerous failure is not a red error, it is a
  green log while nothing has been uploaded for three weeks.
- **A file size is not a proof.** Bit rot, a truncated upload and a replaced
  object all look fine until you try to restore.
- **Deletion is more dangerous than upload.** One wrong `rm` on a bucket can
  remove the only copy of the only good snapshot.

`cryo-box` is built around those three sentences.

## What it does

- **Scan** a project with include/exclude rules and a secret pre-check that
  aborts on `.env`, keys and certificates.
- **Encrypt** into one self-contained `.7z` (AES-256, `-mhe=on`, so even file
  names are hidden) with a count-check on the result.
- **Publish** to a WebDAV target (capacity, history) and an S3-compatible
  bucket (strict verification via ETag), plus an optional local disk target.
- **Verify** every object by `sha256` from its sidecar and by the anchor in
  `LATEST.json`; optional byte-for-byte download check for large objects.
- **Keep history** with GFS retention (daily/weekly/monthly), `keep_min`, a
  freshness guard, `_trash` and dry-run by default.
- **Restore** into quarantine, verify names and hashes, then run your own
  `check_cmd` on the restored tree.
- **Queue** many projects in SQLite, drain with several `bh worker` processes,
  retry transient failures and keep a heartbeat.

## 60-second demo

No cloud account, no Docker: the lab starts local S3 and WebDAV servers with
`rclone serve`.

```bash
git clone https://github.com/ivbbest/cryo-box.git
cd cryo-box
uv sync --locked --all-groups

export CRYO_BOX_CACHE=/tmp/cryo-box-demo   # keep the demo out of your real state
./scripts/lab-local.sh
./scripts/lab-canary.sh
./scripts/lab-demo.sh
./scripts/lab-down.sh
```

`lab-canary.sh` runs the full path against the lab and prints one line:

```json
{"status": "green", "target": "s3", "snapshot": "canary_20261116T114703Z_g0000000",
 "prune": "dry-run", "deleted": true, "cleanup_errors": []}
```

That is upload → `sha256` verify → anchor check → prune dry-run → deletion of
its own canary object. Real projects are never touched.

`lab-demo.sh` repeats the path on a readable subject: `lab/demo-project/` is a
small repository built with an AI assistant (brief, `AGENTS.md`, one module,
its own tests). The script snapshots it, reads `LATEST.json` back from the
target, then drills a restore in a temporary quarantine and runs the project's
own `check_cmd` — its unit suite — on the restored tree.

Requirements: Linux or WSL2, Python 3.12+, `uv`, `7z`, `rclone`, `git`.

## Point it at your project

```bash
cp registry.example.yaml registry.yaml
# edit: project path, include/exclude, targets
uv run bh doctor  --config registry.yaml
uv run bh scan    my-app --config registry.yaml --explain
uv run bh run     my-app --config registry.yaml
uv run bh status  --config registry.yaml
```

Credentials live in a `0600` environment file outside the repository
(`~/.config/cryo-box/`); the engine checks their presence and never prints
values. The variable names and the full runbook are in
[docs/operations.md](docs/operations.md).

## How it works

```mermaid
flowchart LR
    CLI["bh CLI"] --> Core["cryo_box core"]
    Core --> Registry[("registry<br/>outside git")]
    Core --> State[("SQLite state")]
    Core --> Staging["ext4 staging / outbox"]
    Core --> Archive["7z AES-256<br/>+ encrypted names"]
    Core --> Bundle["encrypted git bundle"]
    Archive --> Transport["rclone"]
    Bundle --> Transport
    Transport --> Mail[("WebDAV")]
    Transport --> S3[("S3 bucket")]
    Transport --> Disk[("external disk")]
    Core --> Logs["JSON logs"]
```

Each snapshot produces an archive, its sidecar, a manifest entry and (for git
projects) an encrypted `repo_<sha7>.bundle.7z`. `LATEST.json` points at the
newest verified snapshot; `INDEX.jsonl` keeps the full list.

## Guarantees and how they are checked

| Guarantee | Mechanism |
|---|---|
| Content is encrypted | 7z AES-256 + `-mhe=on`; passphrase is never an argument, only stdin |
| The object is intact | `sha256` sidecar, compared on download; `LATEST` anchor compared on every status/drill |
| Nothing was silently replaced | `INDEX` listing compared with the target (`divergence`) |
| Deletion cannot run away | GFS plan, `keep_min`, freshness guard, `_trash`, `--apply` requires confirmation |
| Restore actually works | Restore into an ext4 quarantine, then your `check_cmd`; light drill from CI, deep drill locally |
| Missing credentials do not corrupt | A target failure degrades the run; `skip`/`retry` semantics, outbox catch-up |

## CLI

| Command | Purpose |
|---|---|
| `bh doctor` | environment, tools, secrets presence, target types |
| `bh validate` | registry schema and target checks |
| `bh scan` | what would be archived, why; secret pre-check |
| `bh run` | snapshot one project and publish to its targets |
| `bh status` | last runs and queue counters (`--remote` reads targets) |
| `bh restore` | download, verify and unpack into quarantine |
| `bh drill` | re-verify existing snapshots (`--deep` for full restore) |
| `bh prune` | GFS plan; dry-run unless `--apply --yes` |
| `bh catch-up` | enqueue every project that changed |
| `bh queue` / `bh worker` | inspect and drain the SQLite queue |

## What it is not

- **Not a sync tool.** It takes point-in-time snapshots, it does not mirror edits.
- **Not a deduplicating engine.** No restic-style chunks; a snapshot is a
  self-contained archive. That trade-off is deliberate for projects up to a
  few hundred MB.
- **Not Windows-native.** It needs `fcntl`, ext4 staging and bash helpers; use
  WSL2 or Linux.
- **Not a cluster.** One writer per target; sharding and distributed locks are
  out of scope.
- **No auto-repair agent.** A failing target is reported and retried, never
  "fixed" by deleting history.

## Status

v0.2.0, early but usable: the engine, transport, retention, restore, queue and
workflows are covered by 345 tests, including end-to-end runs against a local
S3/WebDAV lab. Interfaces may change before v1.0. Release notes:
[docs/releases.md](docs/releases.md).

## Documentation

The core design docs are available in English:

- [docs/en/overview.md](docs/en/overview.md) — architecture, components, roadmap
- [docs/en/security.md](docs/en/security.md) — threat model and hard rules
- [docs/en/operations.md](docs/en/operations.md) — install, commands, drills, troubleshooting
- [docs/en/owner-guide.md](docs/en/owner-guide.md) — reproduce the setup from zero

More design docs are currently in Russian (English translation is on the
roadmap):

- [docs/overview.md](docs/overview.md) — architecture, components, roadmap
- [docs/architecture.md](docs/architecture.md) — principles and decisions
- [docs/spec.md](docs/spec.md) — registry, pipeline, retention, restore
- [docs/operations.md](docs/operations.md) — install, commands, drills, troubleshooting
- [docs/security.md](docs/security.md) — threat model and hard rules
- [docs/options.md](docs/options.md) — alternatives and costs

## Contributing, security, license

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).
MIT — [LICENSE](LICENSE).
