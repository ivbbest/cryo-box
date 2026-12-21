"""Injectable UTC clock.

Business logic never calls datetime.now() directly, so tests can freeze time
without a third-party dependency.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Protocol


class Clock(Protocol):
    """Minimal clock interface used by the engine."""

    def now(self) -> datetime:
        """Return the current timezone-aware UTC time."""


class SystemClock:
    """Production clock."""

    def now(self) -> datetime:
        return datetime.now(UTC)


def utc_now(clock: Clock | None = None) -> datetime:
    """Return now from the given clock, defaulting to the system clock."""
    return (clock or SystemClock()).now()


def compact_utc(moment: datetime) -> str:
    """Format a snapshot timestamp as YYYYMMDDTHHMMSSZ."""
    return moment.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")


def iso_utc(moment: datetime) -> str:
    """Format an ISO-8601 UTC timestamp with a Z suffix."""
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")
