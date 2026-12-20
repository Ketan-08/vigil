"""Jira ticket -> (clarifying questions in chat, pause, resume) -> verified change -> PR -> Jira comment.

Pausing is the interesting part. When the agent calls ask_clarification, the whole conversation is saved
in the job's state and the job moves to waiting_for_input; the worker thread is freed. A reply in the
chat thread (or a Jira comment) stores the answer and re-queues the job. The next run reloads the
conversation, appends the answer as the result of the ask_clarification call, and the agent carries on
exactly where it stopped. The git workspace stays on disk; if it is gone, it is re-cloned and the saved
diff is re-applied.
"""

from __future__ import annotations

import time
from typing import Any

from vigil.agent.agents import SubmitChange, run_task
from vigil.metrics import PRS_OPENED
from vigil.models import FixOutcome, Job, JobStatus, Task, Usage
from vigil.pipeline.context import PipelineContext, keep_tail, publish_branch, short_cost, slugify

MAX_QUESTION_ROUNDS = 2


def render_task_pr(task: Task, sub: SubmitChange, outcome: FixOutcome, qa: list[dict[str, str]], job_id: int,
                   usage: Usage, ctx: PipelineContext) -> str:
    qa_text = "\n".join(f"- **Q:** {x['question']}\n  **A ({x['author']}):** {x['answer']}" for x in qa)
    files = "\n".join(f"- `{f}`" for f in outcome.files_changed)
    return f"""## Ticket
[{task.key}]({task.url or '#'}): {task.summary}

## Change
{sub.summary}

{('## Clarifications' + chr(10) + qa_text) if qa else ''}

### Files changed
{files}

### Tests
Full suite re-run by Vigil: **{'passed' if outcome.tests_passed else 'failed'}** · regression/feature tests added: {'yes' if sub.test_added else 'no'}

{('**Reviewer notes:** ' + sub.notes) if sub.notes else ''}

---
Opened automatically by Vigil (job #{job_id}) · {short_cost(usage, ctx.settings)}. Please review before merging.
"""


