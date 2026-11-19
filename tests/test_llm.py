from types import SimpleNamespace

import pytest

from pr_reviewer.agents.llm import AnthropicClient, LLMError, ToolCall


class StubMessages:
    def __init__(self, response):
        self.response = response
        self.kwargs = None

    async def create(self, **kwargs):
        self.kwargs = kwargs
        return self.response


def make_client(content, stop_reason="tool_use"):
    response = SimpleNamespace(
        content=content,
        stop_reason=stop_reason,
        usage=SimpleNamespace(input_tokens=50, output_tokens=7),
    )
    messages = StubMessages(response)
    client = AnthropicClient(
        model="test-model", client=SimpleNamespace(messages=messages)
    )
    return client, messages


async def call(client):
    return await client.create(
        system="system",
        messages=[{"role": "user", "content": "hi"}],
        tools=[{"name": "t"}],
        tool_choice={"type": "auto"},
    )


async def test_converts_text_and_tool_use_blocks():
    client, messages = make_client(
        [
            SimpleNamespace(type="text", text="Checking."),
            SimpleNamespace(
                type="tool_use", id="c1", name="read_file", input={"path": "a"}
            ),
        ]
    )
    response = await call(client)

    assert response.text == "Checking."
    assert response.tool_calls == [
        ToolCall(id="c1", name="read_file", input={"path": "a"})
    ]
    assert (response.input_tokens, response.output_tokens) == (50, 7)
    assert response.stop_reason == "tool_use"
    assert messages.kwargs["model"] == "test-model"
    assert messages.kwargs["tool_choice"] == {"type": "auto"}
    assert messages.kwargs["system"] == "system"


async def test_rejects_non_object_tool_input():
    client, _ = make_client(
        [SimpleNamespace(type="tool_use", id="c", name="t", input="x")]
    )
    with pytest.raises(LLMError, match="not an object"):
        await call(client)


def test_model_falls_back_to_env(monkeypatch):
    monkeypatch.setenv("PR_REVIEWER_MODEL", "env-model")
    client = AnthropicClient(client=SimpleNamespace(messages=None))
    assert client.model == "env-model"


def test_sdk_client_uses_base_url_env(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-bf-test")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://bifrost.example.com/anthropic")
    client = AnthropicClient()
    assert (
        str(client._client.base_url).rstrip("/")
        == "https://bifrost.example.com/anthropic"
    )


def test_cache_breakpoint_marks_last_block_without_mutating_input():
    from pr_reviewer.agents.llm import with_cache_breakpoint

    messages = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": [{"type": "text", "text": "a"}]},
        {"role": "user", "content": [{"type": "tool_result", "content": "r"}]},
    ]
    marked = with_cache_breakpoint(messages)
    assert marked[-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert all(
        "cache_control" not in b
        for m in marked[:-1]
        for b in m["content"]
        if not isinstance(m["content"], str)
    )
    assert "cache_control" not in messages[-1]["content"][-1]
    only = with_cache_breakpoint([{"role": "user", "content": "first"}])
    assert only[0]["content"] == [
        {"type": "text", "text": "first", "cache_control": {"type": "ephemeral"}}
    ]
    assert with_cache_breakpoint([]) == []


def test_client_sends_cache_control_and_reads_cache_usage():
    import asyncio

    seen = {}

    class Messages:
        async def create(self, **kwargs):
            seen.update(kwargs)
            return SimpleNamespace(
                content=[],
                stop_reason="end_turn",
                usage=SimpleNamespace(
                    input_tokens=10,
                    output_tokens=5,
                    cache_read_input_tokens=900,
                    cache_creation_input_tokens=100,
                ),
            )

    client = AnthropicClient(model="m", client=SimpleNamespace(messages=Messages()))
    response = asyncio.run(
        client.create(
            system="s",
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            tool_choice={"type": "auto"},
        )
    )
    assert seen["messages"][-1]["content"][-1]["cache_control"]
    assert (response.cache_read_tokens, response.cache_write_tokens) == (900, 100)
    assert response.context_tokens == 10 + 900 + 100 + 5

    off = AnthropicClient(
        model="m", cache=False, client=SimpleNamespace(messages=Messages())
    )
    asyncio.run(
        off.create(
            system="s",
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            tool_choice={"type": "auto"},
        )
    )
    assert seen["messages"] == [{"role": "user", "content": "hi"}]
