"""Render a consolidated review as Markdown."""

import re

from pr_reviewer.models import SEVERITY_ORDER, Report

_BACKTICK_RUN = re.compile(r"`+")


def _fence(text: str) -> str:
    longest = max((len(m) for m in _BACKTICK_RUN.findall(text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}\n{text.rstrip()}\n{fence}"


def _one_line(text: str) -> str:
    return " ".join(text.split())


def render_markdown(report: Report) -> str:
    out = [f"# PR review: `{report.base}...{report.head}`", ""]

    if not report.files_reviewed:
        out += ["No reviewable changes were found.", ""]
        if report.withheld:
            out += [
                "Withheld from review (may contain secrets): "
                + ", ".join(f"`{path}`" for path in report.withheld),
                "",
            ]
        return "\n".join(out)

    out += [f"Files reviewed: {len(report.files_reviewed)}", ""]
    if report.withheld:
        out += [
            "Withheld from review (may contain secrets): "
            + ", ".join(f"`{path}`" for path in report.withheld),
            "",
        ]
    out += ["| Severity | Findings |", "| --- | --- |"]
    for severity in SEVERITY_ORDER:
        count = sum(1 for f in report.findings if f.finding.severity == severity)
        out.append(f"| {severity} | {count} |")
    out.append("")

    if not report.findings:
        out += ["No supported findings.", ""]

    for number, item in enumerate(report.findings, start=1):
        finding = item.finding
        out += [
            f"## {number}. {_one_line(finding.title)}",
            "",
            f"- **Location:** `{finding.file}:{finding.line}`",
            f"- **Severity:** {finding.severity}",
            f"- **Reviewers:** {', '.join(item.reviewers)}",
            "",
            finding.explanation.strip(),
            "",
            "**Evidence**",
            "",
            _fence(finding.evidence),
            "",
            "**Suggested fix**",
            "",
            finding.suggested_fix.strip(),
            "",
        ]

    if report.filtered or report.invalid or report.errors:
        out += ["---", "", "### Not included", ""]
        for item in report.filtered:
            f = item.finding
            out.append(
                f"- Filtered ({f.reviewer}): `{f.file}:{f.line}` "
                f"{_one_line(f.title)} ({item.reason})"
            )
        for item in report.invalid:
            out.append(f"- Invalid output ({item.agent}): {_one_line(item.reason)}")
        for item in report.errors:
            out.append(f"- Agent failed ({item.agent}): {_one_line(item.message)}")
        out.append("")

    if report.usage:
        out += [
            "### Agent usage",
            "",
            "| Agent | Steps | Input tokens | Output tokens |",
            "| --- | --- | --- | --- |",
        ]
        for agent, usage in report.usage.items():
            out.append(
                f"| {agent} | {usage.steps} | {usage.input_tokens} "
                f"| {usage.output_tokens} |"
            )
        out.append("")

    return "\n".join(out)
