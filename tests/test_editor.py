import json
import re

from conftest import FakeLLMClient, make_finding, raw_finding, submit_report, tool_call

from pr_reviewer.editor import (
    consolidate,
    edit_with_agent,
    submit_report_tool,
    unsupported_reason,
)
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


async def test_editor_keeps_unaccounted_and_falls_back_on_ungrounded(context, tools):
    ungrounded = {**raw_finding(evidence="made up code"), "source_ids": [1]}
    client = FakeLLMClient({"editor": [submit_report([ungrounded])]})
    report = await edit_with_agent(candidates_result(), context, client, tools)

    titles = [f.finding.title for f in report.findings]
    assert titles == [
        "SQL injection in find_user",
        "Query built from raw string",
        "No test for empty values",
    ]
    assert report.findings[0].finding.evidence == make_finding().evidence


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
