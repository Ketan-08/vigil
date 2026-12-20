"""The provider adapters against fake HTTP endpoints: request shape on the wire and response parsing."""

import json

# Recent anthropic/openai SDKs ship their own HTTP stack (httpx2); older releases use httpx.
try:
    import httpx2 as http
except ImportError:  # pragma: no cover
    import httpx as http

from vigil.llm.anthropic_client import AnthropicClient
from vigil.llm.base import ToolSpec
from vigil.llm.openai_client import OpenAIClient

TOOLS = [ToolSpec("read_file", "Read a file", {"type": "object", "properties": {"path": {"type": "string"}},
                                                 "required": ["path"]})]
MESSAGES = [{"role": "user", "content": "alert fired"}]


def test_anthropic_wire_format():
    captured = {}

    def handler(request: http.Request):
        captured.update(json.loads(request.content))
        return http.Response(200, json={
            "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
            "content": [{"type": "text", "text": "Let me look."},
                        {"type": "tool_use", "id": "toolu_1", "name": "read_file", "input": {"path": "app/x.py"}}],
            "stop_reason": "tool_use", "stop_sequence": None,
            "usage": {"input_tokens": 120, "output_tokens": 30}})

    client = AnthropicClient("sk-ant-test", "claude-sonnet-5-5", 1024,
                             http_client=http.Client(transport=http.MockTransport(handler)))
    resp = client.complete("be an SRE", MESSAGES, TOOLS)
    assert captured["system"] == "be an SRE" and captured["max_tokens"] == 1024
    assert captured["tools"][0]["input_schema"]["required"] == ["path"]
    assert resp.text == "Let me look." and resp.tool_calls[0].arguments == {"path": "app/x.py"}
    assert (resp.usage.input_tokens, resp.usage.output_tokens) == (120, 30)


def test_openai_wire_format():
    captured = {}

    def handler(request: http.Request):
        captured.update(json.loads(request.content))
        return http.Response(200, json={
            "id": "c1", "object": "chat.completion", "created": 0, "model": "m",
            "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "call_1", "type": "function",
                                "function": {"name": "read_file", "arguments": "{\"path\": \"app/x.py\"}"}}]}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60}})

    client = OpenAIClient("sk-test", "some-model", 512, base_url="http://llm.local/v1",
                          http_client=http.Client(transport=http.MockTransport(handler)))
    resp = client.complete("sys", MESSAGES, TOOLS)
    assert captured["messages"][0] == {"role": "system", "content": "sys"}
    assert captured["tools"][0]["function"]["name"] == "read_file"
    assert captured["max_completion_tokens"] == 512
    assert resp.tool_calls[0].name == "read_file" and resp.tool_calls[0].arguments == {"path": "app/x.py"}
    assert resp.usage.input_tokens == 50
