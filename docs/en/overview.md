# cryo-box: architecture overview and roadmap

> Public overview. This document contains no project names, owner paths,
> registry values, tokens, passwords or other secrets. It describes **how
> cryo-box is built**, which problems it solves and where it is heading.
>
> English translation of [docs/overview.md](../overview.md); the Russian
> original stays canonical. If the two ever diverge, trust the original.

## 1. What cryo-box is

`cryo-box` is an autonomous backup service for several projects. It takes
verifiable encrypted snapshots, publishes them to two independent cloud
targets and, optionally, to a local disk, keeps history with safe rotation
and can restore a snapshot into a quarantine directory.

The name: *cryo* — a frozen state, *box* — the container of snapshots.

The key idea: **a snapshot is not just an archive, it is a verifiable
artifact**. Every object has a hash and a sidecar, every snapshot has a
manifest, and the history lives in an encrypted git bundle. Restore and
drill check the entire chain.

## 2. The system as a whole

```mermaid
flowchart LR
    Owner["Owner / CI"] --> CLI["bh CLI"]
    CLI --> Core["cryo_box core"]
    Core --> Registry[("Project registry<br/>outside git")]
    Core --> State[("SQLite state")]
    Core --> Staging["ext4 staging / outbox"]
    Core --> Archive["7z AES-256 archive"]
    Core --> Bundle["Encrypted git bundle"]
    Archive --> Transport["rclone"]
    Bundle --> Transport
    Transport --> Mail[("WebDAV / Mail")]
    Transport --> S3[("S3-compatible bucket")]
    Transport --> Disk[("Local disk target")]
    Core --> Logs["JSON logs"]
```

What matters in this diagram:

- **the registry** is the single source of paths and targets; it is never
  committed;
- **staging/outbox** lives only on ext4: temporary archives and the
  redelivery queue;
- **two clouds** — independent copies at different providers;
- **the disk target** — a fast local copy, not a substitute for an external
  copy;
- **state** — SQLite: queue, leases, run history;
- **logs** — JSON with rotation, no secrets.

## 3. Components

```mermaid
flowchart TB
    subgraph CLI["CLI (Typer)"]
        bh["bh: validate, doctor, scan, run, status,<br/>restore, drill, prune, queue, worker"]
    end
    subgraph Core["Core (Python 3.12)"]
        scan["scan: include/exclude,<br/>secret precheck, tree hash"]
        archive["archive: 7z AES-256,<br/>count-check, safe names"]
        gitsnap["gitsnapshot: bundle create/verify"]
        manifest["manifest: sha256/md5,<br/>sidecar, manifest"]
        transport["transport: rclone,<br/>INDEX/LATEST, verify"]
        retention["retention: GFS, guard, _trash"]
        restore["restore: quarantine,<br/>verify, check_cmd"]
        queue["queue/worker: SQLite,<br/>lease, retry"]
        state["state/logs: SQLite, JSON logs"]
    end
    bh --> scan --> archive --> gitsnap --> manifest
    manifest --> transport
    bh --> queue --> transport
    bh --> restore
    bh --> retention
    transport --> state
    restore --> state
    retention --> state
```

| Component | Responsibility | What it does not do |
|---|---|---|
| `scan` | selects files, checks for secrets, computes `tree_hash` | does not read archive contents |
| `archive` | creates 7z AES-256 + `-mhe`, count-check | does not decide where to publish |
| `gitsnapshot` | creates and verifies git bundles | does not store the passphrase |
| `manifest` | sha256/md5, sidecar, manifest | does not push to clouds |
| `transport` | rclone, INDEX/LATEST, verify, outbox | does not know project names |
| `retention` | GFS, guard, `_trash`, dry-run | never deletes without `--apply` |
| `restore` | quarantine, chain verification, `check_cmd` | never writes over a working tree |
| `queue/worker` | queue, lease, retry, backpressure | never runs two jobs of one project |
| `state/logs` | SQLite, JSON logs, rotation | does not store secrets |

## 4. Snapshot lifecycle

```mermaid
sequenceDiagram
    participant O as Owner
    participant C as bh run
    participant S as scan
    participant A as archive
    participant G as git bundle
    participant M as manifest
    participant T as transport
    participant R as Target

    O->>C: snapshot a project
    C->>S: paths + secret precheck
    S-->>C: file list + tree_hash
    C->>A: 7z AES-256, count-check
    A-->>C: archive + sidecar
    C->>G: create and encrypt the bundle
    G-->>C: repo_&lt;sha7&gt;.bundle.7z
    C->>M: sha256/md5 + manifest
    C->>T: put it into the outbox
    T->>R: archive, sidecar, bundle, INDEX, LATEST
    R-->>T: size and hashes match
    T-->>C: per-target status
    C-->>O: green / yellow / red
```