def run_task_job(ctx: PipelineContext, job: Job) -> tuple[JobStatus, dict[str, Any]]:
    started = time.time()
    task = Task.model_validate(job.payload["task"])
    state = dict(job.state)
    threads: dict[str, str] = dict(state.get("threads", {}))
    thread_key = f"vigil-{task.key}"
    usage = Usage.model_validate(state.get("usage", {}))
    qa: list[dict[str, str]] = list(state.get("qa", []))

    def say(text: str) -> None:
        nonlocal threads
        threads = ctx.notifier.post_all(text, threads, thread_key)
        ctx.store.add_threads(job.id, list(threads.values()))

    def jira_comment(text: str) -> None:
        if ctx.jira:
            try:
                ctx.jira.comment(task.key, text)
            except Exception as exc:
                ctx.store.add_event(job.id, "warning", f"Jira comment failed: {exc}")

    service = ctx.catalog.for_jira(task.components, task.labels)
    if service is None:
        jira_comment("Vigil could not tell which service this ticket belongs to. Add a label like "
                     "'service:<name>' and re-apply the trigger label.")
        return JobStatus.NEEDS_HUMAN, {"reason": "no service mapping for ticket"}

    resuming = bool(state.get("messages"))
    ws = ctx.workspace(service, job.id, resuming)
    if resuming and state.get("diff") and not ws.changed_files():
        patch = ws.root / ".vigil-resume.patch"
        patch.write_text(state["diff"])
        ws.git("apply", str(patch.name))
        patch.unlink()

    if resuming:
        messages = state["messages"]
        answer = state.pop("answer", None)
        if answer is None:
            return JobStatus.WAITING_FOR_INPUT, {"note": "still waiting for an answer"}
        rounds = state.get("question_rounds", 1)
        extra = ("" if rounds < MAX_QUESTION_ROUNDS else
                 "\n\n(No more questions can be asked. Proceed with your proposed defaults for anything still open.)")
        messages.append({"role": "tool", "tool_call_id": state["pending_call_id"], "name": "ask_clarification",
                         "content": f"Answer from {answer['author']}:\n{answer['text']}{extra}"})
        if qa and not qa[-1].get("answer"):
            qa[-1].update(answer=answer["text"], author=answer["author"])
    else:
        messages = None
        say(f":robot_face: Vigil picked up *{task.key}*: {task.summary} (job #{job.id}).")
        jira_comment(f"Vigil picked this up (job #{job.id}). Updates will appear here and in chat.")

    attempts = 0
    while True:
        result = run_task(ctx.llm, ctx.settings, task, ws, messages, lambda m: ctx.store.add_event(job.id, "task", m))
        usage.add(result.usage)
        messages = result.messages

        if result.terminal_tool == "ask_clarification":
            ask = result.terminal_args
            rounds = state.get("question_rounds", 0) + 1
            questions = "\n".join(f"{i}. {q}" for i, q in enumerate(ask.questions, 1))
            say(f":question: Question about *{task.key}*: {ask.context}\n{questions}\n\n_Reply in this thread to answer._")
            jira_comment(f"Vigil has a question before implementing this:\n{ask.context}\n{questions}\n"
                         "Reply in the chat thread or in a comment here.")
            qa.append({"question": " / ".join(ask.questions), "answer": "", "author": ""})
            state.update(messages=messages, pending_call_id=result.terminal_call_id, threads=threads,
                         question_rounds=rounds, diff=ws.diff(), usage=usage.model_dump(), qa=qa)
            ctx.store.update(job.id, state=state)
            return JobStatus.WAITING_FOR_INPUT, {"questions": ask.questions, "usage": usage.model_dump()}

        if result.terminal_tool != "submit_change" or not result.terminal_args.success:
            why = result.terminal_args.summary if result.terminal_tool == "submit_change" else result.stop_reason
            say(f":x: Vigil could not complete *{task.key}*: {why}")
            jira_comment(f"Vigil could not complete this automatically: {why}")
            return JobStatus.NEEDS_HUMAN, {"reason": why, "usage": usage.model_dump()}

        sub: SubmitChange = result.terminal_args
        attempts += 1
        passed, output = ws.run_tests() if ws.changed_files() else (False, "no changes were made")
        if passed:
            break
        if attempts >= ctx.settings.max_fix_attempts:
            say(f":x: Vigil's change for *{task.key}* does not pass the test suite; handing over.")
            return JobStatus.NEEDS_HUMAN, {"reason": "tests fail", "test_output": keep_tail(output),
                                           "usage": usage.model_dump()}
        messages.append({"role": "tool", "tool_call_id": result.terminal_call_id, "name": "submit_change",
                         "content": "REJECTED: the test suite fails when run independently:\n" + keep_tail(output, 60)})

    outcome = FixOutcome(success=True, summary=sub.summary, files_changed=ws.changed_files(), diff=ws.diff(),
                         test_output=keep_tail(output, 80), tests_passed=True, attempts=attempts)
    outcome.branch = f"vigil/{task.key.lower()}-{slugify(task.summary, 30)}"
    title = f"{task.key}: {task.summary[:80]}"
    publish_branch(ctx, ws, outcome.branch, f"{title}\n\n{sub.summary}")
    outcome.pr_body = render_task_pr(task, sub, outcome, qa, job.id, usage, ctx)
    if not ctx.settings.dry_run and ctx.github:
        outcome.pr_url = ctx.github.open_pull_request(service.repo, outcome.branch, service.default_branch, title,
                                                      outcome.pr_body, draft=ctx.settings.pr_draft,
                                                      labels=["vigil", "jira"])
        PRS_OPENED.labels("task").inc()
    link = outcome.pr_url or f"(dry run: branch {outcome.branch} not pushed)"
    say(f":white_check_mark: *{task.key}* implemented, tests pass. PR: {link}")
    jira_comment(f"Vigil opened a pull request: {link}\n\n{sub.summary}")
    return JobStatus.SUCCEEDED, {"fix": outcome.model_dump(), "qa": qa, "usage": usage.model_dump(),
                                 "duration_s": round(time.time() - started, 1),
                                 "cost_usd": usage.cost_usd(ctx.settings.price_input_per_mtok,
                                                            ctx.settings.price_output_per_mtok)}
