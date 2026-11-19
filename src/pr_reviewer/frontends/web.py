"""Local web UI and HTTP API: ``pr-review-ui``.

Binds to 127.0.0.1 and has no sign-in, so it is only safe on your own machine.
The API key stays on the server. Only public GitHub PR URLs are accepted.
"""

import argparse
import asyncio
import json
import os
import re
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from pydantic import BaseModel, Field

from pr_reviewer.agents.llm import DEFAULT_MODEL, MODEL_ENV_VAR, LLMClient
from pr_reviewer.agents.tools import RepoTools
from pr_reviewer.change.git_diff import GitError
from pr_reviewer.frontends import service
from pr_reviewer.models import REVIEWER_NAMES
from pr_reviewer.output.report import render_markdown

STATIC = Path(__file__).parent / "static"
_RUN_ID = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
ClientFactory = Callable[[], LLMClient]


TRIAGE_VERDICTS = ("real", "false_positive", "ignore")


class ReviewRequest(BaseModel):
    # source "pr": ``pr`` is a public PR ref. Otherwise ``pr`` is a local repo path.
    source: Literal["pr", "branch", "staged", "uncommitted"] = "pr"
    pr: str = Field(default="", max_length=500)
    base: str = Field(default="", max_length=200)
    reviewers: list[str] = Field(default_factory=lambda: list(REVIEWER_NAMES))
    editor: str = "agent"
    max_files: int = Field(default=service.DEFAULT_MAX_FILES, ge=1, le=300)


@dataclass
class Run:
    id: str
    pr: str
    status: str = "running"  # running | done | error | cancelled
    task: Any = None
    events: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    error: str | None = None


class TriageRequest(BaseModel):
    index: int = Field(ge=0)
    verdict: Literal["real", "false_positive", "ignore"] | None


def _validate(req: ReviewRequest) -> list[str]:
    if not req.pr.strip():
        raise HTTPException(
            422,
            "Please enter a pull request."
            if req.source == "pr"
            else "Please enter the path of a local git repository.",
        )
    reviewers = list(dict.fromkeys(req.reviewers))
    if not reviewers or any(r not in REVIEWER_NAMES for r in reviewers):
        raise HTTPException(422, f"reviewers must be a non-empty subset of {REVIEWER_NAMES}")
    if req.editor not in ("agent", "rules"):
        raise HTTPException(422, "editor must be 'agent' or 'rules'")
    return reviewers


def default_client() -> LLMClient:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise service.ServiceError(
            "ANTHROPIC_API_KEY is not set on the server (put it in ./.env)"
        )
    from pr_reviewer.agents.llm import AnthropicClient

    return AnthropicClient()


def model_name(client: LLMClient) -> str:
    return getattr(client, "model", None) or os.environ.get(MODEL_ENV_VAR) or DEFAULT_MODEL


