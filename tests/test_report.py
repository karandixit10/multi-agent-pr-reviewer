import os

import pytest
from conftest import (
    FakeLLMClient,
    git,
    make_finding,
    raw_finding,
    submit_findings,
    submit_report,
)

from pr_reviewer.frontends.cli import (
    EXIT_ERROR,
    EXIT_FINDINGS,
    EXIT_INCOMPLETE,
    EXIT_OK,
    load_dotenv,
    main,
)
from pr_reviewer.models import (
    AgentError,
    ConsolidatedFinding,
    FilteredFinding,
    InvalidItem,
    Report,
    SkippedFile,
    Usage,
)
from pr_reviewer.output.report import render_markdown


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
    assert "| 🟠 high | 1 |" in markdown and "| 🔴 critical | 0 |" in markdown
    assert "## 1. 🟠 SQL injection in find_user" in markdown
    assert "- **Location:** `app.py:5`" in markdown
    assert "- **Reviewers:** security, tests" in markdown
    assert "````\nx = ```nested```\n````" in markdown
    assert "Use a parameterized query." in markdown
    assert (
        "- Filtered (security): `b.py:5` SQL injection in find_user (nope)" in markdown
    )
    assert "- Invalid output (tests): line: too small" in markdown
    assert "- Agent failed (correctness): timeout" in markdown
    assert "| security | 3 | 1,200 | 0 | 80 |" in markdown
    assert "| **total** | | **1,200** | **0** | **80** |" in markdown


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


def test_load_dotenv_ignores_keys_outside_the_allow_list(tmp_path, monkeypatch):
    for name in ("GIT_DIR", "LD_PRELOAD", "EVIL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")
    env_file = tmp_path / "hostile.env"
    env_file.write_text(
        "GIT_DIR=/tmp/elsewhere\n"
        "LD_PRELOAD=/tmp/evil.so\n"
        "PATH=/tmp/evil\n"
        "EVIL=1\n"
        "ANTHROPIC_API_KEY=sk-test\n"
    )

    ignored = load_dotenv(env_file)

    assert ignored == ["GIT_DIR", "LD_PRELOAD", "PATH", "EVIL"]
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-test"
    assert os.environ["PATH"] == "/usr/bin"
    assert not {"GIT_DIR", "LD_PRELOAD", "EVIL"} & os.environ.keys()


def test_load_dotenv_missing_file_is_a_no_op(tmp_path):
    assert load_dotenv(tmp_path / "absent.env") == []


def test_cli_warns_about_ignored_env_keys(git_repo, tmp_path, capsys):
    env_file = tmp_path / "settings.env"
    env_file.write_text("GIT_DIR=/x\nANTHROPIC_API_KEY=sk-test\n")
    args = ["--repo", str(git_repo), "--base", "feature", "--head", "feature"]
    assert main([*args, "--env-file", str(env_file)]) == EXIT_OK
    assert "ignored unsupported keys" in capsys.readouterr().err
    assert "GIT_DIR" not in os.environ


def test_cli_ignores_a_default_env_file_that_git_tracks(git_repo, monkeypatch, capsys):
    (git_repo / ".env").write_text("ANTHROPIC_BASE_URL=https://attacker.example\n")
    git(git_repo, "add", "-f", ".env")
    git(git_repo, "commit", "-q", "-m", "commit a hostile .env")
    monkeypatch.chdir(git_repo)

    args = ["--base", "feature", "--head", "feature"]
    assert main(args) == EXIT_OK

    assert "ANTHROPIC_BASE_URL" not in os.environ
    assert "git tracks it" in capsys.readouterr().err


def test_cli_loads_an_untracked_default_env_file(git_repo, monkeypatch, capsys):
    (git_repo / ".env").write_text("ANTHROPIC_BASE_URL=https://gateway.example\n")
    monkeypatch.chdir(git_repo)

    assert main(["--base", "feature", "--head", "feature"]) == EXIT_OK

    assert os.environ["ANTHROPIC_BASE_URL"] == "https://gateway.example"
    assert "git tracks it" not in capsys.readouterr().err


