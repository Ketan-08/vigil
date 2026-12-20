"""OpenAI Chat Completions, or any OpenAI-compatible server (Ollama, vLLM, Groq...) via base_url."""

from __future__ import annotations

import json
from typing import Any

import openai

from vigil.llm.base import LLMResponse, ToolCall, ToolSpec
from vigil.models import Usage


class OpenAIClient:
    def __init__(self, api_key: str | None, model: str, max_tokens: int = 4096, base_url: str | None = None,
                 http_client=None):
        self.model = model
        self.max_tokens = max_tokens
        self._client = openai.OpenAI(api_key=api_key or "not-needed", base_url=base_url, max_retries=4,
                                     http_client=http_client)

    @staticmethod
    def to_provider_messages(system: str, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = [{"role": "system", "content": system}]
        for msg in messages:
            if msg["role"] == "assistant":
                entry: dict[str, Any] = {"role": "assistant", "content": msg.get("content") or None}
                if msg.get("tool_calls"):
                    entry["tool_calls"] = [
                        {"id": c["id"], "type": "function",
                         "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])}}
                        for c in msg["tool_calls"]
                    ]
                out.append(entry)
            elif msg["role"] == "tool":
                out.append({"role": "tool", "tool_call_id": msg["tool_call_id"], "content": msg["content"]})
            else:
                out.append({"role": "user", "content": msg["content"]})
        return out

    def complete(self, system: str, messages: list[dict[str, Any]], tools: list[ToolSpec]) -> LLMResponse:
        response = self._client.chat.completions.create(
            model=self.model,
            max_completion_tokens=self.max_tokens,
            messages=self.to_provider_messages(system, messages),
            tools=[{"type": "function", "function": {"name": t.name, "description": t.description,
                                                     "parameters": t.input_schema}} for t in tools],
        )
        choice = response.choices[0]
        calls = []
        for call in choice.message.tool_calls or []:
            try:
                args = json.loads(call.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {"_raw": call.function.arguments}
            calls.append(ToolCall(id=call.id, name=call.function.name, arguments=args))
        usage = Usage(
            input_tokens=getattr(response.usage, "prompt_tokens", 0) or 0,
            output_tokens=getattr(response.usage, "completion_tokens", 0) or 0,
            llm_calls=1,
        )
        return LLMResponse(text=choice.message.content or "", tool_calls=calls, usage=usage,
                           stop_reason=choice.finish_reason or "")
