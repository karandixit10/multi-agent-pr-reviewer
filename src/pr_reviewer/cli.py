"""Command-line entry point: ``pr-review --base main --head HEAD``."""

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from pr_reviewer.agent import DEFAULT_MAX_STEPS
from pr_reviewer.editor import EDITOR_MAX_STEPS, consolidate, edit_with_agent
from pr_reviewer.git_diff import GitError, load_review_context, run_git
from pr_reviewer.llm import MODEL_ENV_VAR, LLMClient
from pr_reviewer.models import (
    BLOCKING_SEVERITIES,
    REVIEWER_NAMES,
    Report,
    ReviewContext,
)
from pr_reviewer.report import render_markdown
from pr_reviewer.reviewers import DEFAULT_MAX_FILE_CHARS, run_reviewers
from pr_reviewer.tools import RepoTools

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_ERROR = 2
EXIT_INCOMPLETE = 3


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pr-review",
        description="Review a local Git diff with specialized AI agents.",
    )
    parser.add_argument("--repo", type=Path, default=Path("."), help="repository path")
    parser.add_argument("--base", default="main", help="base revision (default: main)")
    parser.add_argument("--head", default="HEAD", help="head revision (default: HEAD)")
    parser.add_argument("--output", type=Path, help="write the report to this file")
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
        "--no-fail",
        action="store_true",
        help=(
            "exit 0 even with critical or high findings or an incomplete review; "
            "errors such as every reviewer failing still exit 2"
        ),
    )
    return parser


async def _review(
    args: argparse.Namespace, context: ReviewContext, client: LLMClient
) -> Report:
    tools = RepoTools(args.repo, context)
    result = await run_reviewers(
        context,
        client,
        tools,
        args.reviewers or REVIEWER_NAMES,
        max_steps=args.max_steps,
        max_file_chars=args.max_file_chars,
    )
    if args.editor == "rules":
        return consolidate(result, context, tools.try_read_source)
    return await edit_with_agent(
        result, context, client, tools, max_steps=args.editor_max_steps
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
    args = _parser().parse_args(argv)
    _apply_env_file(args)
    if args.max_steps < 1 or args.editor_max_steps < 1:
        print("pr-review: step limits must be at least 1", file=sys.stderr)
        return EXIT_ERROR

    try:
        context = load_review_context(args.repo, args.base, args.head)
    except GitError as exc:
        print(f"pr-review: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if not context.files:
        report = Report(
            base=context.base,
            head=context.head,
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
            from pr_reviewer.llm import AnthropicClient

            client = AnthropicClient(model=args.model)
        report = asyncio.run(_review(args, context, client))

    markdown = render_markdown(report)
    if args.output:
        args.output.write_text(markdown, encoding="utf-8")
        print(f"pr-review: wrote {args.output}", file=sys.stderr)
    else:
        sys.stdout.write(markdown)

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
