import json
import re

import pytest
from conftest import (
    FakeLLMClient,
    git,
    make_finding,
    raw_finding,
    submit_report,
    tool_call,
)

from pr_reviewer.agents.editor import (
    consolidate,
    edit_with_agent,
    submit_report_tool,
    unsupported_reason,
)
from pr_reviewer.agents.tools import RepoTools
from pr_reviewer.change.git_diff import load_review_context
from pr_reviewer.models import ReviewResult


def test_supported_finding_passes(context):
    assert unsupported_reason(make_finding(), context) is None


def test_evidence_may_include_diff_markers_ellipsis_and_deleted_lines(context):
    for evidence in [
        "+    query = f\"SELECT * FROM users WHERE name = '{name}'\"",
        "def find_user(conn, name): ... return conn.execute(query)",
        'query = "SELECT * FROM users WHERE name = ?"',
    ]:
        assert unsupported_reason(make_finding(evidence=evidence), context) is None


def test_unsupported_findings_are_filtered(context):
    cases = {
        "file is not part of the diff": make_finding(file="other.py"),
        "line 40 is not near a changed hunk": make_finding(line=40),
        "evidence does not appear in the source": make_finding(evidence="eval(x)"),
    }
    report = consolidate(ReviewResult(findings=list(cases.values())), context)
    assert report.findings == []
    assert [f.reason for f in report.filtered] == list(cases)


def test_rules_merge_duplicates_keeping_highest_severity(context):
    findings = [
        make_finding(reviewer="correctness", severity="medium", line=6),
        make_finding(reviewer="security", severity="critical"),
        make_finding(
            reviewer="tests", severity="low", title="SQL injection in find_user()"
        ),
    ]
    report = consolidate(ReviewResult(findings=findings), context)
    assert len(report.findings) == 1
    merged = report.findings[0]
    assert merged.finding.severity == "critical"
    assert merged.reviewers == ["security", "correctness", "tests"]


def test_rules_keep_distinct_findings_in_order(context):
    findings = [
        make_finding(
            severity="low",
            line=7,
            title="Fetches all rows into memory",
            evidence="return conn.execute(query).fetchall()",
        ),
        make_finding(
            severity="high",
            line=4,
            title="Missing input validation",
            evidence="def find_user(conn, name):",
        ),
        make_finding(severity="high", line=5),
    ]
    report = consolidate(ReviewResult(findings=findings), context)
    assert [(f.finding.severity, f.finding.line) for f in report.findings] == [
        ("high", 4),
        ("high", 5),
        ("low", 7),
    ]


def candidates_result():
    return ReviewResult(
        findings=[
            make_finding(reviewer="security"),
            make_finding(
                reviewer="correctness",
                title="Query built from raw string",
                severity="medium",
            ),
            make_finding(
                reviewer="tests",
                title="No test for empty values",
                line=4,
                severity="low",
                evidence="def find_user(conn, name):",
            ),
            make_finding(reviewer="security", file="other.py"),
        ]
    )


async def test_editor_agent_merges_rejects_and_rewrites(context, tools):
    edited = {
        **raw_finding(severity="critical", title="SQL injection via name"),
        "source_ids": [1, 2],
    }
    client = FakeLLMClient(
        {
            "editor": [
                tool_call("read_file", path="app.py"),
                submit_report([edited], [{"id": 3, "reason": "not related"}]),
            ]
        }
    )
    report = await edit_with_agent(candidates_result(), context, client, tools)

    prompt = client.requests["editor"][0]["messages"][0]["content"]
    body = re.search(r"<candidates-[0-9a-f]{16}>\n(.*)\n</candidates-", prompt, re.DOTALL)
    payload = json.loads(body.group(1))
    assert [c["id"] for c in payload] == [1, 2, 3]

    assert len(report.findings) == 1
    merged = report.findings[0]
    assert merged.finding.title == "SQL injection via name"
    assert merged.finding.severity == "critical"
    assert merged.reviewers == ["security", "correctness"]
    assert [f.reason for f in report.filtered] == [
        "file is not part of the diff",
        "rejected by editor: not related",
    ]
    assert report.usage["editor"].steps == 2
    assert report.errors == []


async def test_ungrounded_edit_falls_back_to_its_source(context, tools):
    ungrounded = {**raw_finding(evidence="made up code"), "source_ids": [1]}
    second = {
        **raw_finding(title="Query built from raw string", severity="medium"),
        "source_ids": [2],
    }
    third = {
        **raw_finding(
            title="No test for empty values",
            line=4,
            severity="low",
            evidence="def find_user(conn, name):",
        ),
        "source_ids": [3],
    }
    client = FakeLLMClient({"editor": [submit_report([ungrounded, second, third])]})
    report = await edit_with_agent(candidates_result(), context, client, tools)

    assert report.errors == []
    assert [f.finding.title for f in report.findings] == [
        "SQL injection in find_user",
        "Query built from raw string",
        "No test for empty values",
    ]
    assert report.findings[0].finding.evidence == make_finding().evidence


