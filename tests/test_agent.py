import pytest
from conftest import FakeLLMClient, submit_findings, tool_call

from pr_reviewer.agents.llm import LLMResponse, ToolCall
from pr_reviewer.agents.loop import AgentRunError, run_agent
from pr_reviewer.agents.reviewers import PROMPTS, submit_findings_tool


async def run(client, tools, **kwargs):
    return await run_agent(
        client,
        system=PROMPTS["security"],
        prompt="review this",
        tools=tools,
        submit_tool=submit_findings_tool(),
        **kwargs,
    )


async def test_agent_uses_tools_then_submits(tools):
    client = FakeLLMClient(
        {
            "security": [
                tool_call("read_file", "c1", path="app.py", start_line=5, end_line=5),
                submit_findings({"title": "x"}),
            ]
        }
    )
    outcome = await run(client, tools)

    assert outcome.submission == {"findings": [{"title": "x"}]}
    assert outcome.usage.model_dump() == {
        "steps": 2,
        "input_tokens": 200,
        "output_tokens": 20,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }
    second = client.requests["security"][1]
    assert second["tools"] == [
        "read_file",
        "search_code",
        "list_files",
        "get_diff",
        "submit_findings",
    ]
    result = second["messages"][-1]["content"][0]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "c1"
    assert result["is_error"] is False
    assert '    5      query = f"SELECT' in result["content"]


async def test_tool_errors_are_returned_to_the_model(tools):
    client = FakeLLMClient(
        {"security": [tool_call("read_file", path="../x"), submit_findings()]}
    )
    await run(client, tools)
    result = client.requests["security"][1]["messages"][-1]["content"][0]
    assert result["is_error"] is True
    assert "invalid path" in result["content"]


async def test_agent_is_nudged_when_it_stops_without_tools(tools):
    client = FakeLLMClient(
        {
            "security": [
                LLMResponse(text="Looks fine.", stop_reason="end_turn"),
                submit_findings(),
            ]
        }
    )
    await run(client, tools)
    messages = client.requests["security"][1]["messages"]
    assert messages[1] == {
        "role": "assistant",
        "content": [{"type": "text", "text": "Looks fine."}],
    }
    assert "submit_findings" in messages[2]["content"]


async def test_last_step_forces_submit(tools):
    client = FakeLLMClient(
        {
            "security": [
                tool_call("list_files"),
                tool_call("list_files"),
                submit_findings(),
            ]
        }
    )
    await run(client, tools, max_steps=3)
    choices = [r["tool_choice"] for r in client.requests["security"]]
    assert choices == [
        {"type": "auto"},
        {"type": "auto"},
        {"type": "tool", "name": "submit_findings"},
    ]
    assert (
        "Budget reached"
        in client.requests["security"][2]["messages"][-1]["content"][-1]["text"]
    )


async def test_context_budget_forces_submit(tools):
    big = tool_call("list_files")
    big.input_tokens = 10_000
    client = FakeLLMClient({"security": [big, submit_findings()]})
    await run(client, tools, max_context_tokens=5_000)
    assert client.requests["security"][1]["tool_choice"]["type"] == "tool"


async def test_truncated_response_raises(tools):
    client = FakeLLMClient({"security": [LLMResponse(stop_reason="max_tokens")]})
    with pytest.raises(AgentRunError, match="truncated"):
        await run(client, tools)


async def test_missing_submit_after_forced_step_raises(tools):
    client = FakeLLMClient({"security": [tool_call("list_files")]})
    with pytest.raises(AgentRunError, match="no submit_findings call"):
        await run(client, tools, max_steps=1)


def _mixed_submit(submit_first: bool) -> LLMResponse:
    submit = ToolCall(
        id="submit", name="submit_findings", input={"findings": [{"title": "early"}]}
    )
    read = ToolCall(
        id="c1",
        name="read_file",
        input={"path": "app.py", "start_line": 5, "end_line": 5},
    )
    calls = [submit, read] if submit_first else [read, submit]
    return LLMResponse(tool_calls=calls, stop_reason="tool_use")


async def test_forced_step_runs_tools_mixed_with_submit(tools, monkeypatch):
    called = []
    original = tools.call

    def spy(name, arguments):
        called.append(name)
        return original(name, arguments)

    monkeypatch.setattr(tools, "call", spy)
    client = FakeLLMClient({"security": [_mixed_submit(submit_first=True)]})
    outcome = await run(client, tools, max_steps=1)

    assert called == ["read_file"]
    assert outcome.submission == {"findings": [{"title": "early"}]}


async def test_submit_mixed_with_tools_is_deferred(tools):
    client = FakeLLMClient(
        {
            "security": [
                _mixed_submit(submit_first=False),
                submit_findings({"title": "x"}),
            ]
        }
    )
    outcome = await run(client, tools)

    assert outcome.submission == {"findings": [{"title": "x"}]}
    results = client.requests["security"][1]["messages"][-1]["content"]
    by_id = {item["tool_use_id"]: item for item in results}
    assert by_id["c1"]["is_error"] is False
    assert "SELECT" in by_id["c1"]["content"]
    assert by_id["submit"]["is_error"] is True


async def test_cached_input_counts_toward_the_context_budget_and_usage(repo_tools):
    from conftest import submit_findings

    from pr_reviewer.agents.llm import LLMResponse

    class Cached(FakeLLMClient):
        async def create(self, **kwargs):
            response = await super().create(**kwargs)
            return LLMResponse(
                text=response.text,
                tool_calls=response.tool_calls,
                stop_reason=response.stop_reason,
                input_tokens=10,
                output_tokens=5,
                cache_read_tokens=1_000,
                cache_write_tokens=200,
            )

    client = Cached({"security": [submit_findings()]})
    outcome = await run_agent(
        client,
        system=PROMPTS["security"],
        prompt="p",
        tools=repo_tools,
        submit_tool=submit_findings_tool(),
    )
    assert outcome.usage.cache_read_tokens == 1_000
    assert outcome.usage.cache_write_tokens == 200
