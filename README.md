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
    src["Change<br/>(PR URL, branch, --staged, --uncommitted)"] --> ctx[Diff and source<br/>secrets withheld]
    ctx --> sec[Security agent]
    ctx --> cor[Correctness agent]
    ctx --> tst[Tests agent]
    sec --> ground[Grounding check]
    cor --> ground
    tst --> ground
    ground --> editor[Editor agent]
    editor --> report[reports/*.md<br/>+ colored summary]
```

1. **Pick the change.** A GitHub PR (`owner/repo#123` or its URL) is fetched into a
   temporary blobless clone; otherwise the local `base...head` range, the staged
   index (`--staged`) or the working tree (`--uncommitted`). The base branch is
   auto-detected when `--base` is not given.
2. **Build the context.** Parse the diff, withhold files that look like secrets,
   list binary, deleted and renamed files as "not reviewed", and build one prompt:
   each diff plus source around its hunks (small files whole, prose files
   diff-only, total capped by `--max-prompt-chars`).
3. **Run the three reviewers concurrently.** Each starts from that prompt, then
   uses read-only tools (`read_file`, `search_code`, `list_files`, `get_diff`) to
   check callers, validation and tests before calling `submit_findings`. With
   `-v` you see each step and tool call as it happens.
4. **Ground the findings.** Validate every finding with Pydantic and drop any that
   are not supported by the change: unknown file, line far from a changed hunk,
   or evidence that does not appear in the source. (The tests reviewer may also
   cite an existing, unchanged test file.)
5. **Edit.** The editor agent merges duplicates by meaning, verifies doubtful
   claims with the same tools, rejects weak findings with a reason, and rewrites
   the rest. If it fails, a deterministic rule-based merge is used instead.
6. **Report.** Save a Markdown report (verdict, findings table, per-file table,
   evidence, suggested fix, what was filtered out, token usage) to `reports/` and
   print a colored summary on stderr.

Agents only see Git objects at the head revision. They cannot write files or run
reviewed code, and PR code is never checked out or executed. Untrusted content is
wrapped in per-run random tags, and the prompts tell agents to ignore instructions
found inside it. Each agent has a step limit, and the last step forces it to
submit.

## What's been added

Beyond the original local-diff reviewer:

| Area | What it does |
| --- | --- |
| Agentic reviewers and editor | Tool-using agents with step and context budgets, instead of one-shot prompts. |
| Hardening | Prompt-injection defence, secrets-file withholding, a restricted `.env` loader, grounding of every finding, severity floor for the editor, and an "incomplete review" signal (exit code 3) when a reviewer fails. |
| Review any public PR | `pr-review owner/repo#123` fetches the PR into a temporary clone and reviews it. |
| Review before committing | `--staged` and `--uncommitted`, plus automatic base-branch detection. |
| Live feedback | Progress on stderr, `-v` for every agent step and tool call, and a colored verdict summary. |
| Better reports | Verdict line, findings-at-a-glance table, per-file table, severity badges, token totals, saved to a git-ignored `reports/` folder. |
| Cost controls | Prompt caching, smaller prompts (`--context-lines`, `--max-prompt-chars`), `--max-files`, and `--dry-run` with a size estimate. |
| Evaluation | `pr-review-eval` scores recall and false positives on labeled sample changes. |
| Local web UI | `pr-review-ui`: review a public PR or a local repo, preview cost, watch agents live (cancel, reconnect), see findings with code, model and token usage, triage findings and compare runs. |
| Claude Code skills | `review-pr`, `run-checks` and `run-eval` in `.claude/skills/`. |

## Stack

Python 3.11+, Pydantic, asyncio, Git, and the Anthropic Messages API, called
directly or through an Anthropic-compatible gateway such as Bifrost.

## Development

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[dev]'   # '.[ui]' alone adds just the web UI
pytest
ruff check src tests
```

Tests use a scripted fake model client and temporary Git repositories; they
never call a real API. In Claude Code, the `run-checks`, `review-pr` and
`run-eval` skills in `.claude/skills/` describe how to run the checks, a review
and the evaluation safely.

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

## Web UI

```sh
pip install -e '.[ui]'
pr-review-ui                      # then open http://127.0.0.1:8000
pr-review-ui --port 9000 --reports-dir ./reports
```

A local page for reviewing a public GitHub PR, or a repository on this machine, without the command line. It reads
`ANTHROPIC_API_KEY` from `.env` on the server; the browser never sees the key.

1. Choose what to review: a public PR (paste `owner/repo#123` or a PR URL), or a
   local repository (enter its path, pick a branch, staged or uncommitted changes,
   and optionally a base; the path is prefilled with the project the server was started in). The local repository is only read. Then tick the
   reviewers and pick the editor
   (`agent`, or `rules`: a fixed program merges the findings, so the editor step
   makes no model call; the reviewers still do).
2. **Preview** fetches the PR and lists the files and a token estimate, with no
   model calls. **Run review** is enabled only after a preview with files.
3. While it runs, each agent step streams into a log. **Cancel** stops the agents
   and saves nothing. If you refresh the page mid-run it reconnects: the log
   replays and Cancel comes back.
4. The result shows the verdict, severity counts, each finding with the code around
   the cited line (highlighted), evidence and suggested fix, the model used, fresh
   and cached tokens, duration, a token table per agent, and a link to the Markdown
   report. Past runs are listed and can be re-opened; they are read back from
   `reports/` (a `.json` and `.md` per run).
5. **Triage:** mark each finding Real, False positive or Ignore. Verdicts are saved
   with the run, and the page shows your precision (real out of real plus false
   positive).
6. **Compare:** tick two runs of the same PR to see which findings are in both, only
   in the older run, or only in the newer one. Findings match on file and a line
   within 3, so a reworded title still matches.

HTTP API behind the page:

| Endpoint | Purpose |
| --- | --- |
| `GET /api/config` | model, reviewers, whether the key is set, whether a run is active |
| `POST /api/preview` | `{source, pr, base, reviewers, editor}` -> files and token estimate (no model calls). `source` is `pr` (default), `branch`, `staged` or `uncommitted`; for the last three `pr` is a local repo path |
| `POST /api/runs` | same body; starts a review and returns `{run_id}` |
| `POST /api/runs/{id}/cancel` | stop a running review |
| `GET /api/runs/{id}/events` | live steps as Server-Sent Events |
| `GET /api/runs/{id}` | JSON result: verdict, findings, model, usage |
| `GET /api/runs/{id}/report.md` | the Markdown report |
| `PUT /api/runs/{id}/triage` | `{index, verdict}` with `real`, `false_positive`, `ignore` or `null` to clear |
| `GET /api/triage` | counts of your verdicts and precision |
| `GET /api/compare?a=&b=` | findings in both, only in `a`, only in `b` (same PR only) |
| `GET /api/runs` | history |

Limits: it binds to `127.0.0.1` and has no sign-in, so do not expose it to a
network. The local-repo option can read any git repository on this machine, which
is another reason to keep it off a network. Only `https://github.com` PR URLs and
`owner/repo#N` are accepted for PRs, one
review runs at a time (a second request gets 409), and a server restart loses a
run in progress (finished runs reload). Runs saved before code snippets were added
show no code. Compare matches by file and line only; it does not judge whether two
findings describe the same problem. It shows tokens, not dollars. Tested in
Chrome only (desktop and 375px wide), not Safari or a real touch device.

## Project structure

```text
src/pr_reviewer/
  models.py            # Finding schema and shared review data (used by everything)
  change/              # 1. Get the change to review
    git_diff.py        #    safe git invocation, diff parsing, base detection, snapshots
    pr_source.py       #    PR URL parsing, temporary clone, fetch and prefetch
    sensitive.py       #    secrets-file deny-list
    lines.py           #    git-compatible line splitting
  agents/              # 2. Review it
    llm.py             #    model client (Anthropic SDK, gateway-compatible), prompt caching
    loop.py            #    tool-use loop with step and context budgets, live events
    tools.py           #    read-only repository tools for agents
    untrusted.py       #    per-run boundary tags for untrusted content
    reviewers.py       #    reviewer prompts, prompt building, concurrent runs
    editor.py          #    grounding check, editor agent, rule-based fallback
  output/              # 3. Present it
    report.py          #    Markdown rendering and the verdict
    terminal.py        #    coloured terminal summary
  frontends/           # 4. Drive it
    cli.py             #    pr-review command
    web.py             #    pr-review-ui: FastAPI app, live events, history
    service.py         #    pipeline steps used by the web UI
    static/index.html  #    the web page
  evals/               # 5. Score it: labeled cases and the pr-review-eval harness
tests/                 # pytest suite with scripted fake model client
docs/                  # usage guide
.claude/skills/        # review-pr, run-checks, run-eval for Claude Code
reports/               # saved reviews (git-ignored)
```

Data flows `change -> agents -> output`, and `frontends` calls all three. Imports only
go forward in the order `models`, `change`, `agents`, `output`, `frontends`, `evals`, never
backwards (checked by reading every import). `output` depends only on `models`.

## Status

A working proof of concept. It reviews local changes and public GitHub PRs and has
been run against real PRs, but quality is only lightly measured:

- The labeled evaluation has fourteen small cases (nine single-file, five
  multi-file). A perfect score on them shows the pipeline works on fairly direct
  bugs, not that it catches subtle ones.
- On the four multi-file bugs (changed file shown as hunk excerpts only) recall was
  12/12 over three runs, so excerpts did not hide those bugs. Larger or subtler
  cases are untested.
- The latest full run (14 cases, about 212k tokens, one run) found 11/11 seeded
  bugs with 3/3 clean controls clean. An earlier full run had 1/3 clean; both
  misses were flaws in the sample cases, which are now fixed. One run is not a
  guarantee, since controls flipped between runs in repeats.
- The clean controls are fair by construction (they carry tests for the new code),
  so a clean score does not show the reviewer never raises "add more tests" nits.
- Output varies between runs (findings and step counts), so single runs are
  anecdotes.
- The web UI was tested in Chrome only and has no sign-in; keep it on localhost.
- Only public GitHub repositories are supported, and nothing is posted back to the
  PR. The suite has only been run on Python 3.12.

## Evaluation

`pr-review-eval` runs the full pipeline (real model, so it costs tokens) on
small labeled changes: seven with one seeded bug each (SQL injection, command
injection, hard-coded secret, off-by-one, wrong sign, removed None guard,
untested branch) and two clean controls (a refactor and a feature, both with
tests). A bug counts as found when a finding is
in the same file within 3 lines of the labeled line. Any finding on a clean case
is listed as a false positive; extra findings on buggy cases are listed for
manual review.

Five more cases are multi-file: the changed file is larger than 3,000 characters
(so the prompt shows only hunk excerpts) and the bug depends on unchanged code
elsewhere, such as a caller that relies on a removed guard or a changed return
type. The label sits on the changed line, because findings may only cite changed
lines. To count as FOUND, a finding must also mention the unchanged file or
symbol that makes it a bug; on the right line without that, it is PARTIAL. The
fifth is a clean control: it adds a helper, with tests, and breaks no caller.

```sh
pr-review-eval --list            # no model calls
pr-review-eval                   # all 14 cases, about 210-230k tokens
pr-review-eval --case off-by-one --repeat 3
```

The single-file cases are deliberately simple, and output varies between
runs, so a perfect score shows the pipeline works on textbook bugs, not that it
catches subtle ones. Add harder cases to `src/pr_reviewer/evals/cases.py`.

## Milestones

- [x] Read local diffs and surrounding source without executing reviewed code.
- [x] Add a configurable LLM provider and specialized reviewer prompts.
- [x] Execute reviewers concurrently and consolidate their findings.
- [x] Generate Markdown reports with source references.
- [x] Turn reviewers and the editor into tool-using agents.
- [x] Evaluate valid findings and known-bug detection on labeled sample diffs
      (fourteen simple cases, including five multi-file).
- [x] Review any public GitHub PR by URL; review staged and uncommitted changes.
- [x] Progress output, colored summary, and saved reports.
- [x] Prompt caching and smaller prompts.
- [x] Add multi-file evaluation cases where the bug is outside the changed lines.
- [x] Local web UI and HTTP API.
- [ ] Post findings back to a pull request (inline comments or a GitHub Action).
- [ ] Support private repositories.
