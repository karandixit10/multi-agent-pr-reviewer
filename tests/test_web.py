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
