# focus-log — a small project built with an AI assistant

This folder is the demo subject for cryo-box. It is not a product: it is a tiny,
realistic project with the same shape as the repositories people build with an
AI assistant — a short brief, an `AGENTS.md` with working rules, one module, one
test file and no third-party dependencies.

The point is the other way round: the project is small enough to read, while
cryo-box does the interesting part — an encrypted, verifiable snapshot, an
upload to the local lab, and a restore drill that runs this project's own tests
on the restored tree.

## What it does

`focus-log` reads a plain-text task list and prints today's focus: at most three
tasks, highest priority first.

```text
!!! ship the restore drill
!! write the failure-path test
! read the diff
water the plants
```

```bash
python3 src/focus.py tasks.txt        # or pipe the list on stdin
python3 -m unittest discover -s tests -q
```

There is no network code, no configuration and no secret: the demo must be
boring to run and easy to verify.

## How it was built

1. The brief was written as a sentence, not as code: "pick today's focus from a
   task list, no dependencies, tests first".
2. The assistant proposed the parser, the stable sort and the CLI; each rule
   landed in `AGENTS.md` so the next session would not re-decide it.
3. Tests were written for the behaviours that could regress quietly: priority
   markers, a negative limit, an empty list.
4. A human read the diff and ran the suite. That review step is the boundary
   between "generated" and "accepted".

## What cryo-box does with it

`lab/registry.lab.yaml` registers this folder as `demo-app` with
`check_cmd: python3 -m unittest discover -s tests -q`. The lab demo runs:

```bash
./scripts/lab-local.sh
./scripts/lab-demo.sh
./scripts/lab-down.sh
```

`lab-demo.sh` takes a snapshot, verifies it remotely, and drills a restore in a
temporary quarantine — the same path a real project takes, against local S3.

## Files

| Path | Purpose |
|---|---|
| `AGENTS.md` | working rules the assistant follows in this project |
| `src/focus.py` | the whole program: parse, pick, render, CLI |
| `tests/test_focus.py` | the checks `check_cmd` runs after a restore |
| `tasks.txt` | a sample list for a first run |
