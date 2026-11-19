import copy
import subprocess
from pathlib import Path
from typing import Any

import pytest

from pr_reviewer.agents.editor import EDITOR_PROMPT
from pr_reviewer.agents.llm import LLMResponse, ToolCall
from pr_reviewer.agents.reviewers import PROMPTS
from pr_reviewer.agents.tools import RepoTools
from pr_reviewer.change.git_diff import load_review_context
from pr_reviewer.models import FileDiff, Finding, Hunk, ReviewContext

APP_SOURCE = """\
import sqlite3


def find_user(conn, name):
    query = f"SELECT * FROM users WHERE name = '{name}'"
    return conn.execute(query).fetchall()


def average(values):
    return sum(values) / len(values)
"""

TEST_SOURCE = """\
from app import find_user


def test_find_user(conn):
    assert find_user(conn, "alice")
"""


@pytest.fixture(autouse=True)
def isolated_env(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "PR_REVIEWER_MODEL"):
        # setenv first so values set during a test are removed afterwards.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


def tool_call(name: str, call_id: str = "call", **arguments: Any) -> LLMResponse:
    return LLMResponse(
        tool_calls=[ToolCall(id=call_id, name=name, input=arguments)],
        stop_reason="tool_use",
        input_tokens=100,
        output_tokens=10,
    )


def submit_findings(*findings: dict[str, Any]) -> LLMResponse:
    return tool_call("submit_findings", "submit", findings=list(findings))


def submit_report(findings: list[dict[str, Any]], rejected=()) -> LLMResponse:
    return tool_call(
        "submit_report", "submit", findings=findings, rejected=list(rejected)
    )


class FakeLLMClient:
    """Plays scripted responses per agent, identified by its system prompt.

    Reviewers without a script submit no findings; an unscripted editor fails.
    """

    def __init__(self, scripts: dict[str, list[Any]] | None = None) -> None:
        self.scripts = {name: list(steps) for name, steps in (scripts or {}).items()}
        self.requests: dict[str, list[dict[str, Any]]] = {}

    @staticmethod
    def agent_name(system: str) -> str:
        if system == EDITOR_PROMPT:
            return "editor"
        return next(n for n, p in PROMPTS.items() if p == system)

    async def create(self, *, system, messages, tools, tool_choice) -> LLMResponse:
        name = self.agent_name(system)
        self.requests.setdefault(name, []).append(
            {
                "messages": copy.deepcopy(messages),
                "tools": [t["name"] for t in tools],
                "tool_choice": tool_choice,
            }
        )
        steps = self.scripts.get(name)
        if not steps:
            if name == "editor":
                raise RuntimeError("editor not scripted")
            return submit_findings()
        step = steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return step


def make_finding(**overrides: Any) -> Finding:
    values = {
        "reviewer": "security",
        "file": "app.py",
        "line": 5,
        "severity": "high",
        "title": "SQL injection in find_user",
        "explanation": "User input is interpolated into SQL.",
        "evidence": "query = f\"SELECT * FROM users WHERE name = '{name}'\"",
        "suggested_fix": "Use a parameterized query.",
    }
    values.update(overrides)
    return Finding(**values)


def raw_finding(**overrides: Any) -> dict[str, Any]:
    data = make_finding(**overrides).model_dump()
    data.pop("reviewer")
    return data


@pytest.fixture
def context() -> ReviewContext:
    hunk = Hunk(
        new_start=4,
        new_count=3,
        added_lines=[5],
        text=(
            "@@ -4,3 +4,3 @@\n"
            " def find_user(conn, name):\n"
            '-    query = "SELECT * FROM users WHERE name = ?"\n'
            "+    query = f\"SELECT * FROM users WHERE name = '{name}'\"\n"
            "     return conn.execute(query).fetchall()"
        ),
    )
    return ReviewContext(
        base="main",
        head="HEAD",
        files=[FileDiff(path="app.py", hunks=[hunk], source=APP_SOURCE)],
    )


@pytest.fixture
def tools(context, tmp_path) -> RepoTools:
    return RepoTools(tmp_path, context)


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def git_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "commit.gpgsign", "false")
    (repo / "app.py").write_text(
        APP_SOURCE.replace(
            "f\"SELECT * FROM users WHERE name = '{name}'\"",
            '"SELECT * FROM users WHERE name = ?"',
        )
    )
    (repo / "old.py").write_text("print('bye')\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_app.py").write_text(TEST_SOURCE)
    git(repo, "add", ".")
    git(repo, "commit", "-q", "-m", "base")
    git(repo, "checkout", "-q", "-b", "feature")
    (repo / "app.py").write_text(APP_SOURCE)
    (repo / "old.py").unlink()
    (repo / "new.py").write_text("VALUE = 1\n")
    (repo / "logo.bin").write_bytes(b"\x00\x01\x02binary")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "feature")
    return repo


@pytest.fixture
def repo_tools(git_repo) -> RepoTools:
    return RepoTools(git_repo, load_review_context(git_repo, "main", "feature"))
