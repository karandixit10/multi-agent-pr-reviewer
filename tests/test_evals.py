import asyncio

from conftest import (
    FakeLLMClient,
    make_finding,
    raw_finding,
    submit_findings,
    submit_report,
)

from pr_reviewer.evals.cases import CASES
from pr_reviewer.evals.harness import build_repo, main, run_case, score, summarize
from pr_reviewer.models import ConsolidatedFinding, Report


def case(name):
    return next(c for c in CASES if c.name == name)


def report_with(*findings):
    return Report(
        base="main",
        head="feature",
        files_reviewed=["x"],
        findings=[
            ConsolidatedFinding(finding=f, reviewers=["security"]) for f in findings
        ],
    )


def test_case_names_are_unique_and_labels_resolve(tmp_path):
    assert len({c.name for c in CASES}) == len(CASES)
    for i, c in enumerate(CASES):
        _, labeled = build_repo(c, tmp_path / f"c{i}")
        assert set(labeled) == {b.id for b in c.bugs}, c.name


def test_markers_are_stripped_before_commit(tmp_path):
    c = case("sql-injection")
    repo, labeled = build_repo(c, tmp_path)
    assert "@bug" not in (repo / "db.py").read_text()
    (path, line), = labeled["sqli"]
    assert path == "db.py" and "SELECT" in (repo / path).read_text().split("\n")[line - 1]


def test_suite_has_both_bugs_and_clean_controls():
    assert any(c.clean for c in CASES) and any(not c.clean for c in CASES)
    assert {b.category for c in CASES for b in c.bugs} == {
        "security",
        "correctness",
        "tests",
    }


def test_score_matches_by_file_and_line_tolerance(tmp_path):
    c = case("off-by-one")
    _, labeled = build_repo(c, tmp_path)
    line = labeled["offbyone"][0][1]
    near = make_finding(file="paging.py", line=line + 2)
    far = make_finding(file="paging.py", line=line + 40)
    other_file = make_finding(file="other.py", line=line)
    assert score(c, report_with(near), labeled).found == {"offbyone": True}
    assert score(c, report_with(far), labeled).found == {"offbyone": False}
    assert score(c, report_with(other_file), labeled).found == {"offbyone": False}
    result = score(c, report_with(near, far), labeled)
    assert len(result.unlabeled) == 1


def test_any_finding_on_a_clean_case_is_a_false_positive(tmp_path):
    c = case("clean-refactor")
    _, labeled = build_repo(c, tmp_path)
    result = score(c, report_with(make_finding(file="textutil.py", line=2)), labeled)
    assert result.false_positives == 1
    assert "FALSE POS" in summarize([result])


def test_summary_reports_recall(tmp_path):
    c = case("off-by-one")
    _, labeled = build_repo(c, tmp_path)
    line = labeled["offbyone"][0][1]
    hit = score(c, report_with(make_finding(file="paging.py", line=line)), labeled)
    miss = score(c, report_with(), labeled)
    assert "recall: 1/1" in summarize([hit])
    assert "MISSED" in summarize([miss]) and "recall: 0/1" in summarize([miss])


def test_run_case_end_to_end_with_scripted_model(tmp_path):
    c = case("off-by-one")
    _, labeled = build_repo(c, tmp_path / "probe")
    line = labeled["offbyone"][0][1]
    found = raw_finding(
        reviewer="correctness",
        file="paging.py",
        line=line,
        evidence="start = number * size",
    )
    edited = {**found, "source_ids": [1]}
    client = FakeLLMClient(
        {
            "correctness": [submit_findings(found)],
            "editor": [submit_report([edited])],
        }
    )
    result = asyncio.run(run_case(c, tmp_path / "run", client))
    assert result.found == {"offbyone": True}


def test_list_mode_needs_no_model(capsys):
    assert main(["--list"]) == 0
    assert "sql-injection" in capsys.readouterr().out


def test_multi_file_cases_use_files_big_enough_for_excerpts(tmp_path):
    multi = [c for c in CASES if c.name.startswith("multi-")]
    assert len(multi) >= 4
    for i, c in enumerate(multi):
        repo, _ = build_repo(c, tmp_path / f"m{i}")
        changed = [p for p in c.head if c.head[p] != c.base.get(p)]
        assert any(len((repo / p).read_text()) > 3_000 for p in changed), c.name
    for c in multi:
        for bug in c.bugs:
            assert bug.related, c.name
            assert any(bug.related in p or bug.related in t for p, t in c.head.items())


def test_finding_must_name_related_code_to_be_fully_found(tmp_path):
    from pr_reviewer.evals.harness import verdict_for

    c = case("multi-caller-contract")
    _, labeled = build_repo(c, tmp_path)
    path, line = labeled["units"][0]
    vague = make_finding(file=path, line=line, explanation="returns the wrong thing")
    named = make_finding(
        file=path, line=line, explanation="invoice.py still formats it as dollars"
    )
    assert verdict_for(score(c, report_with(vague), labeled), "units") == "PARTIAL"
    assert verdict_for(score(c, report_with(named), labeled), "units") == "FOUND"
    assert verdict_for(score(c, report_with(), labeled), "units") == "MISSED"
