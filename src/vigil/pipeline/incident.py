"""Alert -> investigation -> verified fix -> draft PR -> chat summary."""

from __future__ import annotations

import logging
import time
from typing import Any

from vigil.agent.agents import fix, investigate
from vigil.metrics import PRS_OPENED
from vigil.models import Diagnosis, FixOutcome, Incident, Job, JobStatus, Usage
from vigil.pipeline.context import PipelineContext, keep_tail, publish_branch, short_cost, slugify

log = logging.getLogger(__name__)

FIXABLE = {"code_bug", "config"}


def render_pr_body(incident: Incident, diagnosis: Diagnosis, outcome: FixOutcome, summary: str, notes: str,
                   job_id: int, usage: Usage, ctx: PipelineContext) -> str:
    evidence = "\n".join(f"- {e}" for e in diagnosis.evidence) or "- (none recorded)"
    files = "\n".join(f"- `{f}`" for f in outcome.files_changed)
    return f"""## Alert
**{incident.title}** ({incident.source}, severity {incident.severity or 'n/a'})
{incident.url or ''}

## Diagnosis
{diagnosis.summary}

**Root cause:** {diagnosis.root_cause}

**Confidence:** {diagnosis.confidence:.0%} · **Category:** {diagnosis.category}

### Evidence
{evidence}

## Fix
{summary}

### Files changed
{files}

### Tests
Full suite re-run by Vigil after the change: **{'passed' if outcome.tests_passed else 'failed'}**
<details><summary>Test output (tail)</summary>

```
{keep_tail(outcome.test_output, 25)}
```
</details>

{('**Reviewer notes:** ' + notes) if notes else ''}

---
Opened automatically by Vigil (job #{job_id}) · {short_cost(usage, ctx.settings)}.
Please review before merging; Vigil never merges or deploys on its own.
"""


def run_incident(ctx: PipelineContext, job: Job) -> tuple[JobStatus, dict[str, Any]]:
    started = time.time()
    incident = Incident.model_validate(job.payload["incident"])
    threads: dict[str, str] = dict(job.state.get("threads", {}))
    thread_key = f"vigil-job-{job.id}"

    def say(text: str) -> None:
        nonlocal threads
        threads = ctx.notifier.post_all(text, threads, thread_key)
        ctx.store.add_threads(job.id, list(threads.values()))

    def event(kind: str, msg: str) -> None:
        ctx.store.add_event(job.id, kind, msg)

    service = ctx.catalog.get(incident.service)
    if service is None:
        say(f":warning: Alert *{incident.title}* is for service `{incident.service}`, which is not in the "
            "service catalog. Handing over to a human.")
        return JobStatus.NEEDS_HUMAN, {"reason": f"unknown service {incident.service!r}"}

    say(f":mag: Vigil is investigating *{incident.title}* on `{service.name}` (job #{job.id}).")
    ws = ctx.workspace(service, job.id, False)
    telemetry = ctx.telemetry(service)
    usage = Usage()

    diagnosis, inv = investigate(ctx.llm, ctx.settings, incident, telemetry, ws, lambda m: event("investigate", m))
    usage.add(inv.usage)
    result: dict[str, Any] = {"incident": incident.model_dump(mode="json"), "investigation_steps": inv.steps,
                              "investigation_stop": inv.stop_reason, "transcript": inv.transcript[-40:]}
    if diagnosis is None:
        say(f":grey_question: Vigil could not reach a diagnosis ({inv.stop_reason}). Please take a look.")
        result.update(usage=usage.model_dump(), duration_s=round(time.time() - started, 1))
        return JobStatus.NEEDS_HUMAN, result

    result["diagnosis"] = diagnosis.model_dump()
    event("diagnosis", f"{diagnosis.category} ({diagnosis.confidence:.0%}): {diagnosis.root_cause}")
    diag_text = (f"*Diagnosis* ({diagnosis.confidence:.0%} confidence): {diagnosis.summary}\n"
                 f"*Root cause:* {diagnosis.root_cause}\n"
                 + "\n".join(f"• {e}" for e in diagnosis.evidence[:5]))

    reason = None
    if not diagnosis.fix_possible:
        reason = "the diagnosis says this cannot be fixed with a code change in this repository"
    elif diagnosis.category not in FIXABLE:
        reason = f"the root cause is categorised as {diagnosis.category}"
    elif diagnosis.confidence < ctx.settings.min_confidence_to_fix:
        reason = (f"confidence {diagnosis.confidence:.0%} is below the "
                  f"{ctx.settings.min_confidence_to_fix:.0%} threshold for an automatic fix")
    if reason:
        say(diag_text + f"\n\nNo automatic fix: {reason}. {diagnosis.recommended_action}")
        result.update(usage=usage.model_dump(), duration_s=round(time.time() - started, 1), no_fix_reason=reason)
        return JobStatus.NEEDS_HUMAN, result

    say(diag_text + "\n\n:hammer_and_wrench: Working on a fix...")
    submission, fx, passed, test_output, attempts = fix(ctx.llm, ctx.settings, incident, diagnosis, ws,
                                                        lambda m: event("fix", m))
    usage.add(fx.usage)
    outcome = FixOutcome(success=False, attempts=attempts, test_output=keep_tail(test_output, 80),
                         tests_passed=passed, summary=submission.summary if submission else "")
    if not (submission and submission.success and passed):
        why = ("the fixer gave up: " + submission.summary) if submission and not submission.success else \
              ("the test suite still fails" if submission else f"no fix was submitted ({fx.stop_reason})")
        say(f":x: Could not produce a verified fix ({why}). The diagnosis above should help whoever picks this up.")
        result.update(fix=outcome.model_dump(), usage=usage.model_dump(), duration_s=round(time.time() - started, 1))
        return JobStatus.NEEDS_HUMAN, result

    outcome.files_changed = ws.changed_files()
    outcome.diff = ws.diff()
    outcome.success = True
    outcome.branch = f"vigil/fix-{slugify(incident.labels.get('alertname', incident.title), 30)}-{job.id}"
    title = f"fix({service.name}): {diagnosis.summary[:80]}"
    publish_branch(ctx, ws, outcome.branch, f"{title}\n\n{submission.summary}\n\nAlert: {incident.title}")
    outcome.pr_body = render_pr_body(incident, diagnosis, outcome, submission.summary, submission.notes, job.id,
                                     usage, ctx)
    if not ctx.settings.dry_run and ctx.github:
        outcome.pr_url = ctx.github.open_pull_request(service.repo, outcome.branch, service.default_branch, title,
                                                      outcome.pr_body, draft=ctx.settings.pr_draft,
                                                      labels=["vigil", "incident"])
        PRS_OPENED.labels("incident").inc()
    event("pr", outcome.pr_url or f"dry run: branch {outcome.branch} committed locally")
    say(":white_check_mark: Fix ready, tests pass. "
        + (f"Draft PR: {outcome.pr_url}" if outcome.pr_url else f"(dry run: branch `{outcome.branch}` not pushed)")
        + f"\n{submission.summary}")
    result.update(fix=outcome.model_dump(), usage=usage.model_dump(), duration_s=round(time.time() - started, 1),
                  cost_usd=usage.cost_usd(ctx.settings.price_input_per_mtok, ctx.settings.price_output_per_mtok))
    return JobStatus.SUCCEEDED, result
