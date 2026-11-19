"""A minimal tool-use loop shared by the reviewer and editor agents."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pr_reviewer.agents.llm import LLMClient, LLMResponse
from pr_reviewer.agents.tools import RepoTools, ToolError
from pr_reviewer.models import Usage

DEFAULT_MAX_STEPS = 12
DEFAULT_MAX_CONTEXT_TOKENS = 150_000


# (kind, detail): kind is "thinking" (a model call started), "tool" (a repository
# tool is being called) or "submit" (the agent handed in its result).
AgentEvent = Callable[[str, str], None]


class AgentRunError(RuntimeError):
    pass


@dataclass
class AgentOutcome:
    submission: dict[str, Any]
    usage: Usage


def _assistant_content(response: LLMResponse) -> list[dict[str, Any]]:
    content: list[dict[str, Any]] = []
    if response.text.strip():
        content.append({"type": "text", "text": response.text})
    for call in response.tool_calls:
        content.append(
            {"type": "tool_use", "id": call.id, "name": call.name, "input": call.input}
        )
    return content or [{"type": "text", "text": "(no output)"}]


async def run_agent(
    client: LLMClient,
    *,
    system: str,
    prompt: str,
    tools: RepoTools,
    submit_tool: dict[str, Any],
    max_steps: int = DEFAULT_MAX_STEPS,
    max_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS,
    on_event: AgentEvent | None = None,
) -> AgentOutcome:
    """Let the model call ``tools`` until it calls ``submit_tool``.

    The final step, or any step after the context budget is exceeded, forces
    the submit tool so every run ends with a submission or an error. A submit
    mixed with repository tools does not end the turn until those tools have
    run. On a forced step the submission is then accepted; earlier, the model
    must call submit alone after it has seen the tool results.
    """
    submit = submit_tool["name"]
    definitions = [*tools.definitions, submit_tool]
    messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
    usage = Usage()
    context_tokens = 0

    def emit(kind: str, detail: str) -> None:
        if on_event is not None:
            on_event(kind, detail)

    for step in range(1, max_steps + 1):
        force = step == max_steps or context_tokens >= max_context_tokens
        if force and step > 1:
            messages[-1]["content"] = [
                *_as_blocks(messages[-1]["content"]),
                {
                    "type": "text",
                    "text": f"Budget reached. Call {submit} now with what you have.",
                },
            ]
        emit("thinking", f"step {step}/{max_steps}")
        response = await client.create(
            system=system,
            messages=messages,
            tools=definitions,
            tool_choice={"type": "tool", "name": submit} if force else {"type": "auto"},
        )
        usage.steps += 1
        usage.input_tokens += response.input_tokens
        usage.output_tokens += response.output_tokens
        usage.cache_read_tokens += response.cache_read_tokens
        usage.cache_write_tokens += response.cache_write_tokens
        context_tokens = response.context_tokens
        if response.stop_reason == "max_tokens":
            raise AgentRunError("response truncated at max_tokens")

        messages.append({"role": "assistant", "content": _assistant_content(response)})
        submit_calls = [call for call in response.tool_calls if call.name == submit]
        repo_calls = [call for call in response.tool_calls if call.name != submit]
        if submit_calls and not repo_calls:
            emit("submit", f"after {usage.steps} step(s)")
            return AgentOutcome(submission=submit_calls[0].input, usage=usage)

        if not response.tool_calls:
            messages.append(
                {"role": "user", "content": f"Call {submit} to finish the task."}
            )
            continue

        results = []
        for call in response.tool_calls:
            if call.name == submit:
                if not force:
                    results.append(
                        {
                            "type": "tool_result",
                            "tool_use_id": call.id,
                            "content": (
                                f"Ignored {submit} because other tools were called "
                                "in the same response. Call it alone after using "
                                "their results."
                            ),
                            "is_error": True,
                        }
                    )
                continue
            emit("tool", describe_call(call.name, call.input))
            try:
                output = await asyncio.to_thread(tools.call, call.name, call.input)
                is_error = False
            except ToolError as exc:
                output, is_error = str(exc), True
            results.append(
                {
                    "type": "tool_result",
                    "tool_use_id": call.id,
                    "content": output,
                    "is_error": is_error,
                }
            )
        if submit_calls and force:
            emit("submit", f"after {usage.steps} step(s)")
            return AgentOutcome(submission=submit_calls[0].input, usage=usage)
        messages.append({"role": "user", "content": results})

    raise AgentRunError(f"no {submit} call after {max_steps} steps")


def describe_call(name: str, args: dict[str, Any]) -> str:
    """Short human-readable form of a tool call, e.g. ``read_file app.py:1-40``."""
    path = args.get("path")
    if name == "read_file" and path:
        start, end = args.get("start_line"), args.get("end_line")
        span = f":{start or 1}-{end}" if end else (f":{start}-" if start else "")
        return f"read_file {path}{span}"
    if name == "search_code":
        return f"search_code {str(args.get('pattern', ''))[:60]!r}"
    if name in ("list_files", "get_diff"):
        return f"{name} {path or ''}".strip()
    return name


def _as_blocks(content: Any) -> list[dict[str, Any]]:
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return list(content)
