"""Tool registry: a tool is a pydantic argument model plus a handler.

The argument model doubles as the JSON schema shown to the LLM and as the validator for what the LLM
sends back, so a malformed call becomes a clear error message the model can correct, not a crash.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, ValidationError

from vigil.llm.base import ToolSpec
from vigil.metrics import TOOL_CALLS
from vigil.security import redact

log = logging.getLogger(__name__)


@dataclass
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    handler: Callable[[Any], str] | None = None  # None = terminal tool, handled by the agent loop

    def spec(self) -> ToolSpec:
        schema = self.args_model.model_json_schema()
        schema.pop("title", None)
        return ToolSpec(self.name, self.description, schema)


class ToolRegistry:
    def __init__(self, max_output_chars: int = 12_000):
        self._tools: dict[str, Tool] = {}
        self.max_output_chars = max_output_chars

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def extend(self, tools: list[Tool]) -> ToolRegistry:
        for t in tools:
            self.register(t)
        return self

    def specs(self) -> list[ToolSpec]:
        return [t.spec() for t in self._tools.values()]

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def validate(self, name: str, arguments: dict[str, Any]) -> BaseModel:
        tool = self._tools[name]
        return tool.args_model.model_validate(arguments)

    def call(self, name: str, arguments: dict[str, Any]) -> str:
        tool = self._tools.get(name)
        if tool is None:
            TOOL_CALLS.labels(name, "unknown").inc()
            return f"ERROR: unknown tool '{name}'. Available: {', '.join(self._tools)}"
        try:
            args = tool.args_model.model_validate(arguments)
        except ValidationError as exc:
            TOOL_CALLS.labels(name, "invalid_args").inc()
            return f"ERROR: invalid arguments for {name}: {exc.errors(include_url=False)}"
        started = time.perf_counter()
        try:
            output = tool.handler(args)  # type: ignore[misc]
            TOOL_CALLS.labels(name, "ok").inc()
        except Exception as exc:  # a failing tool is information for the agent, not a crash
            log.warning("tool %s failed: %s", name, exc)
            TOOL_CALLS.labels(name, "error").inc()
            output = f"ERROR: {type(exc).__name__}: {exc}"
        log.debug("tool %s took %.2fs", name, time.perf_counter() - started)
        output = redact(output)
        if len(output) > self.max_output_chars:
            half = self.max_output_chars // 2
            output = (output[:half] + f"\n\n... [{len(output) - self.max_output_chars} characters truncated] ...\n\n"
                      + output[-half:])
        return output
