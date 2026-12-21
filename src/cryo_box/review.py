"""Review job configuration for scheduled read-only project reviews.

The core is generic: a job only describes paths, commands, price
sources, delivery and slots. Concrete project names and owner paths stay in a
config outside the repository (``~/.config/cryo-box/reviews/<job>.yaml``).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from datetime import time as dt_time
from pathlib import Path
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from cryo_box.clock import Clock, iso_utc, utc_now
from cryo_box.delivery import failure_text, recent_duplicate
from cryo_box.lock import ProjectBusyError, project_lock
from cryo_box.paths import Paths, default_paths
from cryo_box.redact import redact
from cryo_box.registry import format_validation_error

SourceName = Literal["moex_iss", "tinvest_api", "investmint", "none"]
Channel = Literal["telegram", "smtp"]
Mode = Literal["full", "silent"]

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class ReviewError(Exception):
    """Base class for review job errors."""


class ReviewConfigError(ReviewError):
    """The review config is missing, unreadable or does not match the schema."""


class ReviewNotFoundError(ReviewConfigError):
    """The review config path does not exist."""


class StrictModel(BaseModel):
    """Base model that rejects unknown keys instead of silently ignoring typos."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def _require_absolute(field: str, value: str) -> None:
    if not Path(value).expanduser().is_absolute():
        raise ValueError(f"{field} must be an absolute path, got: {value}")


class Slot(StrictModel):
    """One scheduled run: ``HH:MM`` daily or a concrete date and time."""

    at: str = Field(min_length=1)
    mode: Mode = "full"

    @model_validator(mode="before")
    @classmethod
    def _accept_shorthand(cls, data: Any) -> Any:
        if isinstance(data, str):
            return {"at": data}
        return data


class Agent(StrictModel):
    """Headless agent invocation settings."""

    command: str = Field(min_length=1)
    model: str
    timeout_min: int = Field(gt=0)
    max_cost_usd: float | None = Field(default=None, gt=0)
    extra_args: list[str] = Field(default_factory=list)
    opencode_bin: str = Field(min_length=1)

    @field_validator("model")
    @classmethod
    def _model_required(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("agent.model must not be empty")
        return value

    @model_validator(mode="after")
    def _absolute_binary(self) -> Agent:
        _require_absolute("agent.opencode_bin", self.opencode_bin)
        return self


class TickerRef(StrictModel):
    """Exchange coordinates for one ticker."""

    board: str = Field(min_length=1, pattern=r"^[A-Za-z0-9._-]+$")
    secid: str = Field(min_length=1, pattern=r"^[A-Za-z0-9._-]+$")
    figi: str | None = Field(default=None, pattern=r"^[A-Za-z0-9._-]+$")


class Quotes(StrictModel):
    """Price source preference and freshness policy."""

    source_priority: list[SourceName] = Field(min_length=1)
    ticker_map: dict[str, TickerRef] = Field(default_factory=dict)
    timeout_sec: int = Field(gt=0)
    max_age_min: int = Field(ge=0)
    ca_bundle: str | None = None
    allow_insecure: bool = False

    @field_validator("source_priority")
    @classmethod
    def _unique_sources(cls, value: list[SourceName]) -> list[SourceName]:
        if len(set(value)) != len(value):
            raise ValueError("quotes.source_priority contains duplicate sources")
        return value

    @model_validator(mode="after")
    def _absolute_ca_bundle(self) -> Quotes:
        if self.ca_bundle is not None:
            _require_absolute("quotes.ca_bundle", self.ca_bundle)
        return self


class Delivery(StrictModel):
    """Where the final recommendation is sent."""

    channel: Channel
    title: str = Field(min_length=1)


def _slot_key(value: str, tz: ZoneInfo) -> tuple[str, datetime | None]:
    """Return a dedup key and the aware moment (``None`` for a daily time)."""
    text = value.strip()
    match = _TIME_RE.match(text)
    if match:
        hour, minute = match.groups()
        return f"daily {hour}:{minute}", None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"invalid slot {value!r}: use HH:MM (daily) or YYYY-MM-DD HH:MM") from exc
    moment = moment.replace(tzinfo=tz) if moment.tzinfo is None else moment.astimezone(tz)
    return moment.isoformat(), moment


