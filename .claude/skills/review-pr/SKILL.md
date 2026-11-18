---
name: review-pr
description: Run the multi-agent reviewer on a GitHub PR, the current branch, or uncommitted changes, and report the findings. Use when the user asks to review a PR, branch, or their changes with this tool.
---

# Review a change with pr-review

## Rules

- Run from the repo root so `./.env` (API key, gateway URL) is found. Never print, copy or commit `.env`.
- Always pass `-v` so progress is visible, and `--output <file>` so the report is saved. Write reports outside the repo (e.g. `/tmp/prr-live/`) unless the user names a path.
- Estimate first with `--dry-run` when the change is unfamiliar or large. It makes no model calls. Stop and ask before reviewing more than ~30 files.
- Use `--no-fail` so findings do not turn into a failing shell exit. It forces the exit code to 0 (except exit 2 for errors), so take the verdict from the coloured summary banner (NO ISSUES FOUND, REVIEW SUGGESTED, CHANGES REQUESTED, INCOMPLETE REVIEW) and the saved report, not from `$?`. Without `--no-fail` the codes are 0 ok, 1 critical/high, 2 error, 3 incomplete.
- Real runs call the paid API (~15–70k tokens for small PRs). Do not repeat a run just to re-read output; read the saved report.
- Only public GitHub PRs are supported. Merged PRs show 0 files.

## Commands

```sh
pr-review owner/repo#123 -v --output /tmp/prr-live/report.md --no-fail
pr-review --staged -v --no-fail            # what is about to be committed
pr-review --uncommitted -v --no-fail       # working tree incl. new files
pr-review --base origin/main --head HEAD -v --no-fail
```

If `pr-review` is not on PATH use `<python> -m pr_reviewer.cli ...` with the interpreter from the `run-checks` skill.

## Reporting results

1. Give the verdict, counts by severity, and each finding as `file:line`, title, one-line why.
2. Do not call a finding real until checked against the code. Read the cited lines (fetch the PR if needed) and say what was verified and what was not.
3. A clean report is not proof of a clean change; say so if reviewers failed (exit 3) or files were withheld/skipped.
4. Never post comments to the PR or push anything unless asked.
