# What is implemented and how to run it

`pr-review` runs three specialist AI reviewers (security, correctness, tests) on a code change. An editor agent then merges their findings into one report.

If `pr-review` is not on your PATH, use `python -m pr_reviewer.frontends.cli ...` with a Python 3.11+ interpreter. The same goes for `pr-review-eval` and `python -m pr_reviewer.evals.harness`.

## Setup

```sh
pip install -e '.[dev]'          # Python 3.11+; installs pr-review, pr-review-eval and pr-review-ui
export ANTHROPIC_API_KEY=...     # or put it in ./.env (never commit .env)
export ANTHROPIC_BASE_URL=...    # only if you use a gateway
export PR_REVIEWER_MODEL=...     # optional; or pass --model
```

## Flow

```text
pr-review [owner/repo#N | PR URL | --staged | --uncommitted | (current branch)]
 1. Resolve the change     PR: temp blobless clone + fetch refs/pull/N/head and base
                           --staged: git write-tree
                           --uncommitted: throwaway index, add -A, write-tree
                           default: base auto-detected (origin/HEAD, main, master)
 2. Filter                 secret-looking files withheld; binaries/deletes skipped (listed in report)
                           diff text wrapped in per-run random tags (prompt-injection defence)
 3. Build the prompt       small files whole; larger files as hunk excerpts (±20 lines);
                           .md/.json/.lock etc. diff-only; 60k-char budget, code first
 4. Three reviewers        security | correctness | tests, concurrent tool-use loops
                           read-only tools: read_file, search_code, list_files, get_diff
 5. Editor agent           grounds, merges, rewords, applies a severity floor
                           falls back to rules if the editor fails
 6. Output                 reports/<what>-<timestamp>.md + coloured summary on stderr
```

## Review a change

| Feature | Command |
| --- | --- |
| Public GitHub PR | `pr-review owner/repo#123` or `pr-review https://github.com/owner/repo/pull/123` |
| Current branch against the auto-detected base | `pr-review` |
| Choose base and head | `pr-review --base origin/main --head HEAD` |
| Staged changes | `pr-review --staged` |
| Working tree, including new files | `pr-review --uncommitted` |
| Another local repo | `pr-review --repo /path/to/repo` |

Only public GitHub repositories are supported. A merged PR shows 0 files.

## Control what runs and what it costs

| Feature | Command |
| --- | --- |
| Estimate cost with no model calls | `pr-review owner/repo#123 --dry-run` |
| Cap the number of files (default 100) | `--max-files N` |
| Run only some reviewers | `--reviewer security --reviewer tests` |
| Rule-based editor instead of the agent | `--editor rules` |
| Pick the model | `--model <name>` |
| Step limits (defaults 12 and 10) | `--max-steps N`, `--editor-max-steps N` |
| Prompt size | `--max-prompt-chars N` (default 60000), `--max-file-chars N`, `--context-lines N` (default 20) |
| Load settings from a file | `--env-file path` (default `./.env`) |

## Output

| Feature | Command |
| --- | --- |
| Report saved to `./reports/` (git-ignored) | default, no flag |
| Choose the report path | `--output path.md` |
| Print the report instead of saving | `--stdout` |
| Show each agent step live | `-v` |
| No progress or summary on stderr | `--quiet` |
| Do not fail the shell on findings | `--no-fail` |

Exit codes: `0` ok, `1` critical or high findings, `2` error, `3` incomplete. `--no-fail` forces `0` except for `2`, so read the verdict from the summary banner or the report.

Typical runs:

```sh
pr-review owner/repo#123 --dry-run          # check size first
pr-review owner/repo#123 -v --no-fail       # real review, live steps
pr-review --staged -v --no-fail             # before committing
```

## Web UI

```sh
pr-review-ui                       # open http://127.0.0.1:8000
pr-review-ui --port 9000 --reports-dir ./reports
```

