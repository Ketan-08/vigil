"""A scripted LLM for tests and offline walkthroughs.

It does not reason: it replays a fixed list of steps. Each step is either a final text answer, a list
of tool calls, or a function that looks at the conversation so far and returns one of those. This lets
the whole pipeline (webhook -> tools -> git -> tests -> PR) be tested without network access.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable
from typing import Any

from vigil.llm.base import LLMResponse, ToolCall, ToolSpec
from vigil.models import Usage

Step = str | list[tuple[str, dict[str, Any]]] | Callable[[list[dict[str, Any]]], Any]


class ScriptedLLM:
    model = "scripted"

    def __init__(self, steps: list[Step]):
        self.steps = list(steps)
        self.calls: list[dict[str, Any]] = []
        self._ids = itertools.count(1)

    def complete(self, system: str, messages: list[dict[str, Any]], tools: list[ToolSpec]) -> LLMResponse:
        self.calls.append({"system": system, "messages": list(messages), "tools": [t.name for t in tools]})
        if not self.steps:
            raise RuntimeError("ScriptedLLM ran out of steps")
        step = self.steps.pop(0)
        if callable(step):
            step = step(messages)
        usage = Usage(input_tokens=1000, output_tokens=200, llm_calls=1)
        if isinstance(step, str):
            return LLMResponse(text=step, usage=usage, stop_reason="end_turn")
        calls = [ToolCall(id=f"call_{next(self._ids)}", name=name, arguments=args) for name, args in step]
        return LLMResponse(text="", tool_calls=calls, usage=usage, stop_reason="tool_use")
