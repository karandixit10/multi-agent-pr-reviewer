"""Model access for agents through the Anthropic Messages API.

The endpoint comes from ``ANTHROPIC_BASE_URL``, so a gateway such as Bifrost
(``https://<host>/anthropic``) works without code changes.
"""

import copy
import os
from dataclasses import dataclass, field
from typing import Any, Protocol

DEFAULT_MODEL = "claude-opus-4-5"
MODEL_ENV_VAR = "PR_REVIEWER_MODEL"


class LLMError(RuntimeError):
    pass


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict[str, Any]


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    stop_reason: str | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    # Input tokens served from / written to the prompt cache. The API reports
    # them separately from ``input_tokens``, which counts only uncached input.
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    @property
    def context_tokens(self) -> int:
        return (
            self.input_tokens
            + self.cache_read_tokens
            + self.cache_write_tokens
            + self.output_tokens
        )


def with_cache_breakpoint(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Copy ``messages`` with a cache breakpoint on the last content block.

    Everything before the breakpoint (tools, system, earlier turns) is cached,
    so each step of an agent only pays full price for what it added. The
    caller's messages are left untouched.
    """
    if not messages:
        return messages
    out = copy.deepcopy(messages)
    content = out[-1]["content"]
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
        out[-1]["content"] = content
    if content:
        content[-1]["cache_control"] = {"type": "ephemeral"}
    return out


class LLMClient(Protocol):
    async def create(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: dict[str, Any],
    ) -> LLMResponse: ...


class AnthropicClient:
    def __init__(
        self,
        model: str | None = None,
        *,
        max_tokens: int = 8192,
        timeout: float = 300.0,
        max_retries: int = 3,
        cache: bool = True,
        client: Any = None,
    ) -> None:
        self.model = model or os.environ.get(MODEL_ENV_VAR) or DEFAULT_MODEL
        self.max_tokens = max_tokens
        self.cache = cache
        if client is None:
            from anthropic import AsyncAnthropic

            client = AsyncAnthropic(timeout=timeout, max_retries=max_retries)
        self._client = client

    async def create(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        tool_choice: dict[str, Any],
    ) -> LLMResponse:
        if self.cache:
            messages = with_cache_breakpoint(messages)
        response = await self._client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=system,
            messages=messages,
            tools=tools,
            tool_choice=tool_choice,
        )
        result = LLMResponse(stop_reason=response.stop_reason)
        texts = []
        for block in response.content:
            if block.type == "text":
                texts.append(block.text)
            elif block.type == "tool_use":
                if not isinstance(block.input, dict):
                    raise LLMError(f"tool {block.name} input is not an object")
                result.tool_calls.append(
                    ToolCall(id=block.id, name=block.name, input=block.input)
                )
        result.text = "\n".join(texts)
        usage = getattr(response, "usage", None)
        if usage is not None:
            result.input_tokens = usage.input_tokens or 0
            result.output_tokens = usage.output_tokens or 0
            result.cache_read_tokens = (
                getattr(usage, "cache_read_input_tokens", 0) or 0
            )
            result.cache_write_tokens = (
                getattr(usage, "cache_creation_input_tokens", 0) or 0
            )
        return result
