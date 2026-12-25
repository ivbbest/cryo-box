# Releases

The public tree is a generated mirror: a release is one export commit cut from
a private tag, and the notes below are written for this repository rather than
copied from the private changelog (D-050).

## 0.2.1 — 2026-12-25

- bundle re-encryption: `bh reencrypt --apply` now uses the S3 admin
  credentials for moving plain bundles to `_trash`, respecting least-privilege
  RW credentials without `DeleteObject`; retrying is idempotent and finalizes
  an already uploaded `.bundle.7z` after sidecar verification;
- incremental restore: when a merge range records several git prerequisites,
  restore follows the recorded `bundle_base` and its chain instead of
  rejecting the bundle; legacy single-base bundles remain compatible.

## 0.2.0 — 2026-12-25

- release versioning: release-please updates `pyproject.toml`,
  `src/cryo_box/__init__.py` and `uv.lock` together with the manifest, and a
  consistency test fails when they drift (the `uv.lock` JSONPath works at
  runtime);
- legacy git bundle re-encryption: dry-run by default, round-trip and sidecar
  verification, INDEX/LATEST rewrite and reversible `_trash` for plain bundles;
  orphan cleanup is owner-gated and `bh reencrypt` is available as a CLI;
- incremental git bundles: the first snapshot packs full history, later
  snapshots pack `base..HEAD`; restore follows the base chain and prune keeps
  its base bundles while complete legacy bundles remain restorable;
- passphrase versions: re-encryption picks the snapshot's `pass_v` and keeps it
  in INDEX/LATEST so old snapshots restore with their old key;
- public release notes: a private export-safe generator drafts
  `docs/releases.md` from conventional commits while skipping private markers
  and internal task references; the draft is reviewed before publication;
- CI: `codeql-action` v4.39.7 and `release-please-action` v5.0.4 pinned by
  commit SHA.

## 0.1.3 — 2026-12-21

- passphrase versioning: `ARCHIVE_PASSPHRASE_VERSION` is recorded in the
  manifest and `LATEST.json`; restore/drill select the old
  `ARCHIVE_PASSPHRASE_V<n>` when needed;
- the external-disk mirror checks secret/key names case-insensitively after a
  copy;
- Dependabot version-update config stays in the private source; the public
  mirror keeps alerts and security updates.

## 0.1.2 — 2026-12-21

- README and the landing page link to the published site and show the current
  release;
- GitHub Pages serves `docs/` from `main`; public CI, CodeQL and dependency
  audit are green.

## 0.1.1 — 2026-12-21

The landing page moved to `docs/` so GitHub Pages can serve it from the `/docs`
folder (the Pages branch UI offers only `/` and `/docs`).

## 0.1.0 — 2026-12-21

First public snapshot.

- encrypted 7z snapshots (AES-256, encrypted headers) with sha256 sidecars;
- independent S3 and WebDAV targets: upload, verification, remote status;
- restore into an empty quarantine, hash checks, project-owned `check_cmd`;
- GFS retention with dry-run `prune` and a reversible `_trash`;
- a no-cloud lab (`scripts/lab-*.sh`) and an end-to-end demo project;
- CI: ruff, mypy, pytest, gitleaks, actionlint, CodeQL, dependency audit.

**Кратко по-русски.** Публичное зеркало собирается allowlist-экспортом, а
notes пишутся здесь после ревью экспорт-безопасного черновика: `CHANGELOG.md`
из тем приватных коммитов не публикуется (D-050). В 0.1.0 — шифрованные снимки
7z со sidecar-`sha256`, две независимые облачные копии, восстановление в
карантин с `check_cmd`, GFS-retention с dry-run и `_trash`, лаборатория без
облака и CI-гейты; в 0.2.0 — инкрементальные git-bundle, `bh reencrypt` с
`pass_v` снимка, owner-gated orphan cleanup и генератор release notes.