@pytest.mark.parametrize(
    ("findings", "rejected"),
    [
        (
            [
                {**raw_finding(title="First rewrite"), "source_ids": [1, 2]},
                {
                    **raw_finding(
                        title="Second rewrite",
                        line=4,
                        evidence="def find_user(conn, name):",
                    ),
                    "source_ids": [2],
                },
            ],
            [{"id": 3, "reason": "unrelated"}],
        ),
        ([{**raw_finding(title="Only one"), "source_ids": [1]}], []),
        (
            [{**raw_finding(title="Kept and rejected"), "source_ids": [1]}],
            [
                {"id": 1, "reason": "no"},
                {"id": 2, "reason": "no"},
                {"id": 3, "reason": "no"},
            ],
        ),
        (
            [{**raw_finding(title="Unknown id"), "source_ids": [1, 99]}],
            [{"id": 2, "reason": "no"}, {"id": 3, "reason": "no"}],
        ),
    ],
)
async def test_inexact_candidate_ids_fall_back_to_rules(
    context, tools, findings, rejected
):
    client = FakeLLMClient({"editor": [submit_report(findings, rejected)]})
    report = await edit_with_agent(candidates_result(), context, client, tools)

    assert "invalid submission" in report.errors[0].message
    assert "used rule-based merge" in report.errors[0].message
    assert len(report.findings) == 3
    assert report.usage.get("editor") is None
    rewritten = {finding["title"] for finding in findings}
    assert rewritten.isdisjoint(f.finding.title for f in report.findings)


async def test_editor_failure_falls_back_to_rules(context, tools):
    client = FakeLLMClient({"editor": [RuntimeError("gateway timeout")]})
    report = await edit_with_agent(candidates_result(), context, client, tools)
    assert len(report.findings) == 3
    assert report.errors[0].agent == "editor"
    assert "gateway timeout; used rule-based merge" in report.errors[0].message


async def test_invalid_editor_submission_falls_back(context, tools):
    client = FakeLLMClient({"editor": [submit_report([{"source_ids": []}])]})
    report = await edit_with_agent(candidates_result(), context, client, tools)
    assert "invalid submission" in report.errors[0].message
    assert len(report.findings) == 3


async def test_editor_skipped_without_grounded_findings(context, tools):
    client = FakeLLMClient()
    result = ReviewResult(findings=[make_finding(file="other.py")])
    report = await edit_with_agent(result, context, client, tools)
    assert client.requests == {} and report.findings == []


def test_submit_report_schema_is_inline():
    schema = submit_report_tool()["input_schema"]
    assert "$defs" not in json.dumps(schema)
    item = schema["properties"]["findings"]["items"]
    assert item["properties"]["source_ids"]["minItems"] == 1
    assert item["additionalProperties"] is False


async def test_editor_cannot_downgrade_a_merged_finding(context, tools):
    downgraded = {
        **raw_finding(severity="low", title="SQL injection via name"),
        "source_ids": [1, 2],
    }
    client = FakeLLMClient(
        {"editor": [submit_report([downgraded], [{"id": 3, "reason": "unrelated"}])]}
    )
    report = await edit_with_agent(candidates_result(), context, client, tools)

    assert report.findings[0].finding.severity == "high"
    assert report.findings[0].finding.title == "SQL injection via name"


async def test_editor_may_raise_severity(context, tools):
    raised = {**raw_finding(severity="critical"), "source_ids": [1, 2]}
    client = FakeLLMClient(
        {"editor": [submit_report([raised], [{"id": 3, "reason": "unrelated"}])]}
    )
    report = await edit_with_agent(candidates_result(), context, client, tools)
    assert report.findings[0].finding.severity == "critical"


async def test_rejected_blocking_finding_stays_in_the_report(context, tools):
    client = FakeLLMClient(
        {
            "editor": [
                submit_report(
                    [],
                    [
                        {"id": 1, "reason": "looks fine to me"},
                        {"id": 2, "reason": "duplicate"},
                        {"id": 3, "reason": "unrelated"},
                    ],
                )
            ]
        }
    )
    report = await edit_with_agent(candidates_result(), context, client, tools)

    kept = [f for f in report.findings if f.note]
    assert [f.finding.severity for f in kept] == ["high"]
    assert kept[0].note == "Disputed by the editor: looks fine to me"
    assert [f.reason for f in report.filtered] == [
        "file is not part of the diff",
        "rejected by editor: duplicate",
        "rejected by editor: unrelated",
    ]


TEST_EVIDENCE = 'assert find_user(conn, "alice")'


