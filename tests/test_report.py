import os

from conftest import (
    FakeLLMClient,
    make_finding,
    raw_finding,
    submit_findings,
    submit_report,
)

from pr_reviewer.cli import EXIT_ERROR, EXIT_FINDINGS, EXIT_OK, load_dotenv, main
from pr_reviewer.models import (
    AgentError,
    ConsolidatedFinding,
    FilteredFinding,
    InvalidItem,
    Report,
    Usage,
)
from pr_reviewer.report import render_markdown


def test_report_renders_findings_footer_and_usage():
    finding = make_finding(evidence="x = ```nested```")
    report = Report(
        base="main",
        head="HEAD",
        files_reviewed=["app.py"],
        findings=[
            ConsolidatedFinding(finding=finding, reviewers=["security", "tests"])
        ],
        filtered=[FilteredFinding(finding=make_finding(file="b.py"), reason="nope")],
        invalid=[InvalidItem(agent="tests", reason="line: too small")],
        errors=[AgentError(agent="correctness", message="timeout")],
        usage={"security": Usage(steps=3, input_tokens=1200, output_tokens=80)},
    )
    markdown = render_markdown(report)

    assert markdown.startswith("# PR review: `main...HEAD`\n")
    assert "| high | 1 |" in markdown and "| critical | 0 |" in markdown
    assert "## 1. SQL injection in find_user" in markdown
    assert "- **Location:** `app.py:5`" in markdown
    assert "- **Reviewers:** security, tests" in markdown
    assert "````\nx = ```nested```\n````" in markdown
    assert "Use a parameterized query." in markdown
    assert (
        "- Filtered (security): `b.py:5` SQL injection in find_user (nope)" in markdown
    )
    assert "- Invalid output (tests): line: too small" in markdown
    assert "- Agent failed (correctness): timeout" in markdown
    assert "| security | 3 | 1200 | 80 |" in markdown


def test_report_without_changes():
    markdown = render_markdown(Report(base="a", head="b", files_reviewed=[]))
    assert "No reviewable changes were found." in markdown


def cli_args(git_repo, *extra):
    return ["--repo", str(git_repo), "--head", "feature", *extra]


def test_cli_end_to_end_with_editor_agent(git_repo, tmp_path):
    edited = {**raw_finding(title="SQL injection via name"), "source_ids": [1]}
    client = FakeLLMClient(
        {
            "security": [submit_findings(raw_finding())],
            "editor": [submit_report([edited])],
        }
    )
    output = tmp_path / "report.md"

    assert (
        main(cli_args(git_repo, "--output", str(output)), client=client)
        == EXIT_FINDINGS
    )
    text = output.read_text()
    assert "SQL injection via name" in text
    assert "| editor | 1 |" in text


def test_cli_rules_editor_and_no_fail(git_repo):
    client = FakeLLMClient({"security": [submit_findings(raw_finding())]})
    assert (
        main(cli_args(git_repo, "--editor", "rules", "--no-fail"), client=client)
        == EXIT_OK
    )
    assert "editor" not in client.requests


def test_cli_reports_git_errors(git_repo, capsys):
    assert main(["--repo", str(git_repo), "--base", "nope"]) == EXIT_ERROR
    assert "pr-review: git rev-parse failed" in capsys.readouterr().err


def test_cli_requires_api_key(git_repo, monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert main(cli_args(git_repo)) == EXIT_ERROR
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().err


def test_load_dotenv_parses_and_does_not_override(tmp_path, monkeypatch):
    env_file = tmp_path / "settings.env"
    env_file.write_text(
        "# comment\n"
        'export ANTHROPIC_BASE_URL="https://gw.example.com/anthropic"\n'
        "PR_REVIEWER_MODEL=from-file\n"
        "not a setting\n"
    )
    monkeypatch.setenv("PR_REVIEWER_MODEL", "from-shell")
    load_dotenv(env_file)
    assert os.environ["ANTHROPIC_BASE_URL"] == "https://gw.example.com/anthropic"
    assert os.environ["PR_REVIEWER_MODEL"] == "from-shell"


def test_cli_fails_when_every_reviewer_fails(git_repo, capsys):
    client = FakeLLMClient({"security": [RuntimeError("down")]})
    args = cli_args(git_repo, "--reviewer", "security")
    assert main(args, client=client) == EXIT_ERROR
    assert "Agent failed (security): down" in capsys.readouterr().out
