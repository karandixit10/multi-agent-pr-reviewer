"""Colored, human-readable summary of a review for the terminal."""

import os
from typing import TextIO

from pr_reviewer.models import SEVERITY_ORDER, Report
from pr_reviewer.output.report import BADGES, verdict_level

_CODES = {
    "red": "31",
    "green": "32",
    "yellow": "33",
    "blue": "34",
    "magenta": "35",
    "bold": "1",
    "dim": "2",
}
_SEVERITY_COLOR = {
    "critical": "red",
    "high": "magenta",
    "medium": "yellow",
    "low": "blue",
}
_VERDICT = {
    "blocking": ("red", "CHANGES REQUESTED"),
    "incomplete": ("yellow", "INCOMPLETE REVIEW"),
    "suggested": ("yellow", "REVIEW SUGGESTED"),
    "clean": ("green", "NO ISSUES FOUND"),
}
MAX_TITLE = 90


def use_color(stream: TextIO) -> bool:
    """Color only an interactive terminal, and respect NO_COLOR / TERM=dumb."""
    if os.environ.get("NO_COLOR") or os.environ.get("TERM") == "dumb":
        return False
    if os.environ.get("FORCE_COLOR"):
        return True
    return stream.isatty()


def _paint(text: str, color: bool, *styles: str) -> str:
    if not color:
        return text
    codes = ";".join(_CODES[s] for s in styles)
    return f"\033[{codes}m{text}\033[0m"


def _clip(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= MAX_TITLE else text[: MAX_TITLE - 1] + "…"


def render_summary(report: Report, *, color: bool) -> str:
    """A compact summary: verdict, severity counts, and one line per finding."""
    hue, label = _VERDICT[verdict_level(report)]
    lines = [
        "",
        _paint(f" {label} ", color, "bold", hue),
        _paint(
            f"{report.base}...{report.head} · {len(report.files_reviewed)} file(s) reviewed",
            color,
            "dim",
        ),
        "",
    ]
    counts = {s: 0 for s in SEVERITY_ORDER}
    for item in report.findings:
        counts[item.finding.severity] += 1
    lines.append(
        "  ".join(
            _paint(f"{counts[s]} {s}", color, _SEVERITY_COLOR[s])
            if counts[s]
            else _paint(f"0 {s}", color, "dim")
            for s in SEVERITY_ORDER
        )
    )
    if report.findings:
        lines.append("")
    for number, item in enumerate(report.findings, start=1):
        f = item.finding
        tag = _paint(
            f"{f.severity.upper():<8}", color, "bold", _SEVERITY_COLOR[f.severity]
        )
        lines.append(f" {number:>2}. {tag} {_clip(f.title)}")
        where = f"{f.file}:{f.line}  ·  {', '.join(item.reviewers)}"
        lines.append("              " + _paint(where, color, "dim"))
    for reason in report.incomplete_reasons:
        lines.append(_paint(f"! {_clip(reason)}", color, "yellow"))
    if report.withheld or report.skipped:
        lines.append("")
        if report.withheld:
            lines.append(
                _paint(
                    f"{len(report.withheld)} file(s) withheld as secrets", color, "dim"
                )
            )
        if report.skipped:
            lines.append(
                _paint(
                    f"{len(report.skipped)} file(s) changed but not reviewed",
                    color,
                    "dim",
                )
            )
    values = report.usage.values()
    fresh = sum(u.input_tokens + u.cache_write_tokens + u.output_tokens for u in values)
    cached = sum(u.cache_read_tokens for u in values)
    if fresh or cached:
        note = f"{fresh:,} tokens used"
        if cached:
            note += f" (+{cached:,} read from cache)"
        lines.append(_paint(note, color, "dim"))
    lines.append("")
    return "\n".join(lines)


__all__ = ["BADGES", "render_summary", "use_color"]
