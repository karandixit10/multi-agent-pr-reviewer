"""Structured data shared by diff ingestion, reviewers, the editor, and reports."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ReviewerName = Literal["security", "correctness", "tests"]
AgentName = Literal["security", "correctness", "tests", "editor"]
Severity = Literal["critical", "high", "medium", "low"]

BLOCKING_SEVERITIES: tuple[Severity, ...] = ("critical", "high")
REVIEWER_NAMES: tuple[ReviewerName, ...] = ("security", "correctness", "tests")
SEVERITY_ORDER: tuple[Severity, ...] = ("critical", "high", "medium", "low")


class Finding(BaseModel):
    """An actionable issue supported by a concrete source reference."""

    model_config = ConfigDict(extra="forbid")

    reviewer: ReviewerName
    file: str = Field(min_length=1)
    line: int = Field(ge=1)
    severity: Severity
    title: str = Field(min_length=1)
    explanation: str = Field(min_length=1)
    evidence: str = Field(min_length=1)
    suggested_fix: str = Field(min_length=1)


class Hunk(BaseModel):
    """One hunk of a unified diff, located by its position in the new file."""

    new_start: int = Field(ge=0)
    new_count: int = Field(ge=0)
    added_lines: list[int] = Field(default_factory=list)
    text: str

    @property
    def first_line(self) -> int:
        return max(self.new_start, 1)

    @property
    def last_line(self) -> int:
        return max(self.new_start + self.new_count - 1, self.first_line)


class FileDiff(BaseModel):
    """Changes to a single file plus its full content at the head revision."""

    path: str
    hunks: list[Hunk]
    source: str

    @property
    def changed_lines(self) -> set[int]:
        return {line for hunk in self.hunks for line in hunk.added_lines}

    @property
    def diff_text(self) -> str:
        return "\n".join(hunk.text for hunk in self.hunks)

    def is_near_change(self, line: int, tolerance: int = 3) -> bool:
        return any(
            hunk.first_line - tolerance <= line <= hunk.last_line + tolerance
            for hunk in self.hunks
        )


class SkippedFile(BaseModel):
    """A changed file the reviewers never saw, with the reason."""

    path: str
    reason: str


class ReviewContext(BaseModel):
    """Everything reviewers are allowed to see about a change."""

    base: str
    head: str
    files: list[FileDiff]
    withheld: list[str] = Field(default_factory=list)
    skipped: list[SkippedFile] = Field(default_factory=list)
    label: str | None = None

    @property
    def head_name(self) -> str:
        """How to show ``head`` to people: a snapshot's tree id is not readable."""
        return self.label or self.head

    def file(self, path: str) -> FileDiff | None:
        return next((f for f in self.files if f.path == path), None)


class AgentError(BaseModel):
    agent: AgentName
    message: str


class InvalidItem(BaseModel):
    """Agent output that failed schema validation."""

    agent: AgentName
    reason: str


class Usage(BaseModel):
    steps: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0


class ReviewResult(BaseModel):
    findings: list[Finding] = Field(default_factory=list)
    invalid: list[InvalidItem] = Field(default_factory=list)
    errors: list[AgentError] = Field(default_factory=list)
    usage: dict[str, Usage] = Field(default_factory=dict)


class ConsolidatedFinding(BaseModel):
    finding: Finding
    reviewers: list[ReviewerName]
    note: str | None = None


class FilteredFinding(BaseModel):
    """A schema-valid finding the editor rejected as unsupported."""

    finding: Finding
    reason: str


class Report(BaseModel):
    base: str
    head: str
    files_reviewed: list[str]
    withheld: list[str] = Field(default_factory=list)
    skipped: list[SkippedFile] = Field(default_factory=list)
    findings: list[ConsolidatedFinding] = Field(default_factory=list)
    filtered: list[FilteredFinding] = Field(default_factory=list)
    invalid: list[InvalidItem] = Field(default_factory=list)
    errors: list[AgentError] = Field(default_factory=list)
    usage: dict[str, Usage] = Field(default_factory=dict)

    @property
    def incomplete_reasons(self) -> list[str]:
        """Ways this review may have missed findings; empty for a complete run."""
        reasons = [
            f"{error.agent} reviewer failed: {' '.join(error.message.split())}"
            for error in self.errors
            if error.agent != "editor"
        ]
        reasons += [
            f"{item.agent} returned output that failed validation: "
            f"{' '.join(item.reason.split())}"
            for item in self.invalid
        ]
        return reasons
