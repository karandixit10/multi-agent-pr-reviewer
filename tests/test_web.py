import asyncio
import json

import httpx
import pytest
from conftest import FakeLLMClient, raw_finding, submit_findings, submit_report

from pr_reviewer.change.git_diff import load_review_context
from pr_reviewer.frontends import service, web


def make_loader(git_repo):
    def loader(text, scratch, max_files=100):
        if service.parse_pr_ref(text) is None:
            raise service.ServiceError("expected a GitHub PR URL or owner/repo#123")
        return "o/r#1", git_repo, load_review_context(git_repo, "main", "feature")

    return loader


def scripted_client():
    finding = raw_finding(file="app.py", line=5)
    client = FakeLLMClient(
        {
            "security": [submit_findings(finding)],
            "editor": [
                submit_report(
                    [{**finding, "source_ids": [1]}],
                )
            ],
        }
    )
    client.model = "fake-model-1"
    return client


@pytest.fixture
def app(git_repo, tmp_path):
    return web.create_app(
        reports_dir=tmp_path / "reports",
        client_factory=scripted_client,
        loader=make_loader(git_repo),
    )


def http(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


async def wait_done(client, run_id):
    for _ in range(100):
        data = (await client.get(f"/api/runs/{run_id}")).json()
        if data["status"] != "running":
            return data
        await asyncio.sleep(0.05)
    raise AssertionError("run did not finish")


async def test_config_and_index(app):
    async with http(app) as c:
        cfg = (await c.get("/api/config")).json()
        assert cfg["reviewers"] == ["security", "correctness", "tests"]
        assert cfg["busy"] is False
        page = await c.get("/")
        assert page.status_code == 200 and "PR Reviewer" in page.text


async def test_preview_lists_files_and_estimates_without_a_model(app):
    async with http(app) as c:
        r = await c.post("/api/preview", json={"pr": "o/r#1"})
    body = r.json()
    assert r.status_code == 200
    assert "app.py" in body["files"]
    assert body["prompt_tokens_per_reviewer"] > 0
    assert body["max_model_calls"] == 3 * 12 + 10
    assert body["reviewers"] == ["security", "correctness", "tests"]


async def test_bad_pr_and_bad_options_are_rejected(app):
    async with http(app) as c:
        bad_pr = await c.post("/api/preview", json={"pr": "not a pr"})
        assert bad_pr.status_code == 400
        assert "GitHub PR" in bad_pr.json()["detail"]
        local_path = await c.post("/api/runs", json={"pr": "/etc/passwd"})
        assert local_path.status_code == 400
        bad_reviewer = await c.post(
            "/api/runs", json={"pr": "o/r#1", "reviewers": ["nope"]}
        )
        assert bad_reviewer.status_code == 422
        no_reviewers = await c.post("/api/runs", json={"pr": "o/r#1", "reviewers": []})
        assert no_reviewers.status_code == 422
        bad_editor = await c.post("/api/runs", json={"pr": "o/r#1", "editor": "x"})
        assert bad_editor.status_code == 422


async def test_full_run_returns_findings_usage_model_and_saves_files(app, tmp_path):
    async with http(app) as c:
        start = await c.post("/api/runs", json={"pr": "o/r#1"})
        assert start.status_code == 202
        run_id = start.json()["run_id"]
        data = await wait_done(c, run_id)

        assert data["status"] == "done"
        assert data["model"] == "fake-model-1"
        assert data["pr"] == "o/r#1"
        assert data["verdict"] == "blocking"
        assert data["counts"]["high"] == 1
        assert data["findings"][0]["finding"]["file"] == "app.py"
        total = data["usage"]["total"]
        assert total["input_tokens"] > 0
        assert total["fresh_tokens"] == (
            total["input_tokens"] + total["cache_write_tokens"] + total["output_tokens"]
        )
        assert set(data["usage"]["agents"]) >= {"security", "editor"}
        assert "# PR review" in data["markdown"]

        md = await c.get(f"/api/runs/{run_id}/report.md")
        assert md.status_code == 200 and md.text.startswith("# PR review")

        history = (await c.get("/api/runs")).json()
        assert [h["id"] for h in history] == [run_id]
        assert history[0]["model"] == "fake-model-1"
    assert (tmp_path / "reports" / f"{run_id}.json").is_file()
    assert (tmp_path / "reports" / f"{run_id}.md").is_file()


async def test_event_stream_reports_progress_then_done(app):
    async with http(app) as c:
        run_id = (await c.post("/api/runs", json={"pr": "o/r#1"})).json()["run_id"]
        async with c.stream("GET", f"/api/runs/{run_id}/events") as stream:
            lines = [ln async for ln in stream.aiter_lines() if ln.startswith("data:")]
    events = [json.loads(ln[5:]) for ln in lines]
    kinds = [e["type"] for e in events]
    assert kinds[0] == "status" and kinds[-1] == "done"
    assert "agent_done" in kinds
    assert {e["agent"] for e in events if e["type"] == "step"} >= {"security"}


async def test_rules_editor_and_reviewer_subset(app):
    async with http(app) as c:
        r = await c.post(
            "/api/runs",
            json={"pr": "o/r#1", "reviewers": ["security"], "editor": "rules"},
        )
        data = await wait_done(c, r.json()["run_id"])
    assert data["reviewers"] == ["security"] and data["editor"] == "rules"
    assert set(data["usage"]["agents"]) == {"security"}


async def test_only_one_run_at_a_time(git_repo, tmp_path):
    gate = asyncio.Event()
    inner = make_loader(git_repo)

    class Slow(FakeLLMClient):
        async def create(self, **kwargs):
            await gate.wait()
            return await super().create(**kwargs)

    slow = Slow({"security": [submit_findings()], "editor": []})
    app = web.create_app(
        reports_dir=tmp_path / "reports",
        client_factory=lambda: slow,
        loader=inner,
    )
    async with http(app) as c:
        first = await c.post("/api/runs", json={"pr": "o/r#1", "editor": "rules"})
        assert first.status_code == 202
        second = await c.post("/api/runs", json={"pr": "o/r#1"})
        assert second.status_code == 409
        assert (await c.get("/api/config")).json()["busy"] is True
        gate.set()
        await wait_done(c, first.json()["run_id"])
        assert (await c.get("/api/config")).json()["busy"] is False


async def test_missing_api_key_is_a_clear_error(git_repo, tmp_path):
    app = web.create_app(
        reports_dir=tmp_path / "reports", loader=make_loader(git_repo)
    )
    async with http(app) as c:
        r = await c.post("/api/runs", json={"pr": "o/r#1"})
    assert r.status_code == 400 and "ANTHROPIC_API_KEY" in r.json()["detail"]


async def test_agent_failure_is_reported_and_frees_the_slot(git_repo, tmp_path):
    class Boom(FakeLLMClient):
        async def create(self, **kwargs):
            raise RuntimeError("gateway down")

    app = web.create_app(
        reports_dir=tmp_path / "reports",
        client_factory=lambda: Boom(),
        loader=make_loader(git_repo),
    )
    async with http(app) as c:
        run_id = (await c.post("/api/runs", json={"pr": "o/r#1"})).json()["run_id"]
        data = await wait_done(c, run_id)
        assert (await c.get("/api/config")).json()["busy"] is False
    # Reviewer failures are recorded on the report, so the run still completes.
    assert data["status"] == "done"
    assert data["verdict"] == "incomplete"
    assert any("gateway down" in r for r in data["incomplete_reasons"])


async def test_unknown_and_unsafe_run_ids_are_404(app):
    async with http(app) as c:
        assert (await c.get("/api/runs/nope")).status_code == 404
        assert (await c.get("/api/runs/..%2Fsecret/report.md")).status_code == 404
        assert (await c.get("/api/runs/nope/events")).status_code == 404


async def test_history_ignores_foreign_json_files(app, tmp_path):
    reports = tmp_path / "reports"
    reports.mkdir()
    (reports / "other.json").write_text('{"hello": 1}')
    (reports / "broken.json").write_text("{not json")
    async with http(app) as c:
        assert (await c.get("/api/runs")).json() == []


def test_page_escapes_untrusted_text():
    html = (web.STATIC / "index.html").read_text()
    assert "const esc =" in html
    # Every finding field is rendered through esc(); no raw innerHTML of finding text.
    assert "${esc(f.title)}" in html and "${esc(f.explanation)}" in html
    assert "${f.title}" not in html and "${f.explanation}" not in html
    assert "<script src=" not in html


def test_page_handles_validation_errors_and_narrow_screens():
    html = (web.STATIC / "index.html").read_text()
    assert "function detailText" in html and "Array.isArray(d)" in html
    assert html.count('class="scroll"') >= 2 and "overflow-x:auto" in html


def test_rules_editor_label_does_not_claim_the_whole_run_is_free():
    html = (web.STATIC / "index.html").read_text()
    assert "editor makes no model call; reviewers still do" in html
    assert "rules (no model call)" not in html


# ---- local changes -------------------------------------------------------


async def test_local_branch_preview_and_run(git_repo, tmp_path):
    app = web.create_app(
        reports_dir=tmp_path / "reports", client_factory=scripted_client
    )
    async with http(app) as c:
        p = await c.post(
            "/api/preview", json={"source": "branch", "pr": str(git_repo), "base": "main"}
        )
        assert p.status_code == 200, p.text
        assert "app.py" in p.json()["files"]
        start = await c.post(
            "/api/runs", json={"source": "branch", "pr": str(git_repo), "base": "main"}
        )
        data = await wait_done(c, start.json()["run_id"])
    assert data["status"] == "done" and data["pr"].endswith("(HEAD)")
    assert (git_repo / "app.py").exists()  # the repo is only read


async def test_local_staged_and_uncommitted_modes(git_repo, tmp_path):
    from conftest import git

    (git_repo / "staged.py").write_text("A = 1\n")
    git(git_repo, "add", "staged.py")
    (git_repo / "loose.py").write_text("B = 2\n")
    app = web.create_app(reports_dir=tmp_path / "reports", client_factory=scripted_client)
    async with http(app) as c:
        staged = (
            await c.post(
                "/api/preview",
                json={"source": "staged", "pr": str(git_repo), "base": "main"},
            )
        ).json()
        loose = (
            await c.post(
                "/api/preview",
                json={"source": "uncommitted", "pr": str(git_repo), "base": "main"},
            )
        ).json()
    assert "staged.py" in staged["files"] and "loose.py" not in staged["files"]
    assert {"staged.py", "loose.py"} <= set(loose["files"])
    assert (git_repo / "loose.py").read_text() == "B = 2\n"


async def test_local_source_errors_are_clear(tmp_path, app):
    plain = tmp_path / "not-a-repo"
    plain.mkdir()
    async with http(app) as c:
        empty = await c.post("/api/preview", json={"source": "branch", "pr": ""})
        assert empty.status_code == 422 and "path" in empty.json()["detail"]
        missing = await c.post(
            "/api/preview", json={"source": "branch", "pr": str(tmp_path / "nope")}
        )
        assert missing.status_code == 400 and "not a directory" in missing.json()["detail"]
        nogit = await c.post("/api/preview", json={"source": "branch", "pr": str(plain)})
        assert nogit.status_code == 400
        badbase = await c.post(
            "/api/preview",
            json={"source": "branch", "pr": str(tmp_path / "repo"), "base": "--evil"},
        )
        assert badbase.status_code == 400


# ---- cancel ---------------------------------------------------------------


async def test_cancel_stops_a_running_review_and_frees_the_slot(git_repo, tmp_path):
    gate = asyncio.Event()  # never set: the model call hangs until cancelled

    class Hang(FakeLLMClient):
        async def create(self, **kwargs):
            await gate.wait()

    app = web.create_app(
        reports_dir=tmp_path / "reports",
        client_factory=lambda: Hang({}),
        loader=make_loader(git_repo),
    )
    async with http(app) as c:
        run_id = (await c.post("/api/runs", json={"pr": "o/r#1"})).json()["run_id"]
        await asyncio.sleep(0.1)
        assert (await c.get("/api/config")).json()["busy"] is True
        cancelled = await c.post(f"/api/runs/{run_id}/cancel")
        assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
        assert (await c.get("/api/config")).json()["busy"] is False
        state = (await c.get(f"/api/runs/{run_id}")).json()
        assert state["status"] == "cancelled"
        again = await c.post(f"/api/runs/{run_id}/cancel")
        assert again.status_code == 409
        assert (await c.post("/api/runs/nope/cancel")).status_code == 404
        assert (await c.get("/api/runs")).json() == []  # nothing saved
        follow_up = await c.post("/api/runs", json={"pr": "o/r#1"})
        assert follow_up.status_code == 202
        await c.post(f"/api/runs/{follow_up.json()['run_id']}/cancel")


# ---- triage ---------------------------------------------------------------


async def test_triage_is_saved_changed_cleared_and_summarised(app, tmp_path):
    async with http(app) as c:
        run_id = (await c.post("/api/runs", json={"pr": "o/r#1"})).json()["run_id"]
        await wait_done(c, run_id)
        url = f"/api/runs/{run_id}/triage"
        r = await c.put(url, json={"index": 0, "verdict": "real"})
        assert r.json() == {"triage": {"0": "real"}}
        assert (await c.get(f"/api/runs/{run_id}")).json()["triage"] == {"0": "real"}
        summary = (await c.get("/api/triage")).json()
        assert summary["real"] == 1 and summary["precision"] == 1.0
        await c.put(url, json={"index": 0, "verdict": "false_positive"})
        assert (await c.get("/api/triage")).json()["precision"] == 0.0
        await c.put(url, json={"index": 0, "verdict": None})
        empty = (await c.get("/api/triage")).json()
        assert empty["precision"] is None and empty["findings"] == 1
    saved = json.loads((tmp_path / "reports" / f"{run_id}.json").read_text())
    assert saved["triage"] == {}


async def test_triage_rejects_bad_input(app):
    async with http(app) as c:
        run_id = (await c.post("/api/runs", json={"pr": "o/r#1"})).json()["run_id"]
        await wait_done(c, run_id)
        url = f"/api/runs/{run_id}/triage"
        assert (await c.put(url, json={"index": 5, "verdict": "real"})).status_code == 422
        assert (await c.put(url, json={"index": 0, "verdict": "bogus"})).status_code == 422
        assert (await c.put(url, json={"index": -1, "verdict": "real"})).status_code == 422
        bad = await c.put("/api/runs/..%2Fx/triage", json={"index": 0, "verdict": "real"})
        assert bad.status_code == 404
        assert (await c.put("/api/runs/nope/triage", json={"index": 0, "verdict": "real"})).status_code == 404


def test_page_has_source_cancel_and_triage_controls():
    html = (web.STATIC / "index.html").read_text()
    assert 'name="source"' in html and 'id="cancelBtn"' in html
    assert "/triage" in html and "false_positive" in html


# ---- show the code --------------------------------------------------------


async def test_result_includes_code_around_each_finding(app, tmp_path):
    async with http(app) as c:
        run_id = (await c.post("/api/runs", json={"pr": "o/r#1"})).json()["run_id"]
        data = await wait_done(c, run_id)
        saved = (await c.get(f"/api/runs/{run_id}")).json()
    sn = data["snippets"][0]
    assert sn["line"] == 5 and sn["start"] == 1
    assert "query = f\"SELECT" in "\n".join(sn["lines"])
    assert saved["snippets"] == data["snippets"]  # still there after the clone is gone


def test_snippet_handles_missing_files_and_file_edges():
    from conftest import make_finding

    from pr_reviewer.models import ConsolidatedFinding, Report

    report = Report(
        base="a",
        head="b",
        files_reviewed=["x.py"],
        findings=[
            ConsolidatedFinding(finding=make_finding(file="x.py", line=2), reviewers=["security"]),
            ConsolidatedFinding(finding=make_finding(file="gone.py", line=1), reviewers=["security"]),
        ],
    )
    out = service.snippets(report, lambda p: "a\nb\nc" if p == "x.py" else None)
    assert out[0] == {"start": 1, "line": 2, "lines": ["a", "b", "c"]}
    assert out[1] is None


# ---- reconnect ------------------------------------------------------------


async def test_config_reports_the_active_run_and_its_log_can_be_replayed(git_repo, tmp_path):
    gate = asyncio.Event()

    class Slow(FakeLLMClient):
        async def create(self, **kwargs):
            await gate.wait()
            return await super().create(**kwargs)

    slow = Slow({"security": [submit_findings()], "editor": []})
    app = web.create_app(
        reports_dir=tmp_path / "reports",
        client_factory=lambda: slow,
        loader=make_loader(git_repo),
    )
    async with http(app) as c:
        assert (await c.get("/api/config")).json()["active_run"] is None
        run_id = (await c.post("/api/runs", json={"pr": "o/r#1", "editor": "rules"})).json()["run_id"]
        active = (await c.get("/api/config")).json()["active_run"]
        assert active["id"] == run_id and active["pr"] == "o/r#1"
        # A second viewer (a refreshed page) gets the log from the start.
        await asyncio.sleep(0.1)
        gate.set()
        await wait_done(c, run_id)
        async with c.stream("GET", f"/api/runs/{run_id}/events") as stream:
            lines = [ln async for ln in stream.aiter_lines() if ln.startswith("data:")]
        assert json.loads(lines[0][5:])["type"] == "status"
        assert (await c.get("/api/config")).json()["active_run"] is None


# ---- compare runs ---------------------------------------------------------


def _run(findings, **extra):
    return {
        "id": extra.get("id", "r"),
        "pr": "o/r#1",
        "findings": [
            {"finding": {"file": f, "line": ln, "severity": sev, "title": t}}
            for f, ln, sev, t in findings
        ],
    }


def test_compare_matches_by_file_and_nearby_line():
    a = _run([("a.py", 10, "high", "SQL"), ("b.py", 5, "low", "nit"), ("c.py", 1, "low", "x")])
    b = _run([("a.py", 12, "medium", "SQL injection"), ("b.py", 50, "low", "other"), ("d.py", 3, "high", "new")])
    out = service.compare_runs(a, b)
    assert [(m["a"]["file"], m["severity_changed"]) for m in out["both"]] == [("a.py", True)]
    assert {x["file"] for x in out["only_a"]} == {"b.py", "c.py"}
    assert {x["file"] for x in out["only_b"]} == {"b.py", "d.py"}


def test_compare_uses_each_b_finding_at_most_once():
    a = _run([("a.py", 10, "high", "one"), ("a.py", 11, "high", "two")])
    b = _run([("a.py", 10, "high", "only one")])
    out = service.compare_runs(a, b)
    assert len(out["both"]) == 1 and len(out["only_a"]) == 1 and out["only_b"] == []


async def test_compare_endpoint_and_unknown_runs(app):
    async with http(app) as c:
        ids = []
        for _ in range(2):
            ids.append((await c.post("/api/runs", json={"pr": "o/r#1"})).json()["run_id"])
            await wait_done(c, ids[-1])
            await asyncio.sleep(1.1)  # run ids carry a one-second timestamp
        out = (await c.get("/api/compare", params={"a": ids[0], "b": ids[1]})).json()
        assert len(out["both"]) == 1 and out["only_a"] == [] and out["only_b"] == []
        assert (await c.get("/api/compare", params={"a": ids[0], "b": "nope"})).status_code == 404
        assert (await c.get("/api/compare", params={"a": "../x", "b": ids[0]})).status_code == 404


def test_page_has_code_reconnect_and_compare():
    html = (web.STATIC / "index.html").read_text()
    assert "function snippet(" in html and "function resume(" in html
    assert 'id="compareBtn"' in html and "/api/compare" in html


def test_page_keeps_log_line_breaks_and_compares_older_to_newer():
    html = (web.STATIC / "index.html").read_text()
    assert "white-space:pre-wrap" in html.split("#log {")[1].split("}")[0]
    assert ".reverse();" in html


async def test_compare_rejects_runs_of_different_prs(app, tmp_path):
    async with http(app) as c:
        run_id = (await c.post("/api/runs", json={"pr": "o/r#1"})).json()["run_id"]
        await wait_done(c, run_id)
    reports = tmp_path / "reports"
    other = json.loads((reports / f"{run_id}.json").read_text())
    other["pr"] = "x/y#9"
    (reports / "other-run.json").write_text(json.dumps(other))
    async with http(app) as c:
        r = await c.get("/api/compare", params={"a": run_id, "b": "other-run"})
    assert r.status_code == 400 and "same PR" in r.json()["detail"]


def test_page_disables_compare_across_different_prs():
    html = (web.STATIC / "index.html").read_text()
    assert "data-pr=" in html and "e.dataset.pr !== pr" in html


async def test_config_reports_the_repo_the_server_runs_in(git_repo, monkeypatch, tmp_path):
    monkeypatch.chdir(git_repo)
    app = web.create_app(reports_dir=tmp_path / "reports", client_factory=scripted_client)
    async with http(app) as c:
        assert (await c.get("/api/config")).json()["default_repo"] == str(git_repo.resolve())
    monkeypatch.chdir(tmp_path)  # not a git repository
    app = web.create_app(reports_dir=tmp_path / "reports", client_factory=scripted_client)
    async with http(app) as c:
        assert (await c.get("/api/config")).json()["default_repo"] is None


def test_page_prefills_the_current_project():
    html = (web.STATIC / "index.html").read_text()
    assert "defaultRepo = c.default_repo" in html and "$('pr').value = defaultRepo" in html
