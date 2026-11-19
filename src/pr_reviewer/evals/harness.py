"""Run the reviewer on labeled sample changes and score what it finds.

Recall: a bug counts as found when a reported finding is in the same file and
within ``LINE_TOLERANCE`` lines of a labeled line. Multi-file cases name
unchanged code (``BugLabel.related``) that a finding must also mention to be
FOUND; a finding on the right line that does not is PARTIAL. Clean cases measure false
alarms: any finding there is a false positive. Findings elsewhere in a buggy
case are reported as "unlabeled" because they may be valid extra catches.
"""

import argparse
import asyncio
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from pr_reviewer.agents.llm import LLMClient
from pr_reviewer.evals.cases import CASES, Case
from pr_reviewer.models import ConsolidatedFinding, Report

LINE_TOLERANCE = 3
_MARKER = re.compile(r"\s*# @bug:(\w+)\s*$")


@dataclass
class CaseResult:
    case: Case
    findings: list[ConsolidatedFinding]
    found: dict[str, bool]
    # Found AND the finding mentions the unchanged code that makes it a bug.
    grounded: dict[str, bool]
    unlabeled: list[ConsolidatedFinding]
    tokens: int = 0
    errors: list[str] = field(default_factory=list)

    @property
    def false_positives(self) -> int:
        return len(self.findings) if self.case.clean else 0


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        check=True,
        capture_output=True,
    )


def build_repo(case: Case, root: Path) -> tuple[Path, dict[str, list[tuple[str, int]]]]:
    """Commit base on ``main`` and head on ``feature``; return labeled lines."""
    repo = root / case.name
    repo.mkdir(parents=True)
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "eval@example.com")
    _git(repo, "config", "user.name", "eval")
    for name, text in case.base.items():
        (repo / name).write_text(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    labeled: dict[str, list[tuple[str, int]]] = {}
    for name, text in case.head.items():
        cleaned = []
        for number, line in enumerate(text.split("\n"), start=1):
            match = _MARKER.search(line)
            if match:
                labeled.setdefault(match.group(1), []).append((name, number))
                line = _MARKER.sub("", line)
            cleaned.append(line)
        (repo / name).write_text("\n".join(cleaned))
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "change")
    return repo, labeled


def score(
    case: Case,
    report: Report,
    labeled: dict[str, list[tuple[str, int]]],
) -> CaseResult:
    found = {bug.id: False for bug in case.bugs}
    grounded = dict(found)
    related = {bug.id: bug.related.lower() for bug in case.bugs}
    matched: set[int] = set()
    for index, item in enumerate(report.findings):
        for bug_id, spots in labeled.items():
            if any(
                item.finding.file == path
                and abs(item.finding.line - line) <= LINE_TOLERANCE
                for path, line in spots
            ):
                found[bug_id] = True
                f = item.finding
                text = f"{f.title} {f.explanation} {f.evidence} {f.suggested_fix}".lower()
                if related.get(bug_id, "") in text:
                    grounded[bug_id] = True
                matched.add(index)
    unlabeled = [f for i, f in enumerate(report.findings) if i not in matched]
    # Cache writes are billed input too; cache reads are counted separately.
    tokens = sum(
        u.input_tokens + u.cache_write_tokens + u.output_tokens
        for u in report.usage.values()
    )
    return CaseResult(
        case=case,
        findings=list(report.findings),
        found=found,
        grounded=grounded,
        unlabeled=unlabeled,
        tokens=tokens,
        errors=[f"{e.agent}: {e.message}" for e in report.errors],
    )


async def run_case(case: Case, root: Path, client: LLMClient) -> CaseResult:
    from pr_reviewer.agents.editor import edit_with_agent
    from pr_reviewer.agents.reviewers import run_reviewers
    from pr_reviewer.agents.tools import RepoTools
    from pr_reviewer.change.git_diff import load_review_context

    repo, labeled = build_repo(case, root)
    context = load_review_context(repo, "main", "feature")
    tools = RepoTools(repo, context)
    result = await run_reviewers(context, client, tools)
    report = await edit_with_agent(result, context, client, tools)
    return score(case, report, labeled)


def verdict_for(result: CaseResult, bug_id: str) -> str:
    if not result.found[bug_id]:
        return "MISSED"
    return "FOUND" if result.grounded[bug_id] else "PARTIAL"


