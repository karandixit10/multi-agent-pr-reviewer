"""Pipeline steps shared by front ends that are not the command line (the web UI).

These call the same library functions as ``cli.py``: PR parsing and fetching,
``load_review_context``, ``run_reviewers`` and the editor.
"""

import re
from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from pr_reviewer.agents.editor import consolidate, edit_with_agent
from pr_reviewer.agents.llm import LLMClient
from pr_reviewer.agents.reviewers import (
    DEFAULT_CONTEXT_LINES,
    DEFAULT_MAX_FILE_CHARS,
    DEFAULT_MAX_PROMPT_CHARS,
    render_context,
    run_reviewers,
)
from pr_reviewer.agents.tools import RepoTools
from pr_reviewer.change.git_diff import load_review_context
from pr_reviewer.change.pr_source import fetch_pull_request, parse_pr_ref
from pr_reviewer.models import REVIEWER_NAMES, SEVERITY_ORDER, Report, ReviewContext
from pr_reviewer.output.report import verdict, verdict_level

DEFAULT_MAX_FILES = 100
DEFAULT_MAX_STEPS = 12
DEFAULT_EDITOR_MAX_STEPS = 10

EventHook = Callable[[str, str, str], None]  # agent, kind, detail


class ServiceError(Exception):
    """A problem with the request that the user can act on."""


def load_pull_request(
    text: str, scratch: Path, max_files: int = DEFAULT_MAX_FILES
) -> tuple[str, Path, ReviewContext]:
    """Fetch a public PR into ``scratch``; return (label, repo path, context)."""
    ref = parse_pr_ref(text)
    if ref is None:
        raise ServiceError("expected a GitHub PR URL or owner/repo#123")
    base, head = fetch_pull_request(ref, scratch)
    context = load_review_context(scratch, base, head)
    if len(context.files) > max_files:
        raise ServiceError(
            f"{len(context.files)} changed files exceeds the limit of {max_files}"
        )
    return str(ref), scratch, context


def estimate(
    context: ReviewContext,
    reviewers: Sequence[str],
    max_steps: int = DEFAULT_MAX_STEPS,
    editor_max_steps: int = DEFAULT_EDITOR_MAX_STEPS,
) -> dict[str, int]:
    prompt = render_context(
        context,
        DEFAULT_MAX_FILE_CHARS,
        context_lines=DEFAULT_CONTEXT_LINES,
        max_prompt_chars=DEFAULT_MAX_PROMPT_CHARS,
    )
    return {
        # Numbered code runs about 2.5-3 characters per token.
        "prompt_tokens_per_reviewer": len(prompt) // 3,
        "max_model_calls": len(reviewers) * max_steps + editor_max_steps,
    }


def preview(label: str, context: ReviewContext, reviewers: Sequence[str]) -> dict:
    return {
        "pr": label,
        "base": context.base,
        "head": context.head_name,
        "files": [f.path for f in context.files],
        "withheld": list(context.withheld),
        "skipped": [{"path": s.path, "reason": s.reason} for s in context.skipped],
        "reviewers": list(reviewers),
        **(estimate(context, reviewers) if context.files else {}),
    }


async def run_review(
    repo: Path,
    context: ReviewContext,
    client: LLMClient,
    *,
    reviewers: Sequence[str] = REVIEWER_NAMES,
    editor: str = "agent",
    on_event: EventHook | None = None,
    on_done: Callable[[str, bool], None] | None = None,
) -> Report:
    tools = RepoTools(repo, context)
    result = await run_reviewers(
        context,
        client,
        tools,
        reviewers,  # type: ignore[arg-type]
        max_steps=DEFAULT_MAX_STEPS,
        on_done=on_done,
        on_event=on_event,
    )
    if editor == "rules":
        return consolidate(result, context, tools.try_read_source)
    return await edit_with_agent(
        result,
        context,
        client,
        tools,
        max_steps=DEFAULT_EDITOR_MAX_STEPS,
        on_event=(lambda kind, detail: on_event("editor", kind, detail))
        if on_event
        else None,
    )


def empty_report(context: ReviewContext) -> Report:
    return Report(
        base=context.base,
        head=context.head_name,
        files_reviewed=[],
        withheld=context.withheld,
        skipped=context.skipped,
    )


def usage_summary(report: Report) -> dict[str, Any]:
    """Per-agent and total token usage. ``fresh`` is billed input plus output."""
    agents = {}
    total = {
        "steps": 0,
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }
    for name, u in report.usage.items():
        agents[name] = u.model_dump()
        for key in total:
            total[key] += getattr(u, key)
    total["fresh_tokens"] = (
        total["input_tokens"] + total["cache_write_tokens"] + total["output_tokens"]
    )
    return {"agents": agents, "total": total}


def result_dict(
    report: Report,
    markdown: str,
    *,
    run_id: str,
    label: str,
    model: str,
    reviewers: Sequence[str],
    editor: str,
    started: datetime,
    duration_s: float,
) -> dict[str, Any]:
    return {
        "id": run_id,
        "pr": label,
        "model": model,
        "reviewers": list(reviewers),
        "editor": editor,
        "started_at": started.isoformat(timespec="seconds"),
        "duration_s": round(duration_s, 1),
        "base": report.base,
        "head": report.head,
        "verdict": verdict_level(report),
        "verdict_text": verdict(report),
        "counts": {
            severity: sum(
                1 for f in report.findings if f.finding.severity == severity
            )
            for severity in SEVERITY_ORDER
        },
        "findings": [f.model_dump(mode="json") for f in report.findings],
        "files_reviewed": report.files_reviewed,
        "withheld": report.withheld,
        "skipped": [s.model_dump(mode="json") for s in report.skipped],
        "errors": [e.model_dump(mode="json") for e in report.errors],
        "incomplete_reasons": report.incomplete_reasons,
        "usage": usage_summary(report),
        "markdown": markdown,
    }


def report_basename(label: str, now: datetime) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", label).strip("-.") or "review"
    return f"{slug[:80]}-{now.strftime('%Y%m%d-%H%M%S')}"
