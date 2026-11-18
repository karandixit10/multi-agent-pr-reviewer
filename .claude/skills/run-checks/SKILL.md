---
name: run-checks
description: Run the test suite and linter for this repo. Use before committing, after any code change, or when the user asks whether everything works.
---

# Run tests and lint

## Rules

- Python 3.11+ is required. The system `python3` is 3.9 and too old.
- Find an interpreter in this order: `.venv/bin/python`, `/tmp/prr312/bin/python`, then any `python3.11+` on PATH. If none exist, tell the user and ask before installing (uv, or `python3.12 -m venv .venv && .venv/bin/pip install -e '.[dev]'`).
- Run both checks and report the real output. If anything fails, say so with the failing test names; never claim success without running.
- Do not edit tests to make them pass. Fix the code, or explain why the test is wrong.
- Tests never call the real API (they use a scripted `FakeLLMClient`). They need no `.env`.

## Commands

```sh
PY=.venv/bin/python   # or /tmp/prr312/bin/python
$PY -m ruff check --no-cache src tests
$PY -m pytest -q -p no:cacheprovider -W error
```

`ruff check --fix` is fine for import ordering. Run it again afterwards.

## Before committing

- Stage only intended files; leave untracked scratch such as `report.md`.
- Commit messages are plain: no `Co-Authored-By` trailer and no "Generated with Claude Code" line. The user wants only their own name.
- If git has no identity, pass it per commit: `git -c user.name="Karan Dixit" -c user.email="kdixit@griddynamics.com" commit ...`.
- Do not push or open PRs unless asked.