Notes:

- **`tree_hash`** protects against changes between scan and archive: if the
  tree changed, nothing is published;
- **count-check** compares the number of files in the archive with the
  pre-scan;
- **sidecar** is the object's hash; **LATEST** is the snapshot anchor;
  **INDEX** is the history;
- **outbox** keeps unpublished items and redelivers them on the next run;
- **one writer per target** is a requirement, not a recommendation: INDEX is
  re-read after the write and someone else's snapshot is never overwritten.

## 5. Restore and drill

```mermaid
sequenceDiagram
    participant O as Owner
    participant D as restore / drill
    participant R as Target
    participant Q as Quarantine

    O->>D: restore or drill
    D->>R: LATEST.json
    D->>R: archive + sidecar
    D->>Q: sha256 verify
    alt light drill
        D->>Q: check metadata and sidecar
    else deep restore
        D->>Q: 7z test/extract (AES-256)
        D->>R: bundle + sidecar
        D->>Q: decrypt the bundle
        D->>Q: git bundle verify
        D->>Q: check_cmd in a scrubbed env
    end
    D-->>O: green + snapshot id
```

Rules:

- restore goes **only into an empty quarantine**, never over a working tree;
- only fully encrypted 7z files are accepted (`7zAES` + `Encrypted=+`);
- every object is checked against its sidecar, and the main archive is
  additionally checked against the `sha256` from `LATEST`;
- `check_cmd` receives a scrubbed environment without cloud keys, the
  passphrase or tokens;
- a deep restore/drill with a passphrase runs locally; CI runs a light drill.

## 6. Retention and prune

```mermaid
flowchart TD
    P["prune requested"] --> D{"dry_run_until?"}
    D -->|yes| PLAN["show the plan, delete nothing"]
    D -->|no| V["read INDEX, LATEST, sidecar"]
    V --> G{"guard: keep_min,<br/>max_age, verified?"}
    G -->|no| ABORT["abort: deletion is forbidden"]
    G -->|yes| TRASH["move old objects into _trash/run_id"]
    TRASH --> W{"7 days passed?"}
    W -->|no| KEEP["leave them in _trash"]
    W -->|yes| DEL["delete"]
    PLAN --> END["report"]
    ABORT --> END
    KEEP --> END
    DEL --> END
```

- by default prune is a **dry-run**;
- `--apply` only with the owner and after a drill from every target;
- the guard: `keep_min`, maximum age, a verified INDEX;
- deletion is reversible through `_trash`; purge happens no earlier than
  7 days later.

## 7. Queue and concurrency

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> running: worker claim, 30-min lease
    running --> ok: all targets ok
    running --> red: error or partial delivery
    red --> queued: retry < 3
    red --> dead: retry >= 3
    running --> queued: lease expired
    ok --> [*]
    dead --> [*]
```

- SQLite in WAL mode with `BEGIN IMMEDIATE`;
- one `running` job per project;
- priorities: closing a task outranks a regular snapshot;
- backpressure and `dead` never lose a job silently;
- without a worker there is an inline fallback.

## 8. Security boundaries

```mermaid
flowchart LR
    subgraph Public["Public repository"]
        Code["code, tests, docs"]
        Clean["no secrets, no registry,<br/>no owner paths, no private names"]
    end
    subgraph Private["Private environment"]
        Env["private env 0600 /<br/>systemd EnvironmentFile"]
        Reg[("project registry<br/>outside git")]
        State[("state / logs / outbox")]
    end
    subgraph Targets["Targets"]
        Mail[("WebDAV / Mail")]
        S3[("S3")]
        Disk[("external disk")]
    end
    Code --> CLI["bh"]
    Env --> CLI
    Reg --> CLI
    CLI --> State
    CLI -->|"AES-256 + sidecar"| Targets