| Feature | How |
| --- | --- |
| Review a public PR | paste `owner/repo#123` or a PR URL, pick reviewers and editor |
| Review local changes | choose a local branch, staged or uncommitted changes, the repo path is prefilled with the project the server runs in; optional base; the repo is only read |
| Estimate cost with no model calls | **Preview** button (`POST /api/preview`) |
| Start a review | **Run review** (`POST /api/runs`), enabled after a preview |
| Watch agents live | log on the page (`GET /api/runs/{id}/events`, Server-Sent Events) |
| Stop a review | **Cancel** (`POST /api/runs/{id}/cancel`); nothing is saved |
| Refresh mid-run | the page reconnects: the log replays and Cancel returns |
| See the result | verdict, findings with the code around each cited line, model, tokens per agent (including cache reads), duration |
| Judge findings | **Real / False positive / Ignore** per finding (`PUT /api/runs/{id}/triage`); the page shows your precision (`GET /api/triage`) |
| Compare runs | tick two runs of the same PR (`GET /api/compare?a=&b=`): in both, only older, only newer |
| Past runs | listed on the page (`GET /api/runs`), read back from `reports/` |
| Markdown report | link on the page (`GET /api/runs/{id}/report.md`) |

It binds to `127.0.0.1` with no sign-in, accepts only public GitHub PRs (or a local repo path you type), and runs one review at a time. The local option can read any git repository on this machine. Install the extra with `pip install -e '.[ui]'`.

## Evaluation

`pr-review-eval` builds a small git repo per case, runs the real pipeline, and scores it. It calls the paid API.

| Feature | Command |
| --- | --- |
| List the 14 cases (no model calls) | `pr-review-eval --list` |
| Run all cases (about 210-230k tokens) | `pr-review-eval` |
| Run one case | `pr-review-eval --case off-by-one` |
| Repeat each case | `pr-review-eval --case off-by-one --repeat 3` |
| Pick the model | `pr-review-eval --model <name>` |

Cases:
- **Single-file bugs (7):** SQL injection, command injection, hardcoded secret, off-by-one, wrong operator, None dereference, untested new branch.
- **Multi-file bugs (4):** the changed file is over 3,000 characters (excerpts only) and the bug depends on unchanged code: return-unit change vs an unchanged caller, removed ownership check, unescaped value beside an unused sanitiser, getter that now returns `None`. A finding must name the unchanged file or symbol to be FOUND; otherwise it is PARTIAL.
- **Clean controls (3):** any finding counts as a false positive.

The harness exits 0 only if every bug is fully FOUND and every control is clean.

## Claude Code skills

In `.claude/skills/`: `/review-pr` (review a PR, branch or uncommitted changes), `/run-checks` (pytest and ruff), `/run-eval` (score the reviewer).

## Tests and lint

```sh
python -m ruff check --no-cache src tests
python -m pytest -q -p no:cacheprovider -W error
```

Tests use a scripted `FakeLLMClient` and never call the real API.

## Implemented

- **Review core:** three concurrent reviewer agents with read-only tools, plus an editor agent with a rule-based fallback. Findings are grounded: the file must be in the diff, the line within 3 of a hunk, and the evidence quoted from the source. Security and correctness reviewers cannot cite unchanged files. The tests reviewer may cite an existing test file.
- **Input modes:** local branch, `--staged`, `--uncommitted`, and any public GitHub PR.
- **Web UI:** `pr-review-ui` with preview, local-repo review, live progress with cancel and reconnect, findings with code, model and token usage, triage with a precision figure, run comparison, and run history, backed by a small HTTP API.
- **Safety:** prompt-injection boundary tags, a secrets deny-list, a restricted `.env` loader, and reviewed code is never executed.
- **Cost control:** prompt caching, hunk excerpts, a total prompt budget, step limits, `--dry-run`. On `pallets/click#3827` (one run each) fresh tokens fell from 504k to 185k.
- **Output:** Markdown report, coloured terminal summary, live `-v` view, exit codes.
- **Evaluation:** 14 labeled cases. In the latest full run (one run, 212,545 tokens) 11/11 seeded bugs were found and 3/3 clean controls were clean.
- **Quality checks:** 255 tests pass and lint is clean.

## Not implemented or not verified

- **Not built:** posting findings back to a PR (inline comments or a GitHub Action), private repositories.
- **Not verified:** Python 3.11 (only 3.12 was tested), very large diffs, recall on subtle bugs.
- **Variance:** output varies between runs, so single runs are anecdotes. Clean controls flipped between runs in earlier repeats.
