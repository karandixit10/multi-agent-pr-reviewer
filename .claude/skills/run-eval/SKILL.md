---
name: run-eval
description: Score the reviewer on the labeled sample changes (recall and false positives). Use when the user asks how well the reviewer works, after changing prompts, agents, or grounding, or before claiming a quality improvement.
---

# Run the labeled-diff evaluation

## Rules

- This calls the real model (~150k tokens for one pass). Ask before running if the user has not asked for it, and use `--case` to limit scope while iterating.
- Output varies between runs. One pass is an anecdote; use `--repeat 3` before claiming a rate or a regression.
- Never change a case or its labels to make a score better. Fix the reviewer, or fix a case only when it is genuinely wrong, and say so (the `median()` empty-input finding on `clean-feature-with-tests` is a known flaw in that case).
- Run from the repo root so `./.env` is found. Never print it.

## Commands

```sh
PY=.venv/bin/python   # or /tmp/prr312/bin/python
$PY -m pr_reviewer.evals.harness --list                  # free
$PY -m pr_reviewer.evals.harness                         # all cases
$PY -m pr_reviewer.evals.harness --case off-by-one --repeat 3
```

## Reporting

Give recall (`found/seeded`), clean cases with no findings, tokens, and every unlabeled finding. Treat each false positive and each miss as something to inspect, not just count. State that the cases are simple single-file bugs, so a good score does not show it catches subtle ones.

Cases live in `src/pr_reviewer/evals/cases.py`; a `# @bug:<id>` marker labels a line and is stripped before the reviewers see it.
