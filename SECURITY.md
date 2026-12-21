# Security policy

`cryo-box` handles encrypted backups, so security reports are welcome and
handled with priority.

## Reporting a vulnerability

Please do **not** open a public issue for a suspected vulnerability.

Use GitHub's private vulnerability reporting:

1. Open the repository's **Security** tab.
2. Choose **Report a vulnerability**.
3. Include the affected version/commit, a minimal reproduction and the impact.

Do not include real credentials, private keys, passphrases, registry contents
or personal data in the report. Redact values and describe them by name.

## Scope

In scope:

- the CLI and library in `src/cryo_box/`;
- archive, bundle and restore logic;
- transport, retention and restore drills;
- GitHub Actions workflows and release automation.

Out of scope:

- vulnerabilities in third-party tools (`7z`, `rclone`, storage providers);
- misconfiguration of a private registry or cloud account;
- social engineering.

## Supported versions

Security fixes target the latest released minor version. Older releases may
require an upgrade.
