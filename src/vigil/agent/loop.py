"""The agent loop: ask the model, run the tools it calls, feed results back, repeat.

Stops when the model calls a terminal tool (e.g. submit_diagnosis, ask_clarification), when the step
budget runs out, or when the model keeps answering in prose without calling a tool. Terminal tool
arguments are validated against their schema; invalid ones go back to the model to fix.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import ValidationError

from vigil.llm.base import LLMClient, ToolCall
from vigil.metrics import LLM_TOKENS
from vigil.models import Usage
from vigil.tools.base import ToolRegistry

log = logging.getLogger(__name__)


@dataclass
class AgentResult:
    terminal_tool: str | None
    terminal_args: Any | None
    terminal_call_id: str | None
    messages: list[dict[str, Any]]
    usage: Usage
    steps: int
    stop_reason: str  # "terminal_tool" | "max_steps" | "no_tool_calls"
    transcript: list[str] = field(default_factory=list)


def run_agent(
    llm: LLMClient,
    system: str,
    messages: list[dict[str, Any]],
    registry: ToolRegistry,
    terminal_tools: set[str],
    max_steps: int,
    on_event: Callable[[str], None] | None = None,
) -> AgentResult:
    usage = Usage()
    transcript: list[str] = []
    nudges = 0
    emit = on_event or (lambda _msg: None)

    for step in range(1, max_steps + 1):
        if step == max_steps:
            messages.append({"role": "user", "content": (
                "Step budget almost exhausted. Call your submit tool now with your best conclusion, "
                "stating your confidence honestly."
            )})
        response = llm.complete(system, messages, registry.specs())
        usage.add(response.usage)
        LLM_TOKENS.labels("input").inc(response.usage.input_tokens)
        LLM_TOKENS.labels("output").inc(response.usage.output_tokens)

        messages.append({
            "role": "assistant",
            "content": response.text,
            "tool_calls": [c.to_dict() for c in response.tool_calls],
        })
        if response.text.strip():
            transcript.append(f"[think] {response.text.strip()[:500]}")

        if not response.tool_calls:
            nudges += 1
            if nudges > 2:
                return AgentResult(None, None, None, messages, usage, step, "no_tool_calls", transcript)
            messages.append({"role": "user", "content": (
                "Continue by calling one of the available tools. When you are done, call "
                f"{' or '.join(sorted(terminal_tools))}."
            )})
            continue

        terminal: tuple[ToolCall, Any] | None = None
        for call in response.tool_calls:
            usage.tool_calls += 1
            if call.name in terminal_tools:
                try:
                    args = registry.validate(call.name, call.arguments)
                except ValidationError as exc:
                    messages.append({"role": "tool", "tool_call_id": call.id, "name": call.name,
                                     "content": f"ERROR: invalid arguments: {exc.errors(include_url=False)}. "
                                                "Fix them and call the tool again."})
                    continue
                if terminal is None:
                    terminal = (call, args)
                    continue
                # A second terminal call in the same turn: acknowledge it so the transcript stays valid.
                messages.append({"role": "tool", "tool_call_id": call.id, "name": call.name,
                                 "content": "Ignored: another terminal tool was already called this turn."})
                continue
            emit(f"tool {call.name}({_short(call.arguments)})")
            output = registry.call(call.name, call.arguments)
            transcript.append(f"[tool] {call.name}({_short(call.arguments)}) -> {output[:300]!r}")
            messages.append({"role": "tool", "tool_call_id": call.id, "name": call.name, "content": output})

        if terminal is not None:
            call, args = terminal
            emit(f"{call.name}")
            return AgentResult(call.name, args, call.id, messages, usage, step, "terminal_tool", transcript)

    return AgentResult(None, None, None, messages, usage, max_steps, "max_steps", transcript)


def _short(args: dict[str, Any], limit: int = 120) -> str:
    text = ", ".join(f"{k}={v!r}" for k, v in args.items())
    return text if len(text) <= limit else text[: limit - 3] + "..."
