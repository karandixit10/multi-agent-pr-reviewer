"""Command-line entry point: ``pr-review --base main --head HEAD``."""

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from pr_reviewer.agent import DEFAULT_MAX_STEPS
from pr_reviewer.editor import EDITOR_MAX_STEPS, consolidate, edit_with_agent
from pr_reviewer.git_diff import GitError, load_review_context
from pr_reviewer.llm import LLMClient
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
        default=Path(".env"),
        help="file of KEY=value settings to load (default: .env)",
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
        help="exit 0 even with critical or high findings or an incomplete review",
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


def load_dotenv(path: Path) -> None:
    """Set ``KEY=value`` lines from ``path`` without overriding the environment."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip().removeprefix("export ").strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = (part.strip() for part in line.split("=", 1))
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            os.environ.setdefault(key, value)


def main(argv: Sequence[str] | None = None, client: LLMClient | None = None) -> int:
    args = _parser().parse_args(argv)
    load_dotenv(args.env_file)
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