def coverage_finding(**overrides):
    values = {
        "reviewer": "tests",
        "file": "tests/test_app.py",
        "line": 5,
        "severity": "medium",
        "title": "Test never checks the query result",
        "evidence": TEST_EVIDENCE,
    }
    values.update(overrides)
    return make_finding(**values)


def test_tests_reviewer_may_cite_an_unchanged_test_file(repo_tools):
    context = repo_tools.context
    assert context.file("tests/test_app.py") is None
    finding = coverage_finding()
    reader = repo_tools.try_read_source
    assert unsupported_reason(finding, context, read_source=reader) is None


def test_other_reviewers_still_need_a_changed_file(repo_tools):
    context = repo_tools.context
    for reviewer in ("security", "correctness"):
        finding = coverage_finding(reviewer=reviewer)
        reason = unsupported_reason(
            finding, context, read_source=repo_tools.try_read_source
        )
        assert reason == "file is not part of the diff"


def test_unchanged_file_grounding_needs_a_reader(repo_tools):
    assert (
        unsupported_reason(coverage_finding(), repo_tools.context)
        == "file is not part of the diff"
    )


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"file": "tests/missing.py"}, "file is not part of the diff"),
        ({"file": "old.py"}, "file is not part of the diff"),
        ({"file": "../outside.py"}, "file is not part of the diff"),
        ({"line": 99}, "line 99 is past the end of tests/test_app.py"),
        ({"evidence": "made up code"}, "evidence does not appear in the source"),
    ],
)
def test_unchanged_file_grounding_rejects_bad_citations(
    repo_tools, overrides, reason
):
    finding = coverage_finding(**overrides)
    reader = repo_tools.try_read_source
    assert unsupported_reason(finding, repo_tools.context, read_source=reader) == reason


@pytest.mark.parametrize("secret", [".env", "config/server.pem"])
def test_unchanged_file_grounding_refuses_a_committed_secret(git_repo, secret):
    path = git_repo / secret
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("API_KEY=sk-secret-value\n")
    git(git_repo, "add", "-f", secret)
    git(git_repo, "commit", "-q", "-m", "commit a secret")
    tools = RepoTools(git_repo, load_review_context(git_repo, "main", "feature"))
    assert tools.try_read_source(secret) is None

    finding = coverage_finding(file=secret, line=1, evidence="API_KEY=sk-secret-value")
    reason = unsupported_reason(
        finding, tools.context, read_source=tools.try_read_source
    )
    assert reason == "file is not part of the diff"


def test_rules_editor_keeps_unchanged_test_finding(repo_tools):
    result = ReviewResult(findings=[coverage_finding()])
    report = consolidate(result, repo_tools.context, repo_tools.try_read_source)
    assert [f.finding.file for f in report.findings] == ["tests/test_app.py"]
    assert report.filtered == []
    assert consolidate(result, repo_tools.context).findings == []


async def test_editor_agent_keeps_unchanged_test_finding(repo_tools):
    fields = coverage_finding().model_dump(exclude={"reviewer"})
    edited = {**raw_finding(**fields), "source_ids": [1]}
    client = FakeLLMClient({"editor": [submit_report([edited])]})
    result = ReviewResult(findings=[coverage_finding()])
    report = await edit_with_agent(result, repo_tools.context, client, repo_tools)

    assert report.errors == []
    assert [f.finding.file for f in report.findings] == ["tests/test_app.py"]
    assert report.findings[0].reviewers == ["tests"]


async def test_merged_finding_with_a_tests_source_keeps_the_test_location(repo_tools):
    from_tests = coverage_finding()
    from_security = make_finding(reviewer="security", title="Weak test for injection")
    edited = {
        **raw_finding(**from_tests.model_dump(exclude={"reviewer"})),
        "source_ids": [1, 2],
    }
    client = FakeLLMClient({"editor": [submit_report([edited])]})
    result = ReviewResult(findings=[from_tests, from_security])
    report = await edit_with_agent(result, repo_tools.context, client, repo_tools)

    assert [f.finding.file for f in report.findings] == ["tests/test_app.py"]
    assert report.findings[0].reviewers == ["security", "tests"]


def test_a_finding_on_the_real_line_is_grounded_despite_form_feeds(context):
    odd = context.model_copy(deep=True)
    odd.files[0].source = "x\n" * 3 + "a\x0cb\n" + 'query = f"SELECT"\n' + "y\n" * 5
    hunk = odd.files[0].hunks[0]
    hunk.new_start, hunk.new_count, hunk.added_lines = 4, 3, [5]
    finding = make_finding(line=5, evidence='query = f"SELECT"')
    assert unsupported_reason(finding, odd) is None
    assert unsupported_reason(make_finding(line=60), odd) is not None
