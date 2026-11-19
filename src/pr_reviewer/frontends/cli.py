"""Command-line entry point: ``pr-review --base main --head HEAD``."""

import argparse
import asyncio
import os
import re
import shutil
import sys
import tempfile
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from pr_reviewer.agents.editor import EDITOR_MAX_STEPS, consolidate, edit_with_agent
from pr_reviewer.agents.llm import MODEL_ENV_VAR, LLMClient
from pr_reviewer.agents.loop import DEFAULT_MAX_STEPS
from pr_reviewer.agents.reviewers import (
    DEFAULT_CONTEXT_LINES,
    DEFAULT_MAX_FILE_CHARS,
    DEFAULT_MAX_PROMPT_CHARS,
    run_reviewers,
)
from pr_reviewer.agents.tools import RepoTools
from pr_reviewer.change.git_diff import (
    GitError,
    detect_base_branch,
    load_review_context,
    run_git,
)
from pr_reviewer.change.pr_source import fetch_pull_request, parse_pr_ref
from pr_reviewer.models import (
    BLOCKING_SEVERITIES,
    REVIEWER_NAMES,
    Report,
    ReviewContext,
)
from pr_reviewer.output.report import render_markdown
from pr_reviewer.output.terminal import render_summary, use_color

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_ERROR = 2
EXIT_INCOMPLETE = 3
DEFAULT_MAX_FILES = 100
REPORTS_DIR = "reports"


def default_report_path(label: str, now: datetime | None = None) -> Path:
    """``reports/<label>-<timestamp>.md``, with ``label`` made filename-safe."""
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-.") or "review"
    return Path(REPORTS_DIR) / f"{slug[:80]}-{stamp}.md"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pr-review",
        description="Review a local Git diff with specialized AI agents.",
    )
    parser.add_argument(
        "pr",
        nargs="?",
        help="GitHub pull request to review: a URL or owner/repo#123 "
        "(default: review the local repository)",
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="repository path")
    parser.add_argument(
        "--base",
        help="base revision (default: the remote's default branch, else main/master)",
    )
    parser.add_argument("--head", default="HEAD", help="head revision (default: HEAD)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--staged",
        action="store_true",
        help="review the staged index instead of a commit",
    )
    mode.add_argument(
        "--uncommitted",
        action="store_true",
        help="review the working tree, including unstaged and new files",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=DEFAULT_MAX_FILES,
        help=f"refuse to review more changed files than this (default: {DEFAULT_MAX_FILES})",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would be reviewed and a rough size estimate, without calling the model",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="show each agent's steps and tool calls as they happen",
    )
    parser.add_argument(
        "--quiet", action="store_true", help="no progress or summary on stderr"
    )
    parser.add_argument(
        "--output",
        type=Path,
        help=f"write the report to this file (default: a new file in ./{REPORTS_DIR}/)",
    )
    parser.add_argument(
        "--stdout",
        action="store_true",
        help="print the report instead of saving it",
    )
    parser.add_argument(
        "--reviewer",
        dest="reviewers",
        action="append",
        choices=REVIEWER_NAMES,
        help="reviewer to run; repeat to select several (default: all)",
    )
    parser.add_argument(
        "--editor",
        choices=("agent", "rules"),
        default="agent",
        help="consolidate with the editor agent or deterministic rules",
    )
    parser.add_argument("--model", help="model name (default: $PR_REVIEWER_MODEL)")
    parser.add_argument(
        "--env-file",
        type=Path,
        help=(
            "file of KEY=value settings to load (default: ./.env, unless git "
            "tracks it); only the variables listed in the README are accepted"
        ),
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=DEFAULT_MAX_STEPS,
        help=f"tool-use steps per reviewer agent (default: {DEFAULT_MAX_STEPS})",
    )
    parser.add_argument(
        "--editor-max-steps",
        type=int,
        default=EDITOR_MAX_STEPS,
        help=f"tool-use steps for the editor agent (default: {EDITOR_MAX_STEPS})",
    )
    parser.add_argument(
        "--max-file-chars",
        type=int,
        default=DEFAULT_MAX_FILE_CHARS,
        help="per-file budget for the initial prompt, in characters",
    )
    parser.add_argument(
        "--max-prompt-chars",
        type=int,
        default=DEFAULT_MAX_PROMPT_CHARS,
        help=(
            "total budget for the initial prompt, in characters; files beyond it "
            f"are left for the agents to read (default: {DEFAULT_MAX_PROMPT_CHARS})"
        ),
    )
    parser.add_argument(
        "--context-lines",
        type=int,
        default=DEFAULT_CONTEXT_LINES,
        help=(
            "lines of source shown around each changed hunk "
            f"(default: {DEFAULT_CONTEXT_LINES})"
        ),
    )
    parser.add_argument(
        "--no-fail",
        action="store_true",
        help=(
            "exit 0 even with critical or high findings or an incomplete review; "
            "errors such as every reviewer failing still exit 2"
        ),
    )
    return parser


