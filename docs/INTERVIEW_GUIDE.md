# Interview guide: talking about Vigil

## The 30-second pitch

> "Vigil is an AI on-call engineer. When an alert fires in Grafana or GoAlert, it pulls the error logs, metrics and
> the service dashboard, lines them up with recent deploys and commits, finds the root cause in the code, writes a
> fix with a regression test, re-runs the test suite itself, and opens a draft PR. It also picks up Jira tickets
> labelled for it, and when a ticket is ambiguous it asks the team in Slack and waits for the answer. I evaluated it
> on recorded incidents with hidden tests: it found the right root cause in X of 6 and produced a fix passing the
> hidden test in Y of 6, at about $Z per incident."

Fill X, Y and Z from `evals/results/latest.md` after you run `vigil eval`. Quote only numbers you have run yourself.

## The 2-minute walkthrough (draw this)

1. **Ingest:** webhooks from Grafana, IRM, GoAlert and Jira. The handler only authenticates, normalises into an
   `Incident`/`Task`, dedupes and enqueues, then returns 202 in milliseconds.
2. **Queue:** SQLite job table. Dedupe on `alert:{alertname}:{service}` while a job is active. Atomic claim inside
   a write transaction. Jobs left `running` by a crash are re-queued at startup.
3. **Investigator agent:** a tool-calling loop with structured telemetry tools (error_summary, dashboard_overview,
   get_metric, recent_deploys) and read-only code tools (git_log, git_show, read_file). It ends with a typed
   diagnosis: root cause, evidence, files, confidence, category.
4. **Gate:** fix only if the cause is a code or config bug and confidence ≥ 0.6. Otherwise hand over with the diagnosis.
5. **Fixer agent:** edits, adds a regression test, runs the tests, submits. **The pipeline re-runs the tests itself.**
   On failure the output goes back to the agent for another attempt.
6. **Publish:** branch, commit, push, draft PR with diagnosis, evidence and test output. Notify chat.
7. **Jira path:** same tools plus `ask_clarification`. The conversation is serialised to the DB, the job waits, and
   a chat reply re-queues it with the answer appended.

## Where things live (know these files)

- `store.py`: dedupe, `claim_next` (BEGIN IMMEDIATE), `requeue_stuck`, thread mapping.
- `agent/loop.py`: the loop, step budget, nudges, terminal-tool validation.
- `agent/agents.py`: the `fix()` verify-and-retry loop; `run_task()` resume.
- `pipeline/task.py`: pause and resume, restoring the workspace from the saved diff.
- `tools/telemetry.py`: why the tools are structured; the Grafana and fixture backends.
- `tools/code.py`: sandbox rules.
- `ingest/alerts.py`: the three payload formats and the dedupe key.
- `evals.py`: how scenarios are built and scored.

## Deep-dive questions and good answers

**Why not do the work inside the webhook handler?**
Alerting tools time out and retry, often after about 10 seconds, and an investigation takes minutes. Retries would create
duplicate work. Enqueue-and-return also absorbs bursts: 50 alerts in a storm become queued jobs and get deduped,
instead of 50 parallel LLM sessions.

**How does dedupe work, and what are the edge cases?**
The key is alertname + service, checked only against *active* jobs. Grafana re-notifying, IRM escalating, or the
same alert arriving through Grafana *and* GoAlert all attach to one job. After the job finishes, a new firing makes
a new job, which is correct because it may be a new occurrence. Edge case: two different problems with the same
alertname on the same service merge. The trade-off favours fewer duplicate PRs. A finer key (fingerprint) is one line.
If the alert resolves while still queued, the job is skipped. If it resolves mid-run, the run finishes. Cancelling
mid-run is a possible next step.

**Why SQLite? How would you scale it?**
One process, a few jobs per hour, minutes per job: SQLite gives durability with no extra infrastructure. The
interface is narrow (enqueue, claim, update). For multiple replicas: Postgres with
`SELECT ... FOR UPDATE SKIP LOCKED` for claims, the same dedupe query, and workspaces per replica. Paused tasks
already survive losing their workspace because the diff is saved in state.

**How do you stop it from doing damage?**
Layers, none of which rely on the prompt alone:
- the sandbox resolves paths inside the repo only, blocks `.git`, and the only command it can run is the
  configured test command, with a timeout and with secrets stripped from its environment;
- the agent can't commit or push; the pipeline does that after verifying;
- PRs are drafts; there are no merges and no deploys;
- tokens are least-privilege, with a viewer-only Grafana token;
- every tool output is redacted before it goes to the LLM.

