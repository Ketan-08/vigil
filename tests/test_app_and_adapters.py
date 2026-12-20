import json

import httpx
from fastapi.testclient import TestClient

from tests.conftest import SCENARIOS
from vigil.app import create_app
from vigil.integrations.github import GitHub
from vigil.integrations.notify import GoogleChatNotifier, SlackNotifier
from vigil.llm.anthropic_client import AnthropicClient
from vigil.llm.mock import ScriptedLLM
from vigil.llm.openai_client import OpenAIClient


def load(name):
    return json.loads((SCENARIOS / name / "alert.json").read_text())


def test_webhooks_enqueue_dedupe_and_resolve(make_ctx):
    ctx = make_ctx(ScriptedLLM([]))
    client = TestClient(create_app(ctx, start_workers=False))
    assert client.post("/webhooks/grafana", json=load("coupon-unknown-code")).status_code == 401
    r = client.post("/webhooks/grafana?token=secret-token", json=load("coupon-unknown-code"))
    assert r.status_code == 202 and r.json()["results"][0]["action"] == "queued"
    # same alert again via GoAlert and IRM: attached to the same job
    r2 = client.post("/webhooks/goalert?token=secret-token", json=load("rating-no-reviews"))
    r3 = client.post("/webhooks/grafana-irm", headers={"x-vigil-token": "secret-token"},
                     json=load("gift-wrap-required"))
    assert r2.json()["results"][0]["action"] == "deduplicated"
    assert r3.json()["results"][0]["action"] == "deduplicated"
    # it resolves before a worker picked it up -> skipped
    resolved = load("coupon-unknown-code")
    resolved["alerts"][0]["status"] = "resolved"
    r4 = client.post("/webhooks/grafana?token=secret-token", json=resolved)
    assert r4.json()["results"][0]["action"] == "skipped"
    jobs = client.get("/jobs").json()
    assert len(jobs) == 1 and jobs[0]["status"] == "skipped"
    assert "Vigil jobs" in client.get("/").text
    assert "vigil_events_received_total" in client.get("/metrics").text


def test_slack_url_verification(make_ctx):
    client = TestClient(create_app(make_ctx(ScriptedLLM([])), start_workers=False))
    assert client.post("/webhooks/slack/events", json={"type": "url_verification", "challenge": "abc"}).json() == \
        {"challenge": "abc"}


def test_anthropic_message_conversion_merges_tool_results_into_one_user_turn():
    msgs = [
        {"role": "user", "content": "alert"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "name": "t1", "arguments": {}},
                                                            {"id": "b", "name": "t2", "arguments": {"x": 1}}]},
        {"role": "tool", "tool_call_id": "a", "name": "t1", "content": "r1"},
        {"role": "tool", "tool_call_id": "b", "name": "t2", "content": "r2"},
        {"role": "user", "content": "budget warning"},
    ]
    out = AnthropicClient.to_provider_messages(msgs)
    assert [m["role"] for m in out] == ["user", "assistant", "user"]
    assert [b["type"] for b in out[2]["content"]] == ["tool_result", "tool_result", "text"]
    assert out[1]["content"][1] == {"type": "tool_use", "id": "b", "name": "t2", "input": {"x": 1}}


def test_openai_message_conversion():
    msgs = [{"role": "user", "content": "hi"},
            {"role": "assistant", "content": "", "tool_calls": [{"id": "a", "name": "t", "arguments": {"k": 2}}]},
            {"role": "tool", "tool_call_id": "a", "name": "t", "content": "ok"}]
    out = OpenAIClient.to_provider_messages("sys", msgs)
    assert out[0] == {"role": "system", "content": "sys"}
    assert out[2]["tool_calls"][0]["function"] == {"name": "t", "arguments": '{"k": 2}'}
    assert out[3] == {"role": "tool", "tool_call_id": "a", "content": "ok"}


def test_github_pr_falls_back_when_drafts_unavailable():
    seen = []

    def handler(request: httpx.Request):
        body = json.loads(request.content or b"{}")
        seen.append((request.url.path, body))
        if request.url.path.endswith("/pulls") and body.get("draft"):
            return httpx.Response(422, json={"message": "Draft pull requests are not supported"})
        if request.url.path.endswith("/pulls"):
            return httpx.Response(201, json={"number": 7, "html_url": "https://github.com/o/r/pull/7"})
        return httpx.Response(200, json={})

    gh = GitHub("t", client=httpx.Client(base_url="https://api.github.com", transport=httpx.MockTransport(handler)))
    url = gh.open_pull_request("o/r", "vigil/fix", "main", "fix", "body", draft=True, labels=["vigil"])
    assert url == "https://github.com/o/r/pull/7"
    assert seen[-1][0] == "/repos/o/r/issues/7/labels"


def test_chat_notifiers_thread_replies():
    slack_calls, gchat_calls = [], []

    def slack(request):
        body = json.loads(request.content)
        slack_calls.append(body)
        return httpx.Response(200, json={"ok": True, "channel": "C9", "ts": "111.222"})

    def gchat(request):
        gchat_calls.append((dict(request.url.params), json.loads(request.content)))
        return httpx.Response(200, json={"name": "spaces/s/messages/m", "thread": {"name": "spaces/s/threads/t"}})

    s = SlackNotifier("xoxb-x", "#inc", httpx.Client(base_url="https://slack.com/api", transport=httpx.MockTransport(slack)))
    ref = s.post("first")
    s.post("second", thread_ref=ref)
    assert ref == "slack:C9:111.222" and slack_calls[1]["thread_ts"] == "111.222"

    g = GoogleChatNotifier("https://chat.googleapis.com/v1/spaces/s/messages", httpx.Client(transport=httpx.MockTransport(gchat)))
    gref = g.post("first", thread_key="vigil-job-1")
    g.post("second", thread_ref=gref)
    assert gref == "gchat:spaces/s/threads/t"
    assert gchat_calls[0][0]["threadKey"] == "vigil-job-1"
    assert gchat_calls[1][1]["thread"] == {"name": "spaces/s/threads/t"}
