"""Pydantic models for the cryo-box registry and its loader."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

Mode = Literal["single", "layered"]
TargetName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$")]
LayerName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]*$")]
# One optional nesting level, e.g. a parent folder shared by related projects.
# No slashes, no leading dot: the group is a single directory name.
GroupName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")]


class RegistryError(Exception):
    """Base class for registry loading and validation errors."""


class RegistryNotFoundError(RegistryError):
    """The registry file does not exist."""


class RegistryParseError(RegistryError):
    """The registry cannot be parsed or does not match the schema."""


class StrictModel(BaseModel):
    """Base model that rejects unknown keys instead of silently ignoring typos."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def _reject_embedded_credentials(field: str, value: str) -> None:
    """Credentials in URLs end up in rclone argv/env and error messages."""
    if not value:
        return
    parsed = urlsplit(value)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{field} must not contain credentials; use *_env variables")


class Retention(StrictModel):
    """General-purpose snapshot retention per target."""

    daily: int = Field(ge=0)
    weekly: int = Field(ge=0)
    monthly: int = Field(ge=0)
    prune: bool = True


class Guard(StrictModel):
    """Safety limits that block prune when proof is missing."""

    max_age_hours: int = Field(default=72, ge=1)
    keep_min: int = Field(default=3, ge=1)


class Defaults(StrictModel):
    """Registry-wide defaults inherited by projects."""

    mode: Mode = "single"
    format: Literal["7z"] = "7z"
    exclude: list[str] = Field(default_factory=list)
    secret_patterns: list[str] = Field(default_factory=list)
    retention: dict[TargetName, Retention] = Field(default_factory=dict)
    guard: Guard = Field(default_factory=Guard)
    prune_schedule: Literal["daily", "weekly", "off"] = "weekly"
    dry_run_until: date | None = None
    # Git history is encrypted by default. ``plain`` exists only as a rollback
    # switch and is loudly reported by ``bh validate``.
    bundle_encryption: Literal["encrypt", "plain"] = "encrypt"
    # Above this size rclone check --download proves the bytes instead of the
    # multipart ETag. 0 disables the extra download proof.
    verify_download_bytes: int = Field(default=2 * 1024 * 1024 * 1024, ge=0)


class WebdavTarget(StrictModel):
    """Mail.ru (or another WebDAV) target."""

    type: Literal["webdav"]
    url: str = ""
    url_env: str | None = Field(default=None, min_length=1)
    user: str = ""
    user_env: str | None = Field(default=None, min_length=1)
    password_env: str = Field(min_length=1)
    root: str = Field(min_length=1)

    @model_validator(mode="after")
    def _exactly_one_source_per_pair(self) -> WebdavTarget:
        for literal_field, env_field in (("url", "url_env"), ("user", "user_env")):
            if bool(getattr(self, literal_field)) == (getattr(self, env_field) is not None):
                raise ValueError(
                    f"webdav target requires exactly one of {literal_field} or {env_field}"
                )
        _reject_embedded_credentials("url", self.url)
        return self


class S3Target(StrictModel):
    """S3-compatible target with separate upload and prune credentials."""

    type: Literal["s3"]
    provider: str = "Other"
    endpoint: str = ""
    endpoint_env: str | None = Field(default=None, min_length=1)
    region: str = ""
    region_env: str | None = Field(default=None, min_length=1)
    bucket: str = Field(min_length=1)
    upload_key_env: str = Field(min_length=1)
    prune_key_env: str = Field(min_length=1)
    root: str = Field(min_length=1)

    @model_validator(mode="after")
    def _exactly_one_coordinate_source(self) -> S3Target:
        for field, env_field in (("endpoint", "endpoint_env"), ("region", "region_env")):
            if bool(getattr(self, field)) == (getattr(self, env_field) is not None):
                raise ValueError(f"s3 target requires exactly one of {field} or {env_field}")
        _reject_embedded_credentials("endpoint", self.endpoint)
        return self


class LocalTarget(StrictModel):
    """Local or externally mounted disk target."""

    type: Literal["local"]
    path: str = Field(min_length=1)
    enabled: Literal["auto", "always", "never"] = "auto"


Target = Annotated[WebdavTarget | S3Target | LocalTarget, Field(discriminator="type")]


class Database(StrictModel):
    """A live database that must be dumped consistently before archiving."""

    path: str = Field(min_length=1)
    type: Literal["sqlite"] = "sqlite"


