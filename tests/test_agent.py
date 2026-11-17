import pytest
from conftest import FakeLLMClient, submit_findings, tool_call

from pr_reviewer.agent import AgentRunError, run_agent
from pr_reviewer.llm import LLMResponse
from pr_reviewer.reviewers import PROMPTS, submit_findings_tool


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