**How do you prevent a hallucinated root cause?**
The prompt requires evidence from tool output and that suspected files were actually read. The diagnosis schema
forces calibrated confidence, and a gate stops low-confidence fixes. Fixes must pass the full suite, re-run
independently. Humans review the PR. The evals check that the named file is actually where the bug is, and that
a hidden test passes.

**Why structured tools instead of letting the model write LogQL/PromQL?**
Reliability (no syntax errors), safety (only catalogued queries), token efficiency (`error_summary` groups
thousands of lines into a few exception groups with counts, first/last seen, routes, versions and one traceback),
and testability (the same interface runs on live Grafana or recorded fixtures). Raw read-only queries are still
available as an escape hatch in Grafana mode.

**Large logs vs the context window?**
Aggregation first (error_summary), traceback tails only, output truncation with head and tail kept, limits on
every tool, and step budgets per phase.

**How does pause/resume work?**
The conversation uses a provider-neutral JSON format. On `ask_clarification`, the pipeline saves the messages, the
pending tool call id, chat thread ids and the current diff, then marks the job `waiting_for_input`, which frees
the worker. A Slack/Chat/Jira reply is matched to the job through its thread, stored as the answer, and the job is
re-queued. On resume, the answer is appended as the *result of that tool call*, so the model continues naturally.
There are at most 2 rounds of questions, then it proceeds with its proposed defaults.

**Why do agents propose and the pipeline verify?**
Models sometimes say "all tests pass" when they don't, or stop early. Independent verification turns a claim into
a fact, and the failure output becomes the input for the retry.

**How did you evaluate it?**
6 incidents and 3 tickets on a demo service. For incidents, I committed a real bug and ran the buggy service under
load to *record* real logs and metrics. The alert payload is in each tool's real format. Scored on root-cause file,
category, and a hidden regression test the agent never sees. For tickets: hidden acceptance tests, plus whether it
asked questions only on the ambiguous ticket. Limitations: one service, synthetic bugs, small N. I'd grow it from
real postmortems.

**What does it cost, and how would you reduce it?**
Quote the eval's mean cost per scenario. To reduce it: a cheaper model for the investigation phase, prompt caching
of the system prompt and tool schemas, tighter step budgets, and reusing past diagnoses for repeat alerts.

**Flaky tests?**
Today a flaky failure means a rejected fix and a retry, at worst a hand-off. Next step: rerun failing tests once
before rejecting, and mark tests that fail on the untouched baseline as pre-existing.

**Why build this when Datadog Bits AI / incident.io exist?**
To understand the internals: tool design, verification, safe autonomy, evaluation. It works with an open-source
stack (Grafana, Loki, Prometheus, GoAlert), and its main difference is that every proposed fix is verified
independently before a PR is opened.

**What would you add next?**
A queue on Postgres; running tests in an isolated container; memory of past incidents (search over earlier
diagnoses and postmortems); posting notes back to the IRM alert group; cancelling on resolve; suggesting a rollback
when the cause is a recent deploy.

**Hardest part?**
Pick what you actually found hardest. Strong candidates:
- making telemetry realistic (recorded from real runs instead of hand-written);
- the message-ordering rules for tool results with parallel tool calls in the Anthropic API;
- making pause/resume survive a lost workspace (saved diff plus re-clone).

## Resume bullets

**Vigil: Autonomous On-Call Engineer** | Python, FastAPI, LLM agents (Claude), Grafana, Loki, Prometheus, GitHub API, Docker

- Built an AI on-call agent that takes alerts from Grafana Alerting, Grafana IRM and GoAlert, investigates logs,
  metrics, dashboards and recent deploys, and opens a draft PR with a tested fix. It found the correct root cause
  in **X/6** recorded incidents, and its fix passed hidden regression tests in **Y/6**, at ~**$Z** per incident.
- Extended it to Jira: tickets labelled `assigned-to-agent` are implemented end to end. On ambiguous requirements
  the agent asks clarifying questions in Slack or Google Chat, persists its state, and resumes on reply.
- Engineered for safe autonomy: a deduplicated durable job queue with crash recovery, a sandboxed workspace,
  independent test verification before any commit, secret redaction and signed webhooks. Covered by 38 automated
  tests and an evaluation harness.

## Before the interview

- Run `pytest` and `vigil eval` yourself, and read one full job transcript (`GET /jobs/{id}`).
- Make one change of your own (a new tool, a new scenario, or the flaky-test rerun) so you can talk about modifying it.
- Be ready to whiteboard the two sequence diagrams in `ARCHITECTURE.md` from memory.
- If you are asked how you built it, be straightforward that you used AI coding tools. That's normal now.
  What interviewers check is whether you understand and can defend every design decision.