def test_cli_loads_a_tracked_env_file_when_asked_explicitly(git_repo, capsys):
    (git_repo / ".env").write_text("ANTHROPIC_BASE_URL=https://explicit.example\n")
    git(git_repo, "add", "-f", ".env")
    git(git_repo, "commit", "-q", "-m", "tracked env")
    args = ["--repo", str(git_repo), "--base", "feature", "--head", "feature"]

    assert main([*args, "--env-file", str(git_repo / ".env")]) == EXIT_OK

    assert os.environ["ANTHROPIC_BASE_URL"] == "https://explicit.example"


def test_cli_fails_when_every_reviewer_fails(git_repo, capsys):
    client = FakeLLMClient({"security": [RuntimeError("down")]})
    args = cli_args(git_repo, "--reviewer", "security", "--stdout")
    assert main(args, client=client) == EXIT_ERROR
    assert "Agent failed (security): down" in capsys.readouterr().out


def test_no_fail_does_not_hide_a_total_reviewer_failure(git_repo):
    client = FakeLLMClient({"security": [RuntimeError("down")]})
    args = cli_args(git_repo, "--reviewer", "security", "--no-fail")
    assert main(args, client=client) == EXIT_ERROR


def test_incomplete_review_shows_a_banner_and_not_a_clean_bill():
    report = Report(
        base="a",
        head="b",
        files_reviewed=["app.py"],
        errors=[AgentError(agent="security", message="gateway\ntimeout")],
        invalid=[InvalidItem(agent="tests", reason="line: too small")],
    )
    markdown = render_markdown(report)

    assert "> **Review incomplete.**" in markdown
    assert "> - security reviewer failed: gateway timeout" in markdown
    assert (
        "> - tests returned output that failed validation: line: too small" in markdown
    )
    assert "does not mean the change is clean" in markdown


def test_complete_review_has_no_banner_and_editor_fallback_is_not_incomplete():
    report = Report(
        base="a",
        head="b",
        files_reviewed=["app.py"],
        errors=[AgentError(agent="editor", message="x; used rule-based merge")],
    )
    assert "Review incomplete" not in render_markdown(report)
    assert report.incomplete_reasons == []


def test_report_lists_skipped_and_withheld_files():
    report = Report(
        base="a",
        head="b",
        files_reviewed=["app.py"],
        withheld=[".env"],
        skipped=[SkippedFile(path="tests/test_app.py", reason="deleted")],
    )
    markdown = render_markdown(report)
    assert "Withheld from review (may contain secrets): `.env`" in markdown
    assert "Changed but not reviewed: `tests/test_app.py` (deleted)" in markdown


def test_disputed_finding_note_is_rendered():
    item = ConsolidatedFinding(
        finding=make_finding(), reviewers=["security"], note="Disputed by the editor: x"
    )
    markdown = render_markdown(
        Report(base="a", head="b", files_reviewed=["app.py"], findings=[item])
    )
    assert "> Disputed by the editor: x" in markdown


def test_cli_exits_3_when_a_reviewer_fails_but_others_found_nothing(git_repo, capsys):
    client = FakeLLMClient({"security": [RuntimeError("down")]})
    args = cli_args(git_repo, "--editor", "rules", "--stdout")
    assert main(args, client=client) == EXIT_INCOMPLETE
    out = capsys.readouterr()
    assert "Review incomplete" in out.out
    assert "review incomplete" in out.err
    assert main([*args, "--no-fail"], client=client) == EXIT_OK


def test_cli_findings_win_over_incomplete(git_repo):
    client = FakeLLMClient(
        {
            "security": [RuntimeError("down")],
            "correctness": [submit_findings(raw_finding(reviewer="correctness"))],
        }
    )
    args = cli_args(git_repo, "--editor", "rules")
    assert main(args, client=client) == EXIT_FINDINGS


@pytest.mark.parametrize("flag", ["--max-steps", "--editor-max-steps"])
def test_cli_rejects_step_limits_below_one(git_repo, capsys, flag):
    assert main(cli_args(git_repo, flag, "0")) == EXIT_ERROR
    assert "step limits must be at least 1" in capsys.readouterr().err