_EVENT_ICONS = {"thinking": "…", "tool": "→", "submit": "✓"}


def _say(args: argparse.Namespace, message: str) -> None:
    if not args.quiet:
        print(f"pr-review: {message}", file=sys.stderr, flush=True)


async def _review(
    args: argparse.Namespace, context: ReviewContext, client: LLMClient
) -> Report:
    tools = RepoTools(args.repo, context)
    names = args.reviewers or REVIEWER_NAMES
    _say(args, f"running reviewers: {', '.join(names)}")

    def agent_event(agent: str, kind: str, detail: str) -> None:
        _say(args, f"  {agent:<11} {_EVENT_ICONS.get(kind, '·')} {detail}")

    def reviewer_done(name: str, ok: bool) -> None:
        _say(args, f"{name} reviewer {'finished' if ok else 'failed'}")

    result = await run_reviewers(
        context,
        client,
        tools,
        names,
        max_steps=args.max_steps,
        max_file_chars=args.max_file_chars,
        context_lines=args.context_lines,
        max_prompt_chars=args.max_prompt_chars,
        on_done=reviewer_done,
        on_event=agent_event if args.verbose else None,
    )
    if args.editor == "rules":
        return consolidate(result, context, tools.try_read_source)
    _say(args, f"editor consolidating {len(result.findings)} candidate finding(s)")
    return await edit_with_agent(
        result,
        context,
        client,
        tools,
        max_steps=args.editor_max_steps,
        on_event=(lambda kind, detail: agent_event("editor", kind, detail))
        if args.verbose
        else None,
    )


ALLOWED_ENV_KEYS = frozenset(
    {"ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", MODEL_ENV_VAR}
)


def load_dotenv(path: Path) -> list[str]:
    """Set allowed ``KEY=value`` lines without overriding the environment.

    Keys outside ``ALLOWED_ENV_KEYS`` are never exported, because variables
    such as ``GIT_*``, ``LD_*`` or ``PATH`` would change how git subprocesses
    behave. Returns the names of the keys that were ignored.
    """
    ignored: list[str] = []
    if not path.is_file():
        return ignored
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip().removeprefix("export ").strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if not key:
            continue
        if key not in ALLOWED_ENV_KEYS:
            ignored.append(key)
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)
    return ignored


def _is_tracked_by_git(path: Path) -> bool:
    """True when ``path`` is committed to the git work tree that contains it.

    A tracked ``.env`` came from the repository, so it is as untrusted as the
    code under review. Outside a work tree nothing is tracked.
    """
    try:
        out = run_git(path.resolve().parent, "ls-files", "--", path.name)
    except GitError:
        return False
    return bool(out.strip())


def _apply_env_file(args: argparse.Namespace) -> None:
    """Load the settings file, refusing a default ``.env`` that git tracks."""
    path = args.env_file
    if path is None:
        path = Path(".env")
        if path.is_file() and _is_tracked_by_git(path):
            print(
                "pr-review: ignoring ./.env because git tracks it; pass "
                "--env-file to load it anyway",
                file=sys.stderr,
            )
            return
    ignored = load_dotenv(path)
    if ignored:
        print(
            f"pr-review: ignored unsupported keys in {path}: "
            + ", ".join(sorted(set(ignored))),
            file=sys.stderr,
        )


