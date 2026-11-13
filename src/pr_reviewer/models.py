"""Structured findings shared by specialized reviewers and the editor."""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Finding(BaseModel):
    """An actionable issue supported by a concrete source reference."""

    model_config = ConfigDict(extra="forbid")

    reviewer: Literal["security", "correctness", "tests"]
    file: str = Field(min_length=1)
    line: int = Field(ge=1)
    severity: Literal["critical", "high", "medium", "low"]
    title: str = Field(min_length=1)
    explanation: str = Field(min_length=1)
    evidence: str = Field(min_length=1)
    suggested_fix: str = Field(min_length=1)
