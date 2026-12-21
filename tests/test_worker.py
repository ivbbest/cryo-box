"""Tests for the queue worker and inline fallback boundaries."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

from cryo_box.paths import Paths
from cryo_box.queue import QueueError, QueueStore
from cryo_box.registry import Defaults, Project
from cryo_box.run import RunResult
from cryo_box.worker import Heartbeat, run_one


def _project(root: Path) -> Project:
    return Project(path=str(root), include=["src/**"], targets=["disk"])


def _result(project: str) -> RunResult:
    return RunResult(
        project=project,
        status="green",
        snapshot="demo_20261102T190000Z_gabcdef1",
        tree_hash="hash",
        archives=(),
        manifest_path=None,
    )


def test_heartbeat_stops_cleanly_when_the_lease_is_lost() -> None:
    calls: list[int] = []

    class Lost:
        def heartbeat(self, job_id: int) -> None:
            calls.append(job_id)
            raise QueueError("lease lost")

    heartbeat = Heartbeat(Lost(), 7, interval=0.001)  # type: ignore[arg-type]
    heartbeat._run()

    assert calls == [7]


def test_worker_claims_and_completes(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    queue = QueueStore(tmp_path / "state")
    queue.enqueue("demo")

    outcome = run_one(
        queue,
        worker="test",
        projects={"demo": _project(root)},
        defaults=Defaults(),
        targets={},
        paths=Paths(tmp_path / "cache"),
        passphrase="test",
        runner=lambda project: _result(project),
    )

    assert outcome is not None
    assert outcome.error is None
    assert queue.counts()["ok"] == 1
    assert queue.list_jobs()[0]["snapshot"] == "demo_20261102T190000Z_gabcdef1"


def test_worker_retries_failure_then_dead(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    queue = QueueStore(tmp_path / "state")
    queue.enqueue("demo")

    class FixedClock:
        def __init__(self) -> None:
            self.moment = datetime(2026, 11, 2, 19, 0, 0, tzinfo=UTC)

        def now(self) -> datetime:
            return self.moment

    def boom(_: str) -> RunResult:
        raise RuntimeError("boom")

    clock = FixedClock()
    outcomes = []
    for attempt in range(3):
        clock.moment = datetime(2026, 11, 2, 19, 10 * attempt, 0, tzinfo=UTC)
        outcome = run_one(
            queue,
            worker="test",
            projects={"demo": _project(root)},
            defaults=Defaults(),
            targets={},
            paths=Paths(tmp_path / "cache"),
            passphrase="test",
            clock=clock,
            runner=boom,
        )
        outcomes.append(outcome)

    assert all(item is not None and item.error for item in outcomes)
    assert queue.counts()["dead"] == 1


def test_worker_unknown_project_is_dead(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    queue = QueueStore(tmp_path / "state")
    queue.enqueue("missing")

    outcome = run_one(
        queue,
        worker="test",
        projects={},
        defaults=Defaults(),
        targets={},
        paths=Paths(tmp_path / "cache"),
        passphrase="test",
        runner=lambda project: _result(project),
    )

    assert outcome is not None
    assert outcome.error == "project not found"
    assert queue.counts()["dead"] == 1
