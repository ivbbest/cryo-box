"""Tests for the demo project; run: python3 -m unittest discover -s tests -q."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from focus import Task, parse_tasks, pick, render


class ParseTests(unittest.TestCase):
    def test_priority_markers(self) -> None:
        tasks = parse_tasks("!!! fix\n!! review\n! read\nplain\n# comment\n\n")

        self.assertEqual([task.priority for task in tasks], [1, 2, 3, 3])
        self.assertEqual(tasks[0].title, "fix")
        self.assertEqual(tasks[3].title, "plain")

    def test_empty_and_comment_only_input(self) -> None:
        self.assertEqual(parse_tasks(""), [])
        self.assertEqual(parse_tasks("# just a note\n\n"), [])


class PickTests(unittest.TestCase):
    def test_highest_priority_first_and_stable(self) -> None:
        tasks = [Task("later", 3), Task("now", 1), Task("next", 2), Task("also now", 1)]

        chosen = pick(tasks)

        self.assertEqual([task.title for task in chosen], ["now", "also now", "next"])

    def test_limit_keeps_the_front_of_the_list(self) -> None:
        tasks = [Task("a", 3), Task("b", 2), Task("c", 1)]

        self.assertEqual([task.title for task in pick(tasks, limit=2)], ["c", "b"])
        self.assertEqual(pick(tasks, limit=0), [])

    def test_negative_limit_is_an_error(self) -> None:
        with self.assertRaises(ValueError):
            pick([Task("a", 1)], limit=-1)


class RenderTests(unittest.TestCase):
    def test_block_and_empty_state(self) -> None:
        self.assertEqual(render([Task("write tests", 1)]), "today:\n  1. write tests")
        self.assertEqual(render([]), "today: nothing queued")


if __name__ == "__main__":
    unittest.main()