class Schedule(StrictModel):
    """Timezone, catch-up window and slots."""

    timezone: str = Field(min_length=1)
    catchup_window_h: int = Field(default=0, ge=0)
    until: date | None = None
    slots: list[Slot] = Field(min_length=1)

    @model_validator(mode="after")
    def _check_calendar(self) -> Schedule:
        try:
            tz = ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(
                f"schedule.timezone must be a valid IANA timezone, got: {self.timezone!r}"
            ) from exc
        seen: set[str] = set()
        for slot in self.slots:
            key, moment = _slot_key(slot.at, tz)
            if key in seen:
                raise ValueError(f"duplicate slot: {slot.at}")
            seen.add(key)
            if self.until is not None and moment is not None and moment.date() > self.until:
                raise ValueError(
                    f"schedule.until {self.until.isoformat()} is earlier than slot {slot.at}"
                )
        return self


class ReviewJob(StrictModel):
    """One scheduled read-only review."""

    name: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]*$")]
    enabled: bool = True
    project_dir: str = Field(min_length=1)
    prompt_file: str = Field(min_length=1)
    context_command: str = Field(min_length=1)
    agent: Agent
    quotes: Quotes
    delivery: Delivery
    schedule: Schedule
    state_dir: str = Field(min_length=1)

    @model_validator(mode="after")
    def _absolute_paths(self) -> ReviewJob:
        for field in ("project_dir", "prompt_file", "state_dir"):
            _require_absolute(field, getattr(self, field))
        return self


def default_reviews_dir() -> Path:
    """Default directory with real review configs (outside the repository)."""
    override = os.environ.get("CRYO_BOX_REVIEWS_DIR")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".config" / "cryo-box" / "reviews"


def discover_review_configs(config: Path) -> list[Path]:
    """Return config files from a single file or a directory, sorted by name."""
    path = config.expanduser()
    if path.is_dir():
        return sorted(
            child
            for child in path.iterdir()
            if child.is_file() and child.suffix in {".yaml", ".yml"}
        )
    if path.is_file():
        return [path]
    raise ReviewNotFoundError(f"review config path not found: {path}")


def load_review_job(path: Path) -> ReviewJob:
    """Read and validate one review config, including the prompt file."""
    path = path.expanduser()
    if not path.is_file():
        raise ReviewNotFoundError(f"review config not found: {path}")

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ReviewConfigError(f"invalid YAML in {path}: {exc}") from exc
    except OSError as exc:
        raise ReviewConfigError(f"cannot read {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ReviewConfigError(f"{path}: top-level document must be a mapping")

    try:
        job = ReviewJob.model_validate(raw)
    except ValidationError as exc:
        raise ReviewConfigError(format_validation_error(exc)) from exc

    prompt = Path(job.prompt_file).expanduser()
    if not prompt.is_file():
        raise ReviewConfigError(f"prompt_file not found: {prompt}")
    if job.quotes.ca_bundle is not None:
        ca_bundle = Path(job.quotes.ca_bundle).expanduser()
        if not ca_bundle.is_file():
            raise ReviewConfigError(f"quotes.ca_bundle not found: {ca_bundle}")
    return job


def load_review_configs(config: Path) -> list[ReviewJob]:
    """Load and validate every config under ``config`` (file or directory)."""
    return [load_review_job(path) for path in discover_review_configs(config)]


# --- Scheduling -----------------------------------------------------------


_MSK = ZoneInfo("Europe/Moscow")


@dataclass(frozen=True)
class DueSlot:
    """One slot whose time has arrived and is still inside the catch-up window."""

    slot: Slot
    moment: datetime
    key: str
    late: bool


def slot_datetime(slot: Slot, on_date: date, tz: ZoneInfo) -> datetime | None:
    """Resolve a slot to an aware moment; time-only slots use ``on_date``."""
    text = slot.at.strip()
    match = _TIME_RE.match(text)
    if match:
        hour, minute = match.groups()
        return datetime.combine(on_date, dt_time(int(hour), int(minute)), tzinfo=tz)
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=tz)
    return moment.astimezone(tz)


