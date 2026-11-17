"""Model access for agents through the Anthropic Messages API.

The endpoint comes from ``ANTHROPIC_BASE_URL``, so a gateway such as Bifrost
(``https://<host>/anthropic``) works without code changes.
"""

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
        client: Any = None,
    ) -> None:
        self.model = model or os.environ.get(MODEL_ENV_VAR) or DEFAULT_MODEL
        self.max_tokens = max_tokens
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
        return result
