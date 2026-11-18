# Multi-agent PR Reviewer

A Python proof of concept for reviewing pull requests with specialized AI agents.

## Use case

Reduce manual review effort and identify actionable issues earlier. Security,
correctness, and test-coverage reviewer agents independently investigate a Git
diff and the surrounding code. An editor agent verifies and consolidates their
findings into a Markdown report.

## How it works

```mermaid
flowchart LR
    diff[Git diff and source] --> sec[Security agent]
    diff --> cor[Correctness agent]
    diff --> tst[Tests agent]
    sec --> ground[Grounding check]
    cor --> ground
    tst --> ground
    ground --> editor[Editor agent]
    editor --> report[Markdown report]
```

1. Read the local Git diff (`base...head`) and the head-revision source of each
   changed file.
2. Run the three reviewer agents concurrently. Each starts from the diff, then
   uses read-only tools (`read_file`, `search_code`, `list_files`, `get_diff`)
   to investigate callers, validation, and tests before calling
   `submit_findings`.
3. Validate every finding with Pydantic and drop any that are not grounded in
   the change: unknown file, line far from a changed hunk, or evidence that
   does not appear in the source.
4. The editor agent merges duplicates by meaning, verifies doubtful claims with
   the same tools, rejects weak findings with a reason, and rewrites the rest.
   If it fails, a deterministic rule-based merge is used instead.
5. Write a report with file, line, severity, reviewers, evidence, suggested
   fix, everything that was filtered out, and per-agent token usage.

Agents only see Git objects at the head revision. They cannot write files or
run reviewed code. Each agent has a step limit, and the last step forces it to
submit.

## Stack

Python 3.11+, Pydantic, asyncio, Git, and the Anthropic Messages API, called
directly or through an Anthropic-compatible gateway such as Bifrost.

## Development

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'
pytest
ruff check src tests
```

Tests use a scripted fake model client and temporary Git repositories; they
never call a real API.

## Configuration

| Variable | Purpose |
| --- | --- |
| `ANTHROPIC_BASE_URL` | Gateway endpoint, for Bifrost `https://<your-bifrost-host>/anthropic` |
| `ANTHROPIC_API_KEY` | Your Bifrost virtual key (`sk-bf-...`) or Anthropic key |
| `PR_REVIEWER_MODEL` | Model name allowed by your key (default `claude-opus-4-5`) |

`pr-review` loads `KEY=value` lines from `.env` in the current directory (or
`--env-file PATH`); variables already set in your shell take precedence. Only
the three variables above are accepted. Any other key, such as `GIT_DIR`,
`LD_PRELOAD` or `PATH`, is ignored with a warning, because it would change how
the git subprocesses behave.

The default `./.env` is skipped when git tracks it: a committed `.env` comes
from the repository under review and could redirect your API key to another
host. Pass `--env-file` to load it anyway. `.env` files are git-ignored; never
commit credentials. If `ANTHROPIC_AUTH_TOKEN` is also set in your shell, unset
it so the SDK does not send a different credential.

## Usage

```sh
export ANTHROPIC_BASE_URL=https://<your-bifrost-host>/anthropic
export ANTHROPIC_API_KEY=sk-bf-...
export PR_REVIEWER_MODEL=<opus model name from Bifrost>
pr-review                             # current branch against the default branch
pr-review https://github.com/owner/repo/pull/123   # any public PR
pr-review owner/repo#123              # same, shorthand
pr-review --staged                    # what you are about to commit
pr-review --uncommitted               # working tree, including new files
```

Progress and a colored summary (verdict, severity counts, one line per finding) go
to stderr. The full report is saved to `reports/<what>-<timestamp>.md` (the folder
is created and git-ignored); use `--output FILE` to choose a path or `--stdout`
to print it instead. Color is used only on a terminal and honours `NO_COLOR`;
`--quiet` silences stderr. Add `-v` to watch each agent's steps and tool calls
live.

A PR argument makes a temporary blobless clone, fetches `refs/pull/<n>/head`
(fork PRs included) and the PR's base branch, reviews it, and deletes the clone.
Nothing from the PR is checked out or run. Only public GitHub repositories are
supported; `GITHUB_TOKEN`, if set, is used only to look up the base branch. A PR
that is already merged shows no changes.

Options:

- `--dry-run`: list what would be reviewed with a rough size estimate, without
  calling the model.
- `--max-files N`: refuse changes touching more than N reviewable files
  (default 100).