def summarize(results: list[CaseResult]) -> str:
    bugs = [(r, b) for r in results for b in r.case.bugs]
    caught = sum(1 for r, b in bugs if verdict_for(r, b.id) == "FOUND")
    partial = sum(1 for r, b in bugs if verdict_for(r, b.id) == "PARTIAL")
    clean = [r for r in results if r.case.clean]
    lines = [
        "",
        f"{'case':<26}{'expected':<28}{'result':<10}{'extra':<7}tokens",
        "-" * 79,
    ]
    for r in results:
        if r.case.clean:
            verdict = "OK" if not r.findings else f"{len(r.findings)} FALSE POS"
            lines.append(
                f"{r.case.name:<26}{'(clean)':<28}{verdict:<10}{'':<7}{r.tokens:,}"
            )
            continue
        for bug in r.case.bugs:
            verdict = verdict_for(r, bug.id)
            lines.append(
                f"{r.case.name:<26}{bug.category + ':' + bug.id:<28}{verdict:<10}"
                f"{len(r.unlabeled):<7}{r.tokens:,}"
            )
        for error in r.errors:
            lines.append(f"    ! {error}")
    clean_ok = sum(1 for r in clean if not r.findings)
    lines += [
        "-" * 79,
        f"recall: {caught}/{len(bugs)} seeded bugs found"
        + (f" (+{partial} located without naming the related code)" if partial else ""),
        f"clean cases with no findings: {clean_ok}/{len(clean)}",
        f"total tokens: {sum(r.tokens for r in results):,}",
    ]
    extras = [(r, f) for r in results for f in r.unlabeled if not r.case.clean]
    if extras:
        lines += ["", "Unlabeled findings in buggy cases (review by hand):"]
        for r, item in extras:
            f = item.finding
            lines.append(f"  {r.case.name}: {f.severity} {f.file}:{f.line} {f.title}")
    for r in clean:
        for item in r.findings:
            f = item.finding
            lines.append(f"  FALSE POSITIVE {r.case.name}: {f.file}:{f.line} {f.title}")
    return "\n".join(lines)


async def run_all(
    client: LLMClient, only: list[str] | None = None, repeat: int = 1
) -> list[CaseResult]:
    chosen = [c for c in CASES if not only or c.name in only]
    results: list[CaseResult] = []
    with tempfile.TemporaryDirectory(prefix="pr-review-eval-") as tmp:
        for round_number in range(repeat):
            for case in chosen:
                print(f"eval: {case.name} (run {round_number + 1})", file=sys.stderr)
                root = Path(tmp) / f"r{round_number}"
                root.mkdir(exist_ok=True)
                results.append(await run_case(case, root, client))
    return results


def main(argv: list[str] | None = None, client: LLMClient | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pr-review-eval",
        description="Score the reviewer on labeled sample changes (calls the model).",
    )
    parser.add_argument("--case", action="append", help="run only this case")
    parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="runs per case; output is not deterministic",
    )
    parser.add_argument("--model", help="model name (default: $PR_REVIEWER_MODEL)")
    parser.add_argument(
        "--list",
        action="store_true",
        help="list cases and exit without calling the model",
    )
    args = parser.parse_args(argv)
    if args.list:
        for case in CASES:
            labels = ", ".join(f"{b.category}:{b.id}" for b in case.bugs) or "clean"
            print(f"{case.name:<26}{labels}")
        return 0
    if client is None:
        import os
        from types import SimpleNamespace

        from pr_reviewer.frontends.cli import _apply_env_file

        _apply_env_file(SimpleNamespace(env_file=None))
        if not os.environ.get("ANTHROPIC_API_KEY"):
            print("pr-review-eval: set ANTHROPIC_API_KEY", file=sys.stderr)
            return 2
        from pr_reviewer.agents.llm import AnthropicClient

        client = AnthropicClient(model=args.model)
    results = asyncio.run(run_all(client, args.case, args.repeat))
    print(summarize(results))
    caught = all(all(r.grounded.values()) for r in results)
    clean_ok = all(not r.findings for r in results if r.case.clean)
    return 0 if caught and clean_ok else 1


if __name__ == "__main__":
    sys.exit(main())
