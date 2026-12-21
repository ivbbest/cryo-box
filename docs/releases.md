# Releases

The public tree is a generated mirror: a release is one export commit cut from
a private tag, and the notes below are written for this repository rather than
copied from the private changelog (D-050).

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
notes пишутся здесь руками: `CHANGELOG.md` из тем приватных коммитов не
публикуется (D-050). В 0.1.0 — шифрованные снимки 7z со sidecar-`sha256`,
две независимые облачные копии, восстановление в карантин с `check_cmd`,
GFS-retention с dry-run и `_trash`, лаборатория без облака и CI-гейты.
