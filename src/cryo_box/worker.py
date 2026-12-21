"""Queue worker: claim, run and finish one job at a time."""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from cryo_box.clock import Clock
from cryo_box.paths import Paths
from cryo_box.queue import QueueError, QueueStore
from cryo_box.redact import redact
from cryo_box.registry import Defaults, Project, Target
from cryo_box.run import RunResult, run_project


@dataclass(frozen=True)
class WorkerRun:
    """One claimed job and its outcome."""

    job_id: int
    project: str
    result: RunResult | None
    error: str | None


class Heartbeat:
    """Refresh a job lease while a long run is in progress."""

    def __init__(self, queue: QueueStore, job_id: int, interval: float = 60.0) -> None:
        self.queue = queue
        self.job_id = job_id
        self.interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.queue.heartbeat(self.job_id)
            except QueueError:
                # The lease is gone (expired, stolen or the store failed). The
                # run itself continues; finish/fail will report a stale worker
                # instead of masking the loss, and a dead thread must not take
                # the whole job down.
                return

    def __enter__(self) -> Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join(timeout=2)


def run_one(
    queue: QueueStore,
    *,
    worker: str,
    projects: Mapping[str, Project],
    defaults: Defaults,
    targets: Mapping[str, Target],
    paths: Paths,
    passphrase: str,
    seven_zip: str | None = None,
    clock: Clock | None = None,
    runner: Callable[[str], RunResult] | None = None,
) -> WorkerRun | None:
    """Claim and execute one job. Returns None when the queue is empty."""
    job = queue.claim(worker, clock=clock)
    if job is None:
        return None
    raw_id = job.get("id")
    if not isinstance(raw_id, int):
        raise RuntimeError("claimed job has no id")
    job_id = raw_id
    project_name = str(job["project"])
    project = projects.get(project_name)
    if project is None:
        queue.finish(job_id, status="dead", error="project not found", worker=worker, clock=clock)
        return WorkerRun(job_id, project_name, None, "project not found")

    try:
        with Heartbeat(queue, job_id):
            if runner is not None:
                result = runner(project_name)
            else:
                result = run_project(
                    project_name,
                    project,
                    defaults,
                    paths,
                    passphrase=passphrase,
                    targets=targets,
                    clock=clock,
                    seven_zip=seven_zip,
                )
    except Exception as exc:
        message = redact(f"{type(exc).__name__}: {exc}")
        try:
            status = queue.fail(job_id, message, worker=worker, clock=clock)
        except QueueError as stale:
            return WorkerRun(job_id, project_name, None, f"stale worker: {stale}")
        return WorkerRun(job_id, project_name, None, f"{status}: {message}")

    try:
        if result.status in {"green", "unchanged"}:
            queue.finish(job_id, status="ok", snapshot=result.snapshot, worker=worker, clock=clock)
        elif result.status == "skip":
            # A skipped run delivered nothing: busy lock or unavailable targets.
            # Retry with backoff instead of closing the job as ok.
            status = queue.fail(
                job_id,
                f"run skipped: {result.message or 'no target delivered'}",
                worker=worker,
                clock=clock,
            )
            return WorkerRun(job_id, project_name, result, f"{status}: skipped run")
        else:
            queue.fail(job_id, f"run status {result.status}", worker=worker, clock=clock)
    except QueueError as stale:
        return WorkerRun(job_id, project_name, result, f"stale worker: {stale}")
    return WorkerRun(job_id, project_name, result, None)