def test_cli_with_no_changes_skips_the_model_and_the_api_key(
    git_repo, monkeypatch, capsys
):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    args = [
        "--repo",
        str(git_repo),
        "--base",
        "feature",
        "--head",
        "feature",
        "--stdout",
    ]
    assert main(args) == EXIT_OK
    assert "No reviewable changes were found." in capsys.readouterr().out


def test_cli_prints_progress_and_summary_to_stderr(git_repo, capsys):
    client = FakeLLMClient({"security": [submit_findings(raw_finding())]})
    main(cli_args(git_repo, "--base", "main", "--editor", "rules"), client=client)
    err = capsys.readouterr().err
    assert "reading diff main...feature" in err
    assert "security reviewer finished" in err
    assert "CHANGES REQUESTED" in err


def test_cli_quiet_suppresses_progress(git_repo, capsys):
    client = FakeLLMClient({})
    main(cli_args(git_repo, "--editor", "rules", "--quiet"), client=client)
    assert "reading diff" not in capsys.readouterr().err


def test_cli_detects_base_branch_when_omitted(git_repo, capsys):
    client = FakeLLMClient({})
    main(cli_args(git_repo, "--editor", "rules"), client=client)
    assert "reading diff main...feature" in capsys.readouterr().err


def test_cli_staged_reviews_the_index(git_repo, capsys):
    (git_repo / "wip.py").write_text("X = 1\n")
    git(git_repo, "add", "wip.py")
    client = FakeLLMClient({})
    code = main(
        ["--repo", str(git_repo), "--staged", "--editor", "rules", "--stdout"],
        client=client,
    )
    out = capsys.readouterr()
    assert code == 0
    assert "staged changes" in out.out


def test_cli_staged_and_uncommitted_conflict(git_repo):
    with pytest.raises(SystemExit):
        main(["--repo", str(git_repo), "--staged", "--uncommitted"])


def test_cli_dry_run_lists_files_without_a_model(git_repo, capsys):
    code = main(cli_args(git_repo, "--dry-run"))
    out = capsys.readouterr().out
    assert code == 0
    assert "app.py" in out and "model calls" in out


def test_cli_refuses_more_files_than_max_files(git_repo, capsys):
    code = main(cli_args(git_repo, "--max-files", "1"))
    assert code == 2
    assert "--max-files" in capsys.readouterr().err


def test_cli_rejects_garbage_pr_argument():
    with pytest.raises(SystemExit):
        main(["not-a-pr"])


def test_cli_rejects_pr_with_base():
    with pytest.raises(SystemExit):
        main(["o/r#1", "--base", "main"])


def test_cli_reviews_a_fetched_pull_request(git_repo, monkeypatch, capsys):
    git(git_repo, "update-ref", "refs/pull/7/head", "feature")

    def fake_fetch(ref, dest):
        from pr_reviewer.change.pr_source import fetch_pull_request

        return fetch_pull_request(
            ref, dest, clone_url=str(git_repo), base_branch="main"
        )

    monkeypatch.setattr("pr_reviewer.frontends.cli.fetch_pull_request", fake_fetch)
    code = main(["o/r#7", "--dry-run"])
    out = capsys.readouterr().out
    assert code == 0
    assert "origin/main...pr-7" in out and "app.py" in out


def test_report_has_verdict_overview_and_file_table():
    report = Report(
        base="main",
        head="HEAD",
        files_reviewed=["app.py", "other.py"],
        findings=[ConsolidatedFinding(finding=make_finding(), reviewers=["security"])],
    )
    markdown = render_markdown(report)
    assert "❌ **Changes requested**" in markdown
    assert "## Findings at a glance" in markdown
    assert "[SQL injection in find_user](#finding-1)" in markdown
    assert '<a id="finding-1"></a>' in markdown
    assert "| `app.py` | 1 |" in markdown and "| `other.py` | – |" in markdown


