# AGENTS.md — focus-log (demo subject)

This file is part of the cryo-box demo, not a second copy of the engine rules.
It shows the kind of stable prefix a project built with an AI assistant keeps:
commands, invariants and the shape of the tree.

## Commands

```bash
python3 -m unittest discover -s tests -q   # the only gate
python3 src/focus.py tasks.txt             # manual run
```

## Invariants

1. Standard library only; the demo must run on a bare Python 3.12.
2. Priority is 1 (highest) to 3 (lowest); parse order is preserved inside a
   priority, so the same input always prints the same focus.
3. No network, no configuration, no files written: stdin and one optional path.
4. A change is done when the unit suite passes and the diff stays small enough
   to read in one screen.

## Structure

| Path | Role |
|---|---|
| `src/focus.py` | parse → pick → render → CLI, in that order |
| `tests/test_focus.py` | one test class per behaviour |
| `tasks.txt` | sample input, never parsed by the tests |
