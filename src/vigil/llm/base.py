"""Provider-neutral LLM interface.

The agents speak one message format (below); each provider adapter converts it to its own API.
Keeping the conversation in a neutral, JSON-serialisable form is what lets a paused job (waiting for
a human answer in Slack) be stored in the database and resumed later, even by a different provider.

Neutral messages:
    {"role": "user", "content": "..."}
    {"role": "assistant", "content": "...", "tool_calls": [{"id": ..., "name": ..., "arguments": {...}}]}
    {"role": "tool", "tool_call_id": "...", "name": "...", "content": "..."}
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from vigil.models import Usage


@dataclass
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "name": self.name, "arguments": self.arguments}


@dataclass
class LLMResponse:
    text: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: Usage = field(default_factory=Usage)
    stop_reason: str = ""


class LLMClient(Protocol):
    model: str

    def complete(self, system: str, messages: list[dict[str, Any]], tools: list[ToolSpec]) -> LLMResponse: ...