def create_app(
    reports_dir: Path | str = "reports",
    client_factory: ClientFactory = default_client,
    loader: Callable[..., Any] = service.load_pull_request,
    local_loader: Callable[..., Any] = service.load_local,
) -> FastAPI:
    reports = Path(reports_dir)
    app = FastAPI(title="PR reviewer", docs_url=None, redoc_url=None)
    runs: dict[str, Run] = {}
    state: dict[str, Any] = {"active": None}
    triage_lock = threading.Lock()
    default_repo = service.current_repo()

    def fetch(req: ReviewRequest):
        scratch = Path(tempfile.mkdtemp(prefix="pr-review-ui-"))
        try:
            if req.source == "pr":
                label, repo, context = loader(req.pr, scratch, req.max_files)
            else:
                # A local repo is only read. ``scratch`` stays empty and is the
                # only thing that is ever deleted.
                label, repo, context = local_loader(
                    req.pr, req.source, req.base, req.max_files
                )
        except Exception:
            shutil.rmtree(scratch, ignore_errors=True)
            raise
        return label, repo, context, scratch

    def user_error(exc: Exception) -> HTTPException:
        if isinstance(exc, (service.ServiceError, GitError)):
            return HTTPException(400, str(exc))
        raise exc

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/api/config")
    def config() -> dict[str, Any]:
        return {
            "model": os.environ.get(MODEL_ENV_VAR) or DEFAULT_MODEL,
            "reviewers": list(REVIEWER_NAMES),
            "has_api_key": bool(os.environ.get("ANTHROPIC_API_KEY")),
            "busy": state["active"] is not None,
            "default_repo": default_repo,
            "active_run": (
                {"id": state["active"].id, "pr": state["active"].pr}
                if state["active"] is not None and state["active"].id != "pending"
                else None
            ),
        }

    @app.post("/api/preview")
    async def preview(req: ReviewRequest) -> dict[str, Any]:
        reviewers = _validate(req)
        try:
            label, _repo, context, scratch = await asyncio.to_thread(fetch, req)
        except Exception as exc:
            raise user_error(exc) from exc
        try:
            return service.preview(label, context, reviewers)
        finally:
            shutil.rmtree(scratch, ignore_errors=True)

    @app.post("/api/runs", status_code=202)
    async def start(req: ReviewRequest) -> dict[str, str]:
        reviewers = _validate(req)
        if state["active"] is not None:
            raise HTTPException(409, "a review is already running")
        try:
            client = client_factory()
        except service.ServiceError as exc:
            raise HTTPException(400, str(exc)) from exc
        started = datetime.now()
        run = Run(id="pending", pr=req.pr)
        state["active"] = run  # claim the slot before any await
        try:
            label, repo, context, scratch = await asyncio.to_thread(fetch, req)
        except Exception as exc:
            state["active"] = None
            raise user_error(exc) from exc
        run.id = service.report_basename(label, started)
        run.pr = label
        runs[run.id] = run

        def emit(event_type: str, /, **data: Any) -> None:
            run.events.append({"type": event_type, "t": round(time.time(), 2), **data})

        async def work() -> None:
            began = time.monotonic()
            try:
                emit("status", message=f"reviewing {len(context.files)} file(s)")
                if context.files:
                    report = await service.run_review(
                        repo,
                        context,
                        client,
                        reviewers=reviewers,
                        editor=req.editor,
                        on_event=lambda agent, kind, detail: emit(
                            "step", agent=agent, kind=kind, detail=detail
                        ),
                        on_done=lambda name, ok: emit("agent_done", agent=name, ok=ok),
                    )
                else:
                    report = service.empty_report(context)
                markdown = render_markdown(report)
                run.result = service.result_dict(
                    report,
                    markdown,
                    run_id=run.id,
                    label=label,
                    model=model_name(client),
                    reviewers=reviewers,
                    editor=req.editor,
                    started=started,
                    duration_s=time.monotonic() - began,
                )
                run.result["snippets"] = service.snippets(
                    report, RepoTools(repo, context).try_read_source
                )
                reports.mkdir(parents=True, exist_ok=True)
                (reports / f"{run.id}.md").write_text(markdown, encoding="utf-8")
                (reports / f"{run.id}.json").write_text(
                    json.dumps(run.result), encoding="utf-8"
                )
                run.status = "done"
                emit("done")
            except asyncio.CancelledError:
                run.status = "cancelled"
                emit("cancelled", message="cancelled by user")
                raise
            except Exception as exc:  # noqa: BLE001 - shown to the user, not swallowed
                run.status = "error"
                run.error = f"{type(exc).__name__}: {exc}"
                emit("error", message=run.error)
            finally:
                shutil.rmtree(scratch, ignore_errors=True)
                state["active"] = None

        run.task = asyncio.create_task(work())
        return {"run_id": run.id}

    @app.post("/api/runs/{run_id}/cancel")
    async def cancel(run_id: str) -> dict[str, str]:
        run = runs.get(run_id)
        if run is None:
            raise HTTPException(404, "unknown run")
        if run.status != "running" or run.task is None:
            raise HTTPException(409, "run is not running")
        run.task.cancel()
        await asyncio.gather(run.task, return_exceptions=True)
        return {"status": run.status}

    def load_saved(run_id: str) -> dict[str, Any]:
        if not _RUN_ID.match(run_id):
            raise HTTPException(404, "unknown run")
        path = reports / f"{run_id}.json"
        if not path.is_file():
            raise HTTPException(404, "unknown run")
        return json.loads(path.read_text(encoding="utf-8"))

    @app.get("/api/runs/{run_id}/events")
    async def events(run_id: str) -> StreamingResponse:
        run = runs.get(run_id)
        if run is None:
            raise HTTPException(404, "unknown run")

        async def stream():
            sent = 0
            while True:
                while sent < len(run.events):
                    yield f"data: {json.dumps(run.events[sent])}\n\n"
                    sent += 1
                if run.status != "running" and sent >= len(run.events):
                    return
                await asyncio.sleep(0.3)

        return StreamingResponse(stream(), media_type="text/event-stream")

    @app.get("/api/runs/{run_id}")
    def get_run(run_id: str) -> dict[str, Any]:
        run = runs.get(run_id)
        if run is not None:
            if run.status == "running":
                return {"id": run.id, "pr": run.pr, "status": "running"}
            if run.status in ("error", "cancelled"):
                return {
                    "id": run.id,
                    "pr": run.pr,
                    "status": run.status,
                    "error": run.error or "cancelled by user",
                }
            return {"status": "done", **(run.result or {})}
        return {"status": "done", **load_saved(run_id)}

    @app.put("/api/runs/{run_id}/triage")
    def set_triage(run_id: str, req: TriageRequest) -> dict[str, Any]:
        with triage_lock:
            data = load_saved(run_id)
            if req.index >= len(data.get("findings", [])):
                raise HTTPException(422, "no such finding")
            marks = data.setdefault("triage", {})
            if req.verdict is None:
                marks.pop(str(req.index), None)
            else:
                marks[str(req.index)] = req.verdict
            path = reports / f"{run_id}.json"
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data), encoding="utf-8")
            tmp.replace(path)
            live = runs.get(run_id)
            if live is not None and live.result is not None:
                live.result["triage"] = marks
        return {"triage": marks}

    @app.get("/api/compare")
    def compare(a: str, b: str) -> dict[str, Any]:
        left, right = load_saved(a), load_saved(b)
        if left.get("pr") != right.get("pr"):
            raise HTTPException(400, "only runs of the same PR can be compared")
        return service.compare_runs(left, right)

    @app.get("/api/triage")
    def triage_summary() -> dict[str, Any]:
        counts = {v: 0 for v in TRIAGE_VERDICTS}
        total = 0
        for path in reports.glob("*.json"):
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(d, dict) or "usage" not in d:
                continue
            total += len(d.get("findings", []))
            for v in (d.get("triage") or {}).values():
                if v in counts:
                    counts[v] += 1
        judged = counts["real"] + counts["false_positive"]
        return {
            **counts,
            "findings": total,
            "precision": round(counts["real"] / judged, 3) if judged else None,
        }

    @app.get("/api/runs/{run_id}/report.md")
    def report_md(run_id: str) -> PlainTextResponse:
        data = load_saved(run_id)
        return PlainTextResponse(data["markdown"], media_type="text/markdown")

    @app.get("/api/runs")
    def history() -> list[dict[str, Any]]:
        out = []
        for path in sorted(reports.glob("*.json"), reverse=True):
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(d, dict) or "usage" not in d:
                continue
            out.append(
                {
                    "id": d.get("id", path.stem),
                    "pr": d.get("pr"),
                    "model": d.get("model"),
                    "verdict": d.get("verdict"),
                    "started_at": d.get("started_at"),
                    "findings": len(d.get("findings", [])),
                    "fresh_tokens": d["usage"]["total"].get("fresh_tokens", 0),
                }
            )
        return sorted(out, key=lambda r: r.get("started_at") or "", reverse=True)

    return app


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pr-review-ui", description="Local web UI for the PR reviewer."
    )
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--reports-dir", default="reports")
    args = parser.parse_args(argv)

    from types import SimpleNamespace

    from pr_reviewer.frontends.cli import _apply_env_file

    _apply_env_file(SimpleNamespace(env_file=None))
    import uvicorn

    # 127.0.0.1 only: there is no authentication.
    uvicorn.run(create_app(args.reports_dir), host="127.0.0.1", port=args.port)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
