# Architecture

## Components

| Component | File | Responsibility |
|---|---|---|
| Webhook API | `app.py` | Authenticate, normalise, dedupe, enqueue. Never does slow work. |
| Ingest | `ingest/alerts.py`, `ingest/jira.py` | Turn each tool's payload into an `Incident` or a `Task` |
| Job store | `store.py` | Durable queue on SQLite: dedupe, atomic claim, restart recovery, events, chat threads |
| Workers | `worker.py` | Threads that claim jobs and run the matching pipeline |
| Pipelines | `pipeline/incident.py`, `pipeline/task.py` | Orchestrate agents, verify, branch/commit/push, PR, notify |
| Agents | `agent/agents.py`, `agent/loop.py`, `agent/prompts.py` | Investigator, fixer and task agent on a shared, budgeted tool loop |
| Tools | `tools/telemetry.py`, `tools/code.py` | What agents can see and do: telemetry and a sandboxed git workspace |
| LLM adapters | `llm/` | Claude, OpenAI-compatible, scripted (tests). One neutral message format |
| Integrations | `integrations/` | GitHub PRs, Jira, Slack, Google Chat |

## Incident flow

```mermaid
sequenceDiagram
    participant G as Grafana / IRM / GoAlert
    participant A as Webhook API
    participant S as Job store
    participant W as Worker
    participant I as Investigator
    participant F as Fixer
    participant GH as GitHub
    participant C as Slack / GChat

    G->>A: POST /webhooks/... (alert)
    A->>S: enqueue(dedupe_key) - or attach to the active job
    A-->>G: 202 Accepted
    W->>S: claim_next() (atomic)
    W->>C: "Investigating..."
    W->>I: alert brief
    loop up to 25 steps
        I->>I: error_summary / dashboard_overview / recent_deploys / git_log / read_file
    end
    I-->>W: submit_diagnosis (root cause, evidence, files, confidence)
    alt low confidence, not fixable, or infrastructure
        W->>C: diagnosis + "handing over"
    else fixable
        W->>F: alert + diagnosis
        loop until the tests pass (max attempts)
            F->>F: read / edit / add regression test / run_tests
            F-->>W: submit_fix
            W->>W: re-run the test suite independently
        end
        W->>GH: push branch, open draft PR (diagnosis, evidence, test output)
        W->>C: PR link
    end
```

## Jira flow with pause and resume

```mermaid
sequenceDiagram
    participant J as Jira
    participant A as Webhook API
    participant S as Job store
    participant W as Worker
    participant T as Task agent
    participant C as Slack / GChat

    J->>A: issue_updated (label "assigned-to-agent" added)
    A->>J: GET full issue (comments, links)
    A->>S: enqueue task job
    W->>T: ticket brief
    T-->>W: ask_clarification(questions with proposed defaults)
    W->>C: questions in a thread (and a Jira comment)
    W->>S: save conversation + diff, status = waiting_for_input
    Note over W: worker thread is free again
    C->>A: thread reply (Slack event / Chat app event / Jira comment)
    A->>S: store answer, status = queued
    W->>T: saved conversation + answer as the tool result
    T-->>W: submit_change
    W->>W: re-run tests, branch, commit, push, PR
    W->>J: comment with PR link
```

## Data model

`jobs(id, kind, status, dedupe_key, payload, state, result, error, thread_ref, attempts, created_at, updated_at)`

- `payload` - the normalised Incident or Task.
- `state` - resumable state: the saved conversation, pending tool call id, chat threads, saved diff, Q&A, usage.
- `result` - diagnosis, fix outcome (branch, diff, test output, PR URL), usage and cost, a trimmed transcript.

`job_events(job_id, kind, message)` is the per-job timeline (every tool call, diagnosis, verification, PR).
`job_threads(job_id, thread_ref)` maps chat threads to jobs so replies can be routed.

Statuses: `queued → running → (waiting_for_input → queued → running)* → succeeded | needs_human | failed | skipped`.

## Failure handling

| Failure | Behaviour |
|---|---|
| Duplicate notifications / alert storm | Attached to the active job (event logged), no new work |
| Alert resolves before work starts | Queued job is marked `skipped` |
| Process crash mid-job | On startup, `running` jobs go back to `queued` |
| Tool error or bad tool arguments | Returned to the model as text so it can correct itself |
| Model answers in prose / loops | Nudged twice, then stops; step budget caps every phase |
| Fixer claims success but tests fail | Pipeline's own test run rejects it; up to `max_fix_attempts` |
| Low confidence / infra cause | No code change; diagnosis posted for humans |
| Chat or Jira API down | Logged; the job still completes |
| Unhandled exception | Job `failed`, traceback in events, failure posted to chat |

## Security

- Webhooks: shared token (`?token=`), HMAC-SHA256 for Grafana and Jira, Slack signing secret with replay
  protection, Google-signed JWTs for Chat apps.
- Least privilege: Grafana viewer token; a GitHub token scoped to Contents + Pull requests on the target repos.
- Workspace sandbox: path resolution confined to the repo, `.git` blocked, only the configured test command runs,
  `VIGIL_*` env vars are stripped from the test process.
- Redaction of credentials in all tool output before it reaches the model.
- No merges, no deploys, draft PRs by default.

## Scaling notes

- More throughput: raise `VIGIL_WORKER_THREADS`. Jobs are I/O bound (LLM calls, git, tests).
- Multiple replicas: move the queue to Postgres (`FOR UPDATE SKIP LOCKED`) and keep workspaces on local disk per
  replica. Resumed tasks re-clone and re-apply the saved diff if their workspace is gone.
- Cost control: step budgets per phase, truncated tool output, a confidence gate before the (more expensive) fix
  phase, and per-job token and cost reporting.
