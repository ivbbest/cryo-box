"""Secret pre-check: paths and archive listings, never file contents."""

from __future__ import annotations

from collections.abc import Iterable

from cryo_box.registry import Defaults
from cryo_box.scan import matches

# Safe defaults are merged with registry patterns. A project cannot silently
# disable protection by removing secret_patterns from its YAML.
DEFAULT_SECRET_PATTERNS = (
    "**/.env",
    "**/.env.*",
    "**/*.env",
    "**/secrets.env",
    "**/secrets.env.*",
    "**/.ssh/**",
    "**/.certs/**",
    "**/.netrc",
    "**/.npmrc",
    "**/.pypirc",
    "**/rclone.conf",
    "**/.rclone/**",
    "**/*.pem",
    "**/*.key",
    "**/*.p12",
    "**/*.pfx",
    "**/*.jks",
    "**/*.keystore",
    "**/*.kdbx",
    "**/id_rsa*",
    "**/id_ed25519*",
    "**/id_ecdsa*",
    "**/id_dsa*",
    "**/credentials.json",
    "**/client_secret*.json",
    "**/service-account*.json",
    # Cloud and infrastructure credentials that commonly live in project trees.
    "**/.aws/**",
    "**/.config/gcloud/**",
    "**/.config/gh/**",
    "**/.docker/config.json",
    "**/.kube/config",
    "**/.terraform/**",
    "**/*.tfstate",
    "**/*.tfstate.*",
    "**/*.tfvars",
    "**/*.tfvars.*",
    "**/*.ovpn",
    "**/*.pcap",
    "**/*.pcapng",
    "**/*.ppk",
)
DEFAULT_SECRET_ALLOW = (
    "**/.env.example",
    "**/.env.sample",
    "**/.env.template",
)


class SecretFoundError(Exception):
    """A selected path or archive entry looks like a secret."""

    def __init__(self, matches_found: Iterable[str]) -> None:
        self.matches = tuple(sorted(set(matches_found)))
        joined = ", ".join(self.matches)
        super().__init__(f"secret pre-check failed: {joined}")


def _dedupe(items: Iterable[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return tuple(result)


def secret_patterns(defaults: Defaults) -> tuple[str, ...]:
    """Merge safe defaults with registry-defined patterns."""
    return _dedupe((*DEFAULT_SECRET_PATTERNS, *defaults.secret_patterns))


def find_secret_paths(
    paths: Iterable[str],
    patterns: Iterable[str],
    allow: Iterable[str] = DEFAULT_SECRET_ALLOW,
) -> tuple[str, ...]:
    """Return paths that match a secret pattern and are not explicitly allowed."""
    allow_list = tuple(allow)
    found: list[str] = []
    for path in paths:
        folded = path.casefold()
        if any(matches(folded, pattern.casefold()) for pattern in allow_list):
            continue
        if any(matches(folded, pattern.casefold()) for pattern in patterns):
            found.append(path)
    return tuple(found)


def archive_names_from_listing(listing: str) -> tuple[str, ...]:
    """Extract Path values from `7zz l -slt` output."""
    names: list[str] = []
    for line in listing.splitlines():
        if line.startswith("Path = "):
            name = line[len("Path = ") :].strip()
            if name and not name.endswith(".7z"):
                names.append(name)
    return tuple(names)


def find_secret_archive_entries(
    names: Iterable[str],
    patterns: Iterable[str],
    allow: Iterable[str] = DEFAULT_SECRET_ALLOW,
) -> tuple[str, ...]:
    """Return archive entry names that look like secrets."""
    return find_secret_paths(names, patterns, allow)


def check_paths(scan_paths: Iterable[str], defaults: Defaults) -> None:
    """Raise SecretFoundError when a selected path looks secret."""
    found = find_secret_paths(scan_paths, secret_patterns(defaults))
    if found:
        raise SecretFoundError(found)


def check_archive_names(names: Iterable[str], defaults: Defaults) -> None:
    """Raise SecretFoundError when an archive listing contains a secret name."""
    found = find_secret_archive_entries(names, secret_patterns(defaults))
    if found:
        raise SecretFoundError(found)