def main(argv: Sequence[str] | None = None, client: LLMClient | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    ref = None
    if args.pr is not None:
        ref = parse_pr_ref(args.pr)
        if ref is None:
            parser.error("expected a GitHub PR URL or owner/repo#123")
        if args.staged or args.uncommitted or args.base or args.head != "HEAD":
            parser.error("a PR cannot be combined with --base, --head, --staged or --uncommitted")
    if ref is None:
        return _run(args, client)
    scratch = Path(tempfile.mkdtemp(prefix="pr-review-"))
    try:
        _say(args, f"fetching {ref} from GitHub")
        try:
            args.base, args.head = fetch_pull_request(ref, scratch)
        except GitError as exc:
            print(f"pr-review: {exc}", file=sys.stderr)
            return EXIT_ERROR
        args.repo = scratch
        return _run(args, client)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _estimate(context: ReviewContext, args: argparse.Namespace) -> str:
    from pr_reviewer.agents.reviewers import render_context

    prompt = render_context(
        context,
        args.max_file_chars,
        context_lines=args.context_lines,
        max_prompt_chars=args.max_prompt_chars,
    )
    # Code with numbered lines runs about 2.5-3 characters per token.
    prompt_tokens = len(prompt) // 3
    calls = len(args.reviewers or REVIEWER_NAMES) * args.max_steps + args.editor_max_steps
    return (
        f"initial prompt about {prompt_tokens:,} tokens per reviewer; "
        f"at most {calls} model calls (typically one per reviewer plus a few for the editor)"
    )


def _run(args: argparse.Namespace, client: LLMClient | None) -> int:
    _apply_env_file(args)
    if args.context_lines < 0 or args.max_prompt_chars < 1:
        print(
            "pr-review: --context-lines must be >= 0 and --max-prompt-chars >= 1",
            file=sys.stderr,
        )
        return EXIT_ERROR
    if args.max_steps < 1 or args.editor_max_steps < 1:
        print("pr-review: step limits must be at least 1", file=sys.stderr)
        return EXIT_ERROR

    snapshot = "staged" if args.staged else "worktree" if args.uncommitted else None
    try:
        base = args.base or detect_base_branch(args.repo)
        _say(args, f"reading diff {base}...{snapshot or args.head}")
        context = load_review_context(args.repo, base, args.head, snapshot=snapshot)
    except GitError as exc:
        print(f"pr-review: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if len(context.files) > args.max_files:
        print(
            f"pr-review: {len(context.files)} changed files exceeds --max-files "
            f"{args.max_files}; raise the limit or review a smaller change",
            file=sys.stderr,
        )
        return EXIT_ERROR
    if args.dry_run:
        print(f"{context.base}...{context.head_name}: {len(context.files)} file(s)")
        for item in context.files:
            print(f"  {item.path}")
        for path in context.withheld:
            print(f"  {path} (withheld: looks like a secrets file)")
        for skipped in context.skipped:
            print(f"  {skipped.path} (skipped: {skipped.reason})")
        if context.files:
            print(_estimate(context, args))
        return EXIT_OK

    if not context.files:
        report = Report(
            base=context.base,
            head=context.head_name,
            files_reviewed=[],
            withheld=context.withheld,
            skipped=context.skipped,
        )
    else:
        if client is None:
            if not os.environ.get("ANTHROPIC_API_KEY"):
                print(
                    "pr-review: set ANTHROPIC_API_KEY (your Bifrost virtual key) "
                    "and ANTHROPIC_BASE_URL",
                    file=sys.stderr,
                )
                return EXIT_ERROR
            from pr_reviewer.agents.llm import AnthropicClient

            client = AnthropicClient(model=args.model)
        _say(args, f"reviewing {len(context.files)} file(s)")
        report = asyncio.run(_review(args, context, client))

    markdown = render_markdown(report)
    target = args.output
    if target is None and not args.stdout:
        target = default_report_path(args.pr or f"{context.base}...{context.head_name}")
    if target is not None:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(markdown, encoding="utf-8")
        print(f"pr-review: wrote {target}", file=sys.stderr)
    else:
        sys.stdout.write(markdown)

    if not args.quiet:
        sys.stderr.write(render_summary(report, color=use_color(sys.stderr)))
        sys.stderr.flush()
    reviewers = set(args.reviewers or REVIEWER_NAMES)
    failed = {e.agent for e in report.errors}
    if context.files and reviewers <= failed:
        print("pr-review: every reviewer failed", file=sys.stderr)
        return EXIT_ERROR
    if args.no_fail:
        return EXIT_OK
    if any(f.finding.severity in BLOCKING_SEVERITIES for f in report.findings):
        return EXIT_FINDINGS
    if report.incomplete_reasons:
        print("pr-review: review incomplete; see the report", file=sys.stderr)
        return EXIT_INCOMPLETE
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