- `--base REV` / `--head REV`: the change to review. `--base` defaults to the
  remote's default branch (`origin/HEAD`), then `main`, `master`, `develop` or
  `trunk`.
- `--staged` / `--uncommitted`: review the index or the working tree instead of
  `--head`, against the merge base with `--base`. Neither touches your index or
  files; they only write unreachable Git objects.
- `--quiet`: no progress or summary on stderr.
- `--reviewer {security,correctness,tests}`: run only selected reviewers
  (repeatable).
- `--editor {agent,rules}`: consolidate with the editor agent (default) or
  deterministic rules only.
- `--max-steps N` / `--editor-max-steps N`: tool-use steps per reviewer agent
  (default 12) and for the editor agent (default 10).
- `--model NAME`: overrides `PR_REVIEWER_MODEL`.
- `--max-file-chars N`: per-file budget for the initial prompt. Agents can read
  more with their tools.
- `--context-lines N` (default 20): source lines shown around each changed hunk.
  Files under about 3,000 characters are sent whole; larger ones get excerpts.
  Prose and data files (`.md`, `.rst`, `.txt`, `.json`, ...) show only their diff.
- `--max-prompt-chars N` (default 60,000): total budget for the initial prompt.
  Code is included before prose; files that do not fit are listed so the agents
  read them with `get_diff` and `read_file`. At least one file is always sent.
- `--no-fail`: exit 0 despite critical or high findings or an incomplete review.
  It does not hide exit code 2, so a CI job still fails when the tool did no
  review at all.

Exit codes: `0` complete review with no critical or high findings, `1` critical
or high findings present, `2` Git error, missing API key, or every reviewer
failed, `3` review incomplete (a reviewer failed or returned invalid output, so
findings may be missing). A critical or high finding wins over `3`.

The editor can merge and reword findings but never lowers a finding below its
strongest source. A critical or high finding it rejects stays in the report,
marked as disputed. The report lists changed files that were not reviewed:
withheld secrets files, deleted files, binary files and pure renames.

Prompt caching is on: each step marks the conversation so far as cacheable, so
later steps of the same agent read it back at a fraction of the price. The report
and terminal summary show cached reads separately from fresh tokens. Each agent
has its own cache, because the system prompts differ.

Cost scales with steps: a full run is four agents with up to 12, 12, 12, and 10
model calls, and each call resends the conversation so far.

## Project structure

```text
src/pr_reviewer/
  models.py          # Finding schema and shared review data
  git_diff.py        # Safe git invocation and unified-diff parsing
  llm.py             # Model client (Anthropic SDK, gateway-compatible)
  tools.py           # Read-only repository tools for agents
  agent.py           # Tool-use loop with step and context budgets
  reviewers.py       # Reviewer agent prompts and concurrent runs
  editor.py          # Grounding check, editor agent, rule-based fallback
  report.py          # Markdown rendering
  cli.py             # pr-review command
tests/               # pytest suite with scripted fake model client
```

## Status

MVP. The local agentic workflow is implemented; evaluation and GitHub
integration are not.

## Evaluation

`pr-review-eval` runs the full pipeline (real model, so it costs tokens) on nine
small labeled changes: seven with one seeded bug each (SQL injection, command
injection, hard-coded secret, off-by-one, wrong sign, removed None guard,
untested branch) and two clean controls. A bug counts as found when a finding is
in the same file within 3 lines of the labeled line. Any finding on a clean case
is listed as a false positive; extra findings on buggy cases are listed for
manual review.

```sh
pr-review-eval --list            # no model calls
pr-review-eval                   # all cases, about 150k tokens
pr-review-eval --case off-by-one --repeat 3
```

The cases are deliberately simple and single-file, and output varies between
runs, so a perfect score shows the pipeline works on textbook bugs, not that it
catches subtle ones. Add harder cases to `src/pr_reviewer/evals/cases.py`.

## Milestones

- [x] Read local diffs and surrounding source without executing reviewed code.
- [x] Add a configurable LLM provider and specialized reviewer prompts.
- [x] Execute reviewers concurrently and consolidate their findings.
- [x] Generate Markdown reports with source references.
- [x] Turn reviewers and the editor into tool-using agents.
- [x] Evaluate valid findings and known-bug detection on labeled sample diffs
      (nine simple cases; harder and multi-file cases still to add).
- [ ] Add optional GitHub pull request integration.
