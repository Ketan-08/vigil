"""Jira ticket -> question in chat -> pause -> reply via the Slack webhook -> resume -> PR."""

import yaml
from fastapi.testclient import TestClient

from tests.conftest import SCENARIOS
from vigil.app import create_app
from vigil.evals import run_hidden_test
from vigil.integrations.notify import LogNotifier, MultiNotifier
from vigil.llm.mock import ScriptedLLM
from vigil.models import JobStatus, Task
from vigil.worker import process_job

ORDERS_OLD = "    shipping = Decimal(config.SHIPPING_FEE)\n"
ORDERS_NEW = ("    discounted = apply_coupon(subtotal, coupon)\n"
              "    free = discounted >= Decimal(config.FREE_SHIPPING_THRESHOLD)\n"
              "    shipping = Decimal(\"0\") if free else Decimal(config.SHIPPING_FEE)\n")


class SlackLikeNotifier(LogNotifier):
    name = "slack"

    def post(self, text, thread_ref=None, thread_key=None):
        super().post(text, thread_ref, thread_key)
        return thread_ref or "slack:C123:1700000000.000100"


def test_ticket_question_reply_resume_pr(make_ctx):
    scn = yaml.safe_load((SCENARIOS / "task-free-shipping" / "scenario.yaml").read_text())
    task = Task(**scn["issue"])

    def implement_after_answer(messages):
        assert "subtotal AFTER the coupon discount" in messages[-1]["content"]
        return [("edit_file", {"path": "app/config.py", "old_text": "SHIPPING_FEE = 49\n",
                               "new_text": "SHIPPING_FEE = 49\nFREE_SHIPPING_THRESHOLD = 999\n"}),
                ("edit_file", {"path": "app/orders.py", "old_text": ORDERS_OLD, "new_text": ORDERS_NEW})]

    llm = ScriptedLLM([
        [("search_code", {"pattern": "SHIPPING_FEE"})],
        [("ask_clarification", {"context": "Free shipping needs a threshold.",
                                "questions": ["Threshold amount? (default 999)",
                                              "Before or after coupon discount? (default after)"]})],
        implement_after_answer,
        [("run_tests", {})],
        [("submit_change", {"success": True, "summary": "Free shipping at >= 999 after discount.",
                            "test_added": False})],
    ])
    ctx = make_ctx(llm)
    slack = SlackLikeNotifier()
    ctx.notifier = MultiNotifier([slack])
    ctx.store.enqueue("task", task.dedupe_key, {"task": task.model_dump(mode="json")})

    job = process_job(ctx, ctx.store.claim_next())
    assert job.status == JobStatus.WAITING_FOR_INPUT
    assert any("Threshold amount?" in text for _, text in slack.messages)

    # A teammate replies in the Slack thread; the event webhook routes it to the waiting job.
    client = TestClient(create_app(ctx, start_workers=False))
    event = {"type": "event_callback", "event": {
        "type": "message", "channel": "C123", "thread_ts": "1700000000.000100", "user": "U_ASHA",
        "text": scn["clarification_answer"]}}
    assert client.post("/webhooks/slack/events", json=event).status_code == 200
    resumed = ctx.store.get(job.id)
    assert resumed.status == JobStatus.QUEUED and resumed.state["answer"]["author"] == "U_ASHA"

    job = process_job(ctx, ctx.store.claim_next())
    assert job.status == JobStatus.SUCCEEDED, job.result
    assert job.result["qa"][0]["author"] == "U_ASHA"
    assert "Clarifications" in job.result["fix"]["pr_body"]
    ws_root = ctx.settings.workspace_root / f"job-{job.id}"
    ok, out = run_hidden_test(ws_root, "demo/shop-service", SCENARIOS / "task-free-shipping" / "hidden_test.py")
    assert ok, out


def test_jira_comment_also_resumes(make_ctx):
    task = Task(key="SHOP-9", summary="Something vague", labels=["assigned-to-agent"])
    llm = ScriptedLLM([[("ask_clarification", {"context": "Vague.", "questions": ["What exactly?"]})]])
    ctx = make_ctx(llm)
    ctx.store.enqueue("task", task.dedupe_key, {"task": task.model_dump(mode="json")})
    job = process_job(ctx, ctx.store.claim_next())
    assert job.status == JobStatus.WAITING_FOR_INPUT
    client = TestClient(create_app(ctx, start_workers=False))
    comment = {"webhookEvent": "comment_created", "issue": {"key": "SHOP-9"},
               "comment": {"author": {"displayName": "Ravi"}, "body": "Add a /ping endpoint"}}
    r = client.post("/webhooks/jira?token=secret-token", json=comment)
    assert r.json() == {"job_id": job.id, "action": "resumed"}
    assert ctx.store.get(job.id).state["answer"] == {"author": "Ravi", "text": "Add a /ping endpoint"}
