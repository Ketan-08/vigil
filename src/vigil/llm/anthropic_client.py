"""Claude via the Anthropic Messages API."""

from __future__ import annotations

import json
from typing import Any

import anthropic

from vigil.llm.base import LLMResponse, ToolCall, ToolSpec
from vigil.models import Usage


class AnthropicClient:
    def __init__(self, api_key: str, model: str, max_tokens: int = 4096, http_client=None):
        self.model = model
        self.max_tokens = max_tokens
        self._client = anthropic.Anthropic(api_key=api_key, max_retries=4, http_client=http_client)

    @staticmethod
    def to_provider_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Neutral -> Anthropic. Tool results must sit in a user turn right after the tool_use turn,
        and roles must alternate, so consecutive tool/user messages are merged into one user turn."""
        out: list[dict[str, Any]] = []

        def append_user_block(block: dict[str, Any]) -> None:
            if out and out[-1]["role"] == "user":
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})

        for msg in messages:
            role = msg["role"]
            if role == "assistant":
                blocks: list[dict[str, Any]] = []
                if msg.get("content"):
                    blocks.append({"type": "text", "text": msg["content"]})
                for call in msg.get("tool_calls") or []:
                    blocks.append({"type": "tool_use", "id": call["id"], "name": call["name"], "input": call["arguments"]})
                if not blocks:
                    blocks.append({"type": "text", "text": "(no content)"})
                out.append({"role": "assistant", "content": blocks})
            elif role == "tool":
                append_user_block({"type": "tool_result", "tool_use_id": msg["tool_call_id"], "content": msg["content"]})
            else:
                append_user_block({"type": "text", "text": msg["content"]})
        return out

    def complete(self, system: str, messages: list[dict[str, Any]], tools: list[ToolSpec]) -> LLMResponse:
        response = self._client.messages.create(
            model=self.model,
            max_tokens=self.max_tokens,
            system=system,
            messages=self.to_provider_messages(messages),
            tools=[{"name": t.name, "description": t.description, "input_schema": t.input_schema} for t in tools],
        )
        text_parts, calls = [], []
        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                args = block.input if isinstance(block.input, dict) else json.loads(block.input or "{}")
                calls.append(ToolCall(id=block.id, name=block.name, arguments=args))
        usage = Usage(
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            llm_calls=1,
        )
        return LLMResponse(text="\n".join(text_parts), tool_calls=calls, usage=usage,
                           stop_reason=response.stop_reason or "")