```

Barriers:

| Barrier | Rule |
|---|---|
| Secrets | never read, logged or committed; env/password manager only |
| Registry | outside git, never inside a snapshot |
| Archive | AES-256 + `-mhe` only; plain archives are not accepted |
| Passphrase | stdin-prompt only, never in argv or logs |
| Restore | quarantine only, verified chain only |
| `check_cmd` | scrubbed env without cloud keys and tokens |
| Publication | one writer per target, INDEX read-back |
| Retention | dry-run by default, guard, `_trash` |
| Public export | whitelist + guard: no private names, no secrets |

## 9. Technologies

| Layer | Technology | Why |
|---|---|---|
| Language | Python 3.12 | stdlib-first, readability, tests |
| Packaging | `uv`, `pyproject.toml`, `uv.lock` | reproducible environment |
| CLI | Typer | simple commands and help |
| Models | Pydantic v2 | validation of the registry and configs |
| Config | PyYAML | one project registry |
| Archive | 7z (`7zz`) | AES-256, `-mhe`, a stable format |
| History | `git bundle` | self-contained history without a working tree |
| Transport | `rclone` | S3/WebDAV without SDKs or extra dependencies |
| State | SQLite | queue, leases, run history |
| Tests | pytest, coverage | local and CI gate |
| Lint/types | ruff, mypy | one style, type checking |
| CI | GitHub Actions | checks, watch, drill, reports |
| Scheduler | systemd user units | regular snapshots and task closure |

Runtime dependencies are exactly three: `typer`, `pydantic`, `pyyaml`.
Everything else is the standard library and external CLIs (`7z`, `rclone`,
`git`).

## 10. What is already done

- Stages 0–6: foundation, snapshot core, transport, queue and retention,
  workflows, documentation, local lab.
- Git history is encrypted into `repo_<sha7>.bundle.7z`: the first snapshot is
  full, later ones are incremental from the previous delivered head; restore
  follows the chain and prune protects its base bundles. New snapshots no
  longer publish a plain bundle. Re-encryption of already published legacy
  bundles is implemented: dry-run by default, round-trip and sidecar
  verification, then the plain object is moved to reversible `_trash`;
  running it is owner-gated (T-BUNDLE-2).
- Passphrase versions: the version number (`pass_v`) is recorded in the
  manifest and `LATEST.json`; restore/drill select the old password by the
  snapshot's version.
- Verifiable delivery: sidecar, `sha256`, INDEX read-back, ETag/size.
- Safe restore/drill in quarantine, `check_cmd` in a scrubbed env.
- Retention with a guard and `_trash`; prune is a dry-run by default.
- Local lab: an S3-compatible server + a WebDAV mock.

## 11. Current tasks and plans

| Area | What we are doing | Status |
|---|---|---|
| GitHub hardening | branch protection, Dependabot, secret scanning, templates | done |
| Public export | the public repository is built from tags of the private one | done |
| Release automation | Conventional Commits → release PR → tag → export | done |
| Free plan | no environments on private; light drill; watch every 6 h | done |
| Legacy bundles | re-encrypt 120 plain bundles (dry-run, verify/sidecar, `_trash`) | tool ready, run with the owner |
| Passphrase | `pass_v` versions, old-key selection in restore/drill | done |
| External disk | `D:` copy (robocopy when unmounted) | waiting for the disk |
| Prune | the first `--apply` after a drill from every target | waiting for the owner |
| Alerting | alerts on failing scheduled runs | done |
| Supply chain | CodeQL, dependency review, dependency audit | done |

## 12. Roadmap

```mermaid
flowchart LR
    Done["Done:<br/>core, transport,<br/>retention, workflows, lab,<br/>public export, CodeQL,<br/>passphrase, incremental bundle"] --> Now["Now:<br/>release v0.2.0,<br/>T-BUNDLE-2 on targets,<br/>external disk"]
    Now --> Next["Next:<br/>prune --apply after a drill,<br/>monitoring and key rotation"]
    Next --> Later["Later:<br/>index sharding,<br/>container packaging"]
```

## 13. How to study the code

1. [docs/spec.md](../spec.md) — the contract: config, pipeline, prune, restore.
2. [docs/architecture.md](../architecture.md) — principles and decisions.
3. [docs/diagram.md](../diagram.md) — full process diagrams.
4. `src/cryo_box/` — modules in pipeline order:
   `scan → archive → gitsnapshot → manifest → transport → retention → restore`.
5. `tests/` — acceptance scenarios and fixtures.
6. [docs/operations.md](../operations.md) — commands, drills, rotation,
   troubleshooting.

## 14. What is deliberately excluded

- VDS, Kafka, Redis, Postgres, Kubernetes, Vault — not at this scale.
- restic-style deduplication — does not pay off at current volumes.
- automatic data "repair" by an agent — the agent has no write access.
- cold S3 classes — early-deletion penalties.
- native Windows execution — v1 runs through WSL2/Linux.

---

If you are reading this for the first time: start with §2 and §4, then §5–§8.
That is enough to understand how a snapshot is created, verified, restored
and deleted.
