"""focus-log: pick today's focus from a plain-text task list.

The module is the whole program. That is deliberate: the demo is about what
cryo-box does with a project, not about the project itself.
"""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_LIMIT = 3


@dataclass(frozen=True)
class Task:
    """One task line: a title and a priority, 1 is the highest."""

    title: str
    priority: int


def parse_tasks(text: str) -> list[Task]:
    """Turn marked lines into tasks, keeping the input order inside a priority.

    A line is skipped when it is empty or starts with ``#``. Leading ``!``
    markers lower the priority: ``!!!`` is 1, ``!!`` is 2, a bare title is 3.
    """
    tasks: list[Task] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        markers = len(line) - len(line.lstrip("!"))
        priority = max(1, 4 - markers) if markers else 3
        line = line.lstrip("!").lstrip()
        if line:
            tasks.append(Task(title=line, priority=priority))
    return tasks


def pick(tasks: list[Task], limit: int = DEFAULT_LIMIT) -> list[Task]:
    """Return at most ``limit`` tasks, highest priority first, order preserved."""
    if limit < 0:
        raise ValueError("limit must not be negative")
    return sorted(tasks, key=lambda task: task.priority)[:limit]


def render(tasks: list[Task]) -> str:
    """Render the chosen tasks as a short block for a terminal."""
    if not tasks:
        return "today: nothing queued"
    lines = ["today:"]
    lines.extend(f"  {index}. {task.title}" for index, task in enumerate(tasks, start=1))
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pick today's focus from a task list.")
    parser.add_argument("path", nargs="?", help="task file; stdin when omitted")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="how many tasks to show")
    args = parser.parse_args(argv)
    text = Path(args.path).read_text(encoding="utf-8") if args.path else sys.stdin.read()
    try:
        chosen = pick(parse_tasks(text), args.limit)
    except ValueError as exc:
        parser.error(str(exc))
    print(render(chosen))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