class Hooks(StrictModel):
    """Project-specific commands; the only place for per-project code."""

    pre_archive: list[str] = Field(default_factory=list)
    post_archive: list[str] = Field(default_factory=list)
    check_cmd: str | None = None


class Project(StrictModel):
    """One backed-up project."""

    path: str = Field(min_length=1)
    # Optional parent folder under every target root, e.g. <group>/<project>.
    # The registry key stays the CLI/state name; only storage paths nest.
    group: GroupName | None = None
    mode: Mode | None = None
    include: list[str] = Field(min_length=1)
    exclude_extra: list[str] = Field(default_factory=list)
    layers: dict[LayerName, list[str]] | None = None
    targets: list[TargetName] = Field(min_length=1)
    check_cmd: str | None = None
    databases: list[Database] = Field(default_factory=list)
    hooks: Hooks = Field(default_factory=Hooks)


def storage_name(project_name: str, project: Project) -> str:
    """Folder name under each target root: ``group/project`` or ``project``."""
    return f"{project.group}/{project_name}" if project.group else project_name


class Registry(StrictModel):
    """The single registry.yaml document."""

    version: Literal[1] = 1
    defaults: Defaults = Field(default_factory=Defaults)
    targets: dict[TargetName, Target] = Field(min_length=1)
    projects: dict[TargetName, Project] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_references(self) -> Registry:
        for name, project in self.projects.items():
            unknown = [target for target in project.targets if target not in self.targets]
            if unknown:
                joined = ", ".join(unknown)
                raise ValueError(f"project '{name}' references unknown targets: {joined}")

            mode = project.mode or self.defaults.mode
            if mode == "layered":
                if not project.layers:
                    raise ValueError(f"project '{name}' uses mode 'layered' without layers")
                empty = [layer for layer, patterns in project.layers.items() if not patterns]
                if empty:
                    joined = ", ".join(empty)
                    raise ValueError(f"project '{name}' has empty layer(s): {joined}")

        unknown_retention = sorted(set(self.defaults.retention) - set(self.targets))
        if unknown_retention:
            joined = ", ".join(unknown_retention)
            raise ValueError(f"defaults.retention references unknown targets: {joined}")
        return self

    def warnings(self) -> list[str]:
        """Non-fatal configuration smells shown by `bh validate`."""
        messages: list[str] = []
        for name, project in self.projects.items():
            if project.databases:
                messages.append(
                    f"{name}: databases are accepted but not dumped in v1; "
                    "SQLite files are archived as-is"
                )
            if project.hooks.pre_archive or project.hooks.post_archive:
                messages.append(
                    f"{name}: hooks.pre_archive/post_archive are accepted but not executed in v1"
                )
            if project.hooks.check_cmd:
                messages.append(
                    f"{name}: hooks.check_cmd is ignored; "
                    "restore/drill read the project-level check_cmd"
                )
            for target in project.targets:
                if target not in self.defaults.retention:
                    messages.append(f"{name}: no retention policy for target '{target}'")
        if self.defaults.prune_schedule != "off":
            messages.append(
                "defaults.prune_schedule is advisory: the engine does not schedule "
                "prune automatically; run `bh prune` from a timer"
            )
        if self.defaults.bundle_encryption == "plain":
            messages.append(
                "defaults.bundle_encryption=plain: git history is uploaded unencrypted; "
                "use this only for short diagnostics"
            )
        return messages


def format_validation_error(exc: ValidationError) -> str:
    """Render Pydantic errors as one readable line per problem."""
    lines: list[str] = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"])
        message = error["msg"]
        lines.append(f"{location}: {message}")
    return "\n".join(lines)


def load_registry(path: Path) -> Registry:
    """Read and validate a registry file.

    Raises:
        RegistryNotFoundError: the file is missing.
        RegistryParseError: YAML or schema validation failed.
    """
    if not path.is_file():
        raise RegistryNotFoundError(f"registry not found: {path}")

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise RegistryParseError(f"invalid YAML in {path}: {exc}") from exc
    except OSError as exc:
        raise RegistryParseError(f"cannot read {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise RegistryParseError(f"{path}: top-level document must be a mapping")

    try:
        return Registry.model_validate(raw)
    except ValidationError as exc:
        raise RegistryParseError(format_validation_error(exc)) from exc
