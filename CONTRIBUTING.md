# Contributing

Thanks for looking at `cryo-box`.

## How this repository is maintained

This public repository is a published snapshot of a private development tree.
Issues and pull requests are read and appreciated, but accepted changes are
applied upstream and appear in the next public export; a PR branch is not
merged directly. If you plan a larger change, open an issue first.

## Before you start

- Read `docs/overview.md` and `docs/spec.md`.
- Do not add secrets, real owner paths or registry contents to the repository.
- Describe the problem and the acceptance criterion before changing behaviour.

## Local checks

```bash
uv sync --locked --all-groups
./scripts/check.sh
```

`check.sh` is the single gate: ruff, format, mypy, pytest, links, gitleaks and
actionlint. `gitleaks` and `actionlint` are optional locally and required in
CI. A red gate is fixed in the code, not by disabling the check.

## Commits

Conventional Commits:

```text
type(scope): summary
```

Types: `feat`, `fix`, `test`, `docs`, `refactor`, `chore`, `ci`, `build`,
`perf`. One logical change per commit.

## Pull requests

- Explain what changes and why.
- Attach the `./scripts/check.sh` result.
- Do not add secrets, tokens, private names or real paths.
- Keep behaviour changes and refactoring in separate PRs.

## Security

Do not open a public issue for a vulnerability. Follow `SECURITY.md`.