def due_slots(job: ReviewJob, now: datetime) -> list[DueSlot]:
    """Return due slots, de-duplicated by (date, time) with full over silent."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    tz = ZoneInfo(job.schedule.timezone)
    now_local = now.astimezone(tz)
    window = timedelta(minutes=max(1, job.schedule.catchup_window_h * 60))
    history = max(0, job.schedule.catchup_window_h // 24)
    candidates: list[DueSlot] = []
    for slot in job.schedule.slots:
        if _TIME_RE.match(slot.at.strip()):
            days = [now_local.date() - timedelta(days=offset) for offset in range(history + 2)]
        else:
            days = [now_local.date()]
        for day in days:
            moment = slot_datetime(slot, day, tz)
            if moment is None or moment > now:
                continue
            if job.schedule.until is not None and moment.date() > job.schedule.until:
                continue
            if now >= moment + window:
                continue
            key = moment.strftime("%Y%m%dT%H%M")
            candidates.append(
                DueSlot(
                    slot=slot,
                    moment=moment,
                    key=key,
                    late=now > moment + timedelta(minutes=1),
                )
            )

    chosen: dict[str, DueSlot] = {}
    for candidate in candidates:
        current = chosen.get(candidate.key)
        if current is None or (current.slot.mode != "full" and candidate.slot.mode == "full"):
            chosen[candidate.key] = candidate
    return sorted(chosen.values(), key=lambda item: item.moment, reverse=True)


def _synthetic_slot(mode: Mode, now: datetime, tz: ZoneInfo) -> DueSlot:
    moment = now.astimezone(tz).replace(second=0, microsecond=0)
    return DueSlot(
        slot=Slot(at=moment.strftime("%Y-%m-%d %H:%M"), mode=mode),
        moment=moment,
        key=moment.strftime("%Y%m%dT%H%M"),
        late=False,
    )


# --- Read-only fingerprint ------------------------------------------------


def _sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _git_status(project_dir: Path) -> str:
    if not (project_dir / ".git").exists():
        return "<no-git>"
    try:
        result = subprocess.run(
            ["git", "-C", str(project_dir), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"<git-error:{type(exc).__name__}>"
    return result.stdout if result.returncode == 0 else f"<git-error:{result.returncode}>"


def project_fingerprint(project_dir: Path) -> dict[str, str | None]:
    """Hash broker-owned files that a read-only review must never change."""
    names = ["state.json", "state.md", "portfolio_snapshot.md", "INDEX.md"]
    result: dict[str, str | None] = {name: _sha256(project_dir / name) for name in names}
    for path in sorted(project_dir.glob("grill-*.md")):
        result[path.name] = _sha256(path)
    result["git_status"] = _git_status(project_dir)
    return result


# --- Environment, context, prompt ----------------------------------------


_ALLOWED_ENV = frozenset(
    {
        "PATH",
        "HOME",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "TERM",
        "LANG",
        "LC_ALL",
        "USER",
        "LOGNAME",
        "SHELL",
    }
)
_FORBIDDEN_PREFIXES = (
    "TG_",
    "TINVEST_",
    "S3_",
    "MAIL_",
    "ARCHIVE_",
    "AWS_",
    "GITHUB_",
    "GH_",
)


def scrub_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a child environment without runner secrets or target credentials."""
    source = os.environ if environ is None else environ
    clean: dict[str, str] = {}
    for key, value in source.items():
        if key.startswith(_FORBIDDEN_PREFIXES):
            continue
        if key in _ALLOWED_ENV or key.startswith("OPENCODE_"):
            clean[key] = value
    return clean


class ReviewRunError(Exception):
    """A review run cannot produce a trustworthy recommendation."""


class ReviewTimeoutError(ReviewRunError):
    """The headless agent exceeded its timeout."""


class ReviewNotDelivered(Exception):
    """The recommendation was produced but delivery failed or is not configured."""


def _failure_category(error: Exception) -> str:
    text = str(error).lower()
    if "timed out" in text:
        return "timeout"
    if "invalid review text" in text:
        return "invalid_format"
    if "project files changed" in text:
        return "project_changed"
    if "cost limit" in text:
        return "cost_limit"
    if "cross-check" in text:
        return "cross_check"
    if "context_command" in text:
        return "context"
    if "opencode" in text:
        return "agent"
    return "failed"


