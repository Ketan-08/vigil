"""End-to-end incident pipeline with a scripted model: webhook payload -> tools -> git -> tests -> PR."""

import json
import subprocess

from tests.conftest import SCENARIOS
from vigil.evals import run_hidden_test
from vigil.ingest.alerts import parse_goalert
from vigil.llm.mock import ScriptedLLM
from vigil.models import JobStatus
from vigil.worker import process_job

DIAGNOSIS = {
    "summary": "Product pages crash with ZeroDivisionError for products without reviews",
    "root_cause": "average_rating() in app/catalog.py divides by len(product.reviews); the guard for an empty "
                  "list was removed in commit 'perf: simplify average rating calculation'.",
    "category": "code_bug",
    "evidence": ["error_summary: ZeroDivisionError in app/catalog.py average_rating, version 1.4.3 only"],
    "suspected_files": ["demo/shop-service/app/catalog.py"],
    "confidence": 0.93,
    "fix_possible": True,
    "recommended_action": "Restore the empty-reviews guard",
}

FIX_EDIT = {
    "path": "app/catalog.py",
    "old_text": '    """Mean star rating rounded to one decimal."""\n',
    "new_text": '    """Mean star rating rounded to one decimal, or None when there are no reviews yet."""\n'
                '    if not product.reviews:\n        return None\n',
}

REGRESSION_TEST = '''from app.catalog import PRODUCTS, average_rating


def test_rating_without_reviews_is_none():
    assert average_rating(PRODUCTS[5]) is None
'''


def incident_from(scenario, catalog):
    return parse_goalert(json.loads((SCENARIOS / scenario / "alert.json").read_text()), catalog)[0]


def enqueue(ctx, incident):
    ctx.store.enqueue("incident", incident.dedupe_key, {"incident": incident.model_dump(mode="json")})
    return ctx.store.claim_next()


def test_alert_to_verified_fix(make_ctx, catalog):
    llm = ScriptedLLM([
        # investigator
        [("error_summary", {"since_minutes": 30}), ("recent_deploys", {})],
        [("read_file", {"path": "app/catalog.py"})],
        [("submit_diagnosis", DIAGNOSIS)],
        # fixer
        [("edit_file", FIX_EDIT)],
        [("write_file", {"path": "tests/test_rating_regression.py", "content": REGRESSION_TEST})],
        [("run_tests", {})],
        [("submit_fix", {"success": True, "summary": "Restore the empty-reviews guard.", "test_added": True})],
    ])
    ctx = make_ctx(llm, "rating-no-reviews")
    job = process_job(ctx, enqueue(ctx, incident_from("rating-no-reviews", catalog)))

    assert job.status == JobStatus.SUCCEEDED, job.result
    fix = job.result["fix"]
    assert fix["tests_passed"] and fix["branch"].startswith("vigil/fix-shopservicehigherrorrate")
    assert set(fix["files_changed"]) == {"demo/shop-service/app/catalog.py",
                                         "demo/shop-service/tests/test_rating_regression.py"}
    assert "Root cause" in fix["pr_body"] and "ZeroDivisionError" in fix["pr_body"]
    # the commit exists on the new branch, and the hidden test (never shown to the agent) passes
    ws_root = ctx.settings.workspace_root / f"job-{job.id}"
    log = subprocess.run(["git", "log", "-1", "--pretty=%s"], cwd=ws_root, capture_output=True, text=True).stdout
    assert log.startswith("fix(shop-service):")
    ok, out = run_hidden_test(ws_root, "demo/shop-service", SCENARIOS / "rating-no-reviews" / "hidden_test.py")
    assert ok, out
    # the investigator saw real recorded telemetry
    first_tool_result = next(m for m in llm.calls[1]["messages"] if m["role"] == "tool")
    assert "ZeroDivisionError" in first_tool_result["content"]


def test_low_confidence_hands_over_without_touching_code(make_ctx, catalog):
    llm = ScriptedLLM([[("submit_diagnosis", {**DIAGNOSIS, "confidence": 0.3})]])
    ctx = make_ctx(llm, "rating-no-reviews")
    job = process_job(ctx, enqueue(ctx, incident_from("rating-no-reviews", catalog)))
    assert job.status == JobStatus.NEEDS_HUMAN
    assert "below" in job.result["no_fix_reason"]
    assert "fix" not in job.result


def test_fixer_claim_is_verified_and_rejected_when_tests_fail(make_ctx, catalog):
    broken = {**FIX_EDIT, "new_text": FIX_EDIT["old_text"] + "    raise RuntimeError('oops')\n"}
    llm = ScriptedLLM([
        [("submit_diagnosis", DIAGNOSIS)],
        [("edit_file", broken)],
        [("submit_fix", {"success": True, "summary": "fixed (not really)", "test_added": False})],
        # second attempt after the pipeline's independent test run rejects the first
        lambda messages: [("edit_file", {"path": "app/catalog.py", "old_text": "    raise RuntimeError('oops')\n",
                                         "new_text": "    if not product.reviews:\n        return None\n"})]
        if "REJECTED" in messages[-1]["content"] else "unexpected",
        [("submit_fix", {"success": True, "summary": "Restore the guard.", "test_added": False})],
    ])
    ctx = make_ctx(llm, "rating-no-reviews")
    job = process_job(ctx, enqueue(ctx, incident_from("rating-no-reviews", catalog)))
    assert job.status == JobStatus.SUCCEEDED
    assert job.result["fix"]["attempts"] == 2


def test_unknown_service_needs_human(make_ctx, catalog):
    incident = incident_from("rating-no-reviews", catalog).model_copy(update={"service": "billing"})
    ctx = make_ctx(ScriptedLLM([]), "rating-no-reviews")
    job = process_job(ctx, enqueue(ctx, incident))
    assert job.status == JobStatus.NEEDS_HUMAN and "unknown service" in job.result["reason"]


def test_pipeline_crash_is_recorded(make_ctx, catalog):
    ctx = make_ctx(ScriptedLLM([]), "rating-no-reviews")  # runs out of steps immediately
    job = process_job(ctx, enqueue(ctx, incident_from("rating-no-reviews", catalog)))
    assert job.status == JobStatus.FAILED and "ran out of steps" in job.error