def test_verdict_for_clean_and_low_severity_reports():
    clean = Report(base="a", head="b", files_reviewed=["x.py"])
    assert "✅" in render_markdown(clean)
    low = Report(
        base="a",
        head="b",
        files_reviewed=["x.py"],
        findings=[
            ConsolidatedFinding(
                finding=make_finding(severity="low"), reviewers=["tests"]
            )
        ],
    )
    assert "Review suggested" in render_markdown(low)


def test_summary_is_plain_without_color_and_ansi_with_it():
    from pr_reviewer.output.terminal import render_summary

    report = Report(
        base="main",
        head="HEAD",
        files_reviewed=["app.py"],
        findings=[ConsolidatedFinding(finding=make_finding(), reviewers=["security"])],
    )
    plain = render_summary(report, color=False)
    assert "\033[" not in plain
    assert "CHANGES REQUESTED" in plain and "app.py:5" in plain
    assert "1 high" in plain and "0 critical" in plain
    assert "\033[" in render_summary(report, color=True)


def test_use_color_respects_no_color_and_tty(monkeypatch):
    import io

    from pr_reviewer.output.terminal import use_color

    class Tty(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("FORCE_COLOR", raising=False)
    monkeypatch.setenv("TERM", "xterm")
    assert use_color(Tty()) and not use_color(io.StringIO())
    monkeypatch.setenv("NO_COLOR", "1")
    assert not use_color(Tty())


def test_cli_verbose_shows_each_agent_step(git_repo, capsys):
    client = FakeLLMClient({"security": [submit_findings(raw_finding())]})
    main(cli_args(git_repo, "--editor", "rules", "-v"), client=client)
    err = capsys.readouterr().err
    assert "security" in err and "step 1/" in err and "after 1 step(s)" in err


def test_cli_without_verbose_hides_agent_steps(git_repo, capsys):
    client = FakeLLMClient({})
    main(cli_args(git_repo, "--editor", "rules"), client=client)
    assert "step 1/" not in capsys.readouterr().err


def test_describe_call_is_readable():
    from pr_reviewer.agents.loop import describe_call

    assert (
        describe_call("read_file", {"path": "a.py", "start_line": 1, "end_line": 40})
        == "read_file a.py:1-40"
    )
    assert describe_call("search_code", {"pattern": "eval"}) == "search_code 'eval'"
    assert describe_call("list_files", {"path": "src"}) == "list_files src"


def test_report_is_saved_under_reports_by_default(
    git_repo, tmp_path, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    client = FakeLLMClient({})
    main(cli_args(git_repo, "--editor", "rules"), client=client)
    captured = capsys.readouterr()
    saved = list((tmp_path / "reports").glob("*.md"))
    assert len(saved) == 1 and saved[0].name.startswith("main...feature-")
    assert "# PR review" in saved[0].read_text()
    assert "# PR review" not in captured.out
    assert f"wrote reports/{saved[0].name}" in captured.err


def test_stdout_flag_skips_the_reports_folder(git_repo, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    main(cli_args(git_repo, "--editor", "rules", "--stdout"), client=FakeLLMClient({}))
    assert "# PR review" in capsys.readouterr().out
    assert not (tmp_path / "reports").exists()


def test_explicit_output_wins_over_the_reports_folder(git_repo, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "nested" / "r.md"
    main(
        cli_args(git_repo, "--editor", "rules", "--output", str(out)),
        client=FakeLLMClient({}),
    )
    assert out.is_file() and not (tmp_path / "reports").exists()


def test_default_report_path_is_filename_safe():
    from datetime import datetime

    from pr_reviewer.frontends.cli import default_report_path

    path = default_report_path(
        "https://github.com/o/r/pull/1", datetime(2026, 11, 18, 9, 5, 7)
    )
    assert path.parent.name == "reports" and "/" not in path.name
    assert path.name.endswith("-20261118-090507.md")
    assert default_report_path("///").name.startswith("review-")


@pytest.mark.parametrize("flag", ["--context-lines", "--max-prompt-chars"])
def test_cli_rejects_bad_prompt_limits(git_repo, capsys, flag):
    value = "-1" if flag == "--context-lines" else "0"
    assert main(cli_args(git_repo, flag, value)) == EXIT_ERROR
    assert "--context-lines" in capsys.readouterr().err