def run_context_command(
    job: ReviewJob,
    env: Mapping[str, str],
    timeout_sec: int,
) -> str:
    """Run ``context_command`` read-only and return its stdout."""
    argv = shlex.split(job.context_command)
    if not argv:
        raise ReviewRunError("context_command is empty")
    try:
        result = subprocess.run(
            argv,
            cwd=job.project_dir,
            env=dict(env),
            capture_output=True,
            text=True,
            timeout=timeout_sec,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ReviewRunError("context_command timed out") from exc
    except OSError as exc:
        raise ReviewRunError(f"context_command failed to start: {exc}") from exc
    if result.returncode != 0:
        raise ReviewRunError(f"context_command failed with exit {result.returncode}")
    return result.stdout


def _context_values(context_stdout: str) -> dict[str, str]:
    values: dict[str, str] = {"CONTEXT": context_stdout.strip()}
    try:
        payload = json.loads(context_stdout)
    except json.JSONDecodeError:
        return values
    if not isinstance(payload, Mapping):
        return values
    context = payload.get("context")
    if isinstance(context, str):
        values["CONTEXT"] = context.strip()
    for key in ("CASH_REGULAR_RUB", "CASH_ESTIMATE_NOTE", "CAPITAL_AS_OF"):
        value = payload.get(key.lower(), payload.get(key))
        if value is not None:
            values[key] = str(value)
    return values


def render_prompt(
    template: str,
    *,
    now: datetime,
    snapshot: Any,
    context_stdout: str,
) -> str:
    """Inline context and quotes into the broker-owned prompt template."""
    values = _context_values(context_stdout)
    values.update(
        {
            "DATE_MSK": now.astimezone(_MSK).strftime("%Y-%m-%d %H:%M"),
            "TRADE_DATE": str(getattr(snapshot, "trade_date", None) or "N/A"),
            "QUOTES_JSON": json.dumps(snapshot.to_dict(), ensure_ascii=False, indent=2),
            "QUOTES_SOURCE": str(getattr(snapshot, "source", "none")),
            "QUOTES_FRESHNESS": str(getattr(snapshot, "freshness", "no_data")),
        }
    )
    for key in ("CASH_REGULAR_RUB", "CASH_ESTIMATE_NOTE", "CAPITAL_AS_OF"):
        values.setdefault(key, "N/A")
    rendered = template
    for key, value in values.items():
        rendered = rendered.replace("{{" + key + "}}", value)
    return rendered


# --- Agent output and validation -----------------------------------------


@dataclass(frozen=True)
class AgentOutput:
    """Final assistant text, accumulated cost and an optional session id."""

    text: str
    cost_usd: float = 0.0
    session_id: str | None = None


@dataclass(frozen=True)
class ReviewText:
    """Validated review body plus sentinel values and formatting problems."""

    body: str
    actionable: bool | None
    data_status: str | None
    problems: tuple[str, ...]


class _FixedClock:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def now(self) -> datetime:
        return self.moment


def _event_part(event: Mapping[str, Any]) -> Mapping[str, Any]:
    part = event.get("part")
    return part if isinstance(part, Mapping) else event


def parse_agent_output(stdout: str) -> AgentOutput:
    """Take the last assistant text block from ``opencode --format json`` lines."""
    texts: dict[str, list[str]] = {}
    order: list[str] = []
    cost = 0.0
    session_id: str | None = None
    for line in stdout.splitlines():
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(raw, Mapping):
            continue
        event: Mapping[str, Any] = raw
        sid = event.get("sessionID") or event.get("session_id")
        if isinstance(sid, str):
            session_id = sid
        part = _event_part(event)
        event_type = event.get("type")
        if event_type == "text":
            role = part.get("role") or event.get("role")
            if role in {"tool", "user", "system"}:
                continue
            text = part.get("text") or event.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            message_id = (
                event.get("messageID")
                or event.get("message_id")
                or part.get("messageID")
                or "assistant"
            )
            key = str(message_id)
            if key not in texts:
                texts[key] = []
                order.append(key)
            texts[key].append(text)
        elif event_type == "step_finish":
            value = part.get("cost", event.get("cost"))
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                cost += float(value)
    if not order:
        raise ReviewRunError("opencode produced no assistant text")
    final_text = "".join(texts[order[-1]]).strip()
    if not final_text:
        raise ReviewRunError("opencode produced empty assistant text")
    return AgentOutput(text=final_text, cost_usd=cost, session_id=session_id)


def run_opencode(
    job: ReviewJob,
    prompt: str,
    env: Mapping[str, str],
    title: str,
    timeout_sec: int,
) -> AgentOutput:
    """Run the headless agent and parse its final assistant message."""
    command = [
        job.agent.opencode_bin,
        "run",
        "--dir",
        job.project_dir,
        "--auto",
        "--model",
        job.agent.model,
        "--agent",
        job.agent.command,
        "--title",
        title,
        "--format",
        "json",
        *job.agent.extra_args,
        prompt,
    ]
    try:
        process = subprocess.Popen(
            command,
            cwd=job.project_dir,
            env=dict(env),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
    except OSError as exc:
        raise ReviewRunError(f"opencode failed to start: {exc}") from exc
    try:
        stdout, stderr = process.communicate(timeout=timeout_sec)
    except subprocess.TimeoutExpired as exc:
        with suppress(OSError):
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        process.communicate()
        raise ReviewTimeoutError(f"opencode timed out after {timeout_sec}s") from exc
    if process.returncode != 0:
        tail = redact((stderr or "")[-800:])
        raise ReviewRunError(f"opencode failed with exit {process.returncode}: {tail}")
    return parse_agent_output(stdout or "")


_MAX_REVIEW_CHARS = 1700
_ACTIONABLE_RE = re.compile(r"(?im)^\s*ACTIONABLE:\s*(yes|no)\s*$")
_DATA_STATUS_RE = re.compile(r"(?im)^\s*DATA_STATUS:\s*(ok|partial|no_data)\s*$")
_SECTION_MARKERS = ("Экраны", "Итог", "Ближайшие отсечки", "Не делать")  # noqa: RUF001
_ACCOUNT_RE = re.compile(r"\b\d{20}\b")


def validate_review(text: str) -> ReviewText:
    """Check length, mandatory sections and sentinel lines."""
    body_lines = [
        line
        for line in text.splitlines()
        if not _ACTIONABLE_RE.match(line) and not _DATA_STATUS_RE.match(line)
    ]
    body = "\n".join(body_lines).strip()
    actionable_match = _ACTIONABLE_RE.search(text)
    data_match = _DATA_STATUS_RE.search(text)
    problems: list[str] = []
    if not body:
        problems.append("empty text")
    if len(body) > _MAX_REVIEW_CHARS:
        problems.append(f"text too long: {len(body)} > {_MAX_REVIEW_CHARS}")
    for marker in _SECTION_MARKERS:
        if marker not in text:
            problems.append(f"missing section: {marker}")
    if actionable_match is None:
        problems.append("missing ACTIONABLE sentinel")
    if data_match is None:
        problems.append("missing DATA_STATUS sentinel")
    actionable = actionable_match.group(1).lower() == "yes" if actionable_match else None
    data_status = data_match.group(1).lower() if data_match else None
    return ReviewText(
        body=body,
        actionable=actionable,
        data_status=data_status,
        problems=tuple(problems),
    )


def cross_check_prices(text: str, prices: Mapping[str, Any]) -> list[str]:
    """Fail when the model gives a concrete price for a ``no_data`` ticker."""
    problems: list[str] = []
    for ticker, quote in prices.items():
        if getattr(quote, "status", None) == "ok":
            continue
        pattern = re.compile(rf"\b{re.escape(ticker)}\b[^\n]*\b\d+[.,]\d+\b", re.IGNORECASE)
        if pattern.search(text):
            problems.append(f"price for no_data ticker: {ticker}")
    return problems


def clean_review_text(text: str) -> str:
    """Redact secrets and mask 20-digit account numbers, keeping prices."""
    return _ACCOUNT_RE.sub("***", redact(text)).strip()


# --- Ledger and orchestration --------------------------------------------


@dataclass(frozen=True)
class RunResult:
    """Outcome of one review slot; ``exit_code`` is the systemd contract."""

    exit_code: int
    status: str
    slot: str | None = None
    message: str | None = None
    error: str | None = None
    ledger: Mapping[str, Any] | None = None


ContextRunner = Callable[[ReviewJob, Mapping[str, str], int], str]
AgentRunner = Callable[[ReviewJob, str, Mapping[str, str], str, int], AgentOutput]
DeliveryFn = Callable[[str], bool]


def _ledger_path(job: ReviewJob, slot: str) -> Path:
    return Path(job.state_dir).expanduser() / f"{slot}.json"


def _read_ledger(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _write_ledger(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with suppress(OSError):
        os.chmod(path.parent, 0o700)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with suppress(OSError):
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _execute_slot(
    job: ReviewJob,
    target: DueSlot,
    moment: datetime,
    *,
    environ: Mapping[str, str] | None,
    context_runner: ContextRunner | None,
    agent_runner: AgentRunner | None,
    fetcher: Any,
    deliver: DeliveryFn | None,
    force: bool,
    dry_run: bool,
    timeout_sec: int | None,
) -> RunResult:
    ledger_path = _ledger_path(job, target.key)
    existing = _read_ledger(ledger_path)
    if existing is not None and existing.get("delivered") is True and not force:
        return RunResult(
            exit_code=0,
            status="already_delivered",
            slot=target.key,
            ledger=existing,
        )

    started = iso_utc(moment)
    timeout = timeout_sec if timeout_sec is not None else job.agent.timeout_min * 60
    env = scrub_env(environ)
    ledger: dict[str, Any] = {
        "slot": target.key,
        "mode": target.slot.mode,
        "started_at": started,
        "finished_at": started,
        "exit": 2,
        "source": None,
        "freshness": None,
        "stale_reason": None,
        "session_id": None,
        "actionable": None,
        "data_status": None,
        "cost_usd": 0.0,
        "delivered": False,
        "channel": job.delivery.channel,
        "message_sha256": None,
        "error": None,
        "retakes": 0,
        "deduped": False,
        "dry_run": dry_run,
        "failure_delivered": False,
    }
    try:
        before = project_fingerprint(Path(job.project_dir).expanduser())

        from cryo_box.quotes import fetch_snapshot

        snapshot = fetch_snapshot(job, clock=_FixedClock(moment), fetcher=fetcher)
        ledger["source"] = snapshot.source
        ledger["freshness"] = snapshot.freshness
        ledger["stale_reason"] = snapshot.stale_reason

        context = context_runner or run_context_command
        context_stdout = context(job, env, timeout)
        template = Path(job.prompt_file).expanduser().read_text(encoding="utf-8")
        prompt = render_prompt(
            template, now=moment, snapshot=snapshot, context_stdout=context_stdout
        )

        runner = agent_runner or run_opencode
        title = f"review-{job.name}-{target.key}"
        output = runner(job, prompt, env, title, timeout)
        review = validate_review(output.text)
        retakes = 0
        if review.problems:
            retakes = 1
            retry = runner(job, prompt, env, title, timeout)
            output = AgentOutput(
                text=retry.text,
                cost_usd=output.cost_usd + retry.cost_usd,
                session_id=retry.session_id or output.session_id,
            )
            review = validate_review(output.text)
        ledger["retakes"] = retakes
        ledger["session_id"] = output.session_id
        ledger["cost_usd"] = output.cost_usd
        ledger["actionable"] = review.actionable
        ledger["data_status"] = review.data_status
        if review.problems:
            raise ReviewRunError("invalid review text: " + "; ".join(review.problems))
        if job.agent.max_cost_usd is not None and output.cost_usd > job.agent.max_cost_usd:
            raise ReviewRunError(
                f"cost limit exceeded: {output.cost_usd:.4f} > {job.agent.max_cost_usd:.4f}"
            )

        after = project_fingerprint(Path(job.project_dir).expanduser())
        if before != after:
            raise ReviewRunError("project files changed during review")
        cross = cross_check_prices(review.body, snapshot.prices)
        if cross:
            raise ReviewRunError("cross-check failed: " + "; ".join(cross))

        body = clean_review_text(review.body)
        message_sha256 = hashlib.sha256(body.encode("utf-8")).hexdigest()
        should_deliver = target.slot.mode == "full" or review.actionable is not False
        delivered = False
        deduped = False
        if dry_run:
            status = "dry_run"
        elif recent_duplicate(Path(job.state_dir).expanduser(), message_sha256, moment):
            deduped = True
            delivered = True
            status = "duplicate"
        elif should_deliver:
            if deliver is None:
                raise ReviewNotDelivered("delivery channel is not configured")
            delivered = deliver(body)
            if not delivered:
                raise ReviewNotDelivered("delivery failed")
            status = "ok"
        else:
            delivered = True
            status = "silent_skip"

        ledger.update(
            {
                "finished_at": started,
                "exit": 0,
                "delivered": delivered,
                "deduped": deduped,
                "message_sha256": message_sha256,
                "error": None,
            }
        )
        _write_ledger(ledger_path, ledger)
        return RunResult(
            exit_code=0,
            status=status,
            slot=target.key,
            message=body,
            ledger=ledger,
        )
    except ReviewNotDelivered as exc:
        ledger.update(
            {
                "finished_at": started,
                "exit": 4,
                "delivered": False,
                "failure_delivered": False,
                "error": str(exc),
            }
        )
        _write_ledger(ledger_path, ledger)
        return RunResult(
            exit_code=4,
            status="not_delivered",
            slot=target.key,
            error=str(exc),
            ledger=ledger,
        )
    except (ReviewRunError, OSError) as exc:
        category = _failure_category(exc)
        failure_delivered = False
        if not dry_run and deliver is not None:
            failure_delivered = deliver(failure_text(job.delivery.title, category, moment))
        exit_code = 2 if (dry_run or failure_delivered) else 4
        ledger.update(
            {
                "finished_at": started,
                "exit": exit_code,
                "delivered": False,
                "failure_delivered": failure_delivered,
                "error": str(exc),
            }
        )
        _write_ledger(ledger_path, ledger)
        return RunResult(
            exit_code=exit_code,
            status="failed" if exit_code == 2 else "not_delivered",
            slot=target.key,
            error=str(exc),
            ledger=ledger,
        )


def _run_target(
    job: ReviewJob,
    target: DueSlot,
    moment: datetime,
    *,
    paths: Paths | None,
    environ: Mapping[str, str] | None,
    context_runner: ContextRunner | None,
    agent_runner: AgentRunner | None,
    fetcher: Any,
    deliver: DeliveryFn | None,
    force: bool,
    dry_run: bool,
    timeout_sec: int | None,
) -> RunResult:
    lock_paths = paths or default_paths()
    try:
        with project_lock(f"review-{job.name}", lock_paths):
            return _execute_slot(
                job,
                target,
                moment,
                environ=environ,
                context_runner=context_runner,
                agent_runner=agent_runner,
                fetcher=fetcher,
                deliver=deliver,
                force=force,
                dry_run=dry_run,
                timeout_sec=timeout_sec,
            )
    except ProjectBusyError:
        return RunResult(exit_code=0, status="busy", slot=target.key)


def run_job(
    job: ReviewJob,
    mode: Mode | None = None,
    now: datetime | None = None,
    *,
    clock: Clock | None = None,
    paths: Paths | None = None,
    environ: Mapping[str, str] | None = None,
    context_runner: ContextRunner | None = None,
    agent_runner: AgentRunner | None = None,
    fetcher: Any = None,
    deliver: DeliveryFn | None = None,
    force: bool = False,
    dry_run: bool = False,
    timeout_sec: int | None = None,
) -> RunResult:
    """Run one due slot (or a manual ``mode`` at ``now``)."""
    moment = now if now is not None else utc_now(clock)
    if moment.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    tz = ZoneInfo(job.schedule.timezone)
    due = due_slots(job, moment)
    if mode is None:
        if not due:
            return RunResult(exit_code=0, status="not_due")
        target = due[0]
    else:
        matching = [candidate for candidate in due if candidate.slot.mode == mode]
        target = matching[0] if matching else _synthetic_slot(mode, moment, tz)
    return _run_target(
        job,
        target,
        moment,
        paths=paths,
        environ=environ,
        context_runner=context_runner,
        agent_runner=agent_runner,
        fetcher=fetcher,
        deliver=deliver,
        force=force,
        dry_run=dry_run,
        timeout_sec=timeout_sec,
    )


def run_due_jobs(
    job: ReviewJob,
    now: datetime,
    *,
    paths: Paths | None = None,
    environ: Mapping[str, str] | None = None,
    context_runner: ContextRunner | None = None,
    agent_runner: AgentRunner | None = None,
    fetcher: Any = None,
    deliver: DeliveryFn | None = None,
    force: bool = False,
    dry_run: bool = False,
    timeout_sec: int | None = None,
) -> list[RunResult]:
    """Run every due slot for one job (used by ``bh review tick``)."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    return [
        _run_target(
            job,
            target,
            now,
            paths=paths,
            environ=environ,
            context_runner=context_runner,
            agent_runner=agent_runner,
            fetcher=fetcher,
            deliver=deliver,
            force=force,
            dry_run=dry_run,
            timeout_sec=timeout_sec,
        )
        for target in due_slots(job, now)
    ]
