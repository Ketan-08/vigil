# Vigil: an autonomous on-call engineer

[![ci](https://github.com/Ketan-08/vigil/actions/workflows/ci.yml/badge.svg)](https://github.com/Ketan-08/vigil/actions/workflows/ci.yml)

Vigil turns **production alerts** and **Jira tickets** into **investigated, tested pull requests**.

- **Alert → PR.** An alert fires in Grafana Alerting, Grafana IRM or GoAlert. Vigil reads the error logs (Loki),
  the metrics and the service's Grafana dashboard (Prometheus), lines the timing up with recent deploys and commits,
  finds the root cause in the code, writes a fix with a regression test, re-runs the test suite itself, and opens a
  **draft PR**. Then it posts the diagnosis to Slack or Google Chat.
- **Jira → PR.** Add the `assigned-to-agent` label to a story. Vigil reads the ticket, its comments and links,
  explores the code, and if the requirements are ambiguous it **asks the team in Slack / Google Chat and waits**.
  When someone replies in the thread, it resumes, implements the change with tests, opens a PR, and links it on the ticket.

Vigil never merges or deploys. Every change goes through a normal human code review.

<!-- Record with docs/DEMO.md and drop the GIF here: ![demo](docs/demo.gif) -->

## How it works

```mermaid
flowchart LR
    subgraph Sources
      GA[Grafana Alerting] --> W
      IRM[Grafana IRM] --> W
      GO[GoAlert] --> W
      JI[Jira label / comment] --> W
      SL[Slack / Google Chat replies] --> W
    end
    W[Webhook API<br/>validate · normalise · dedupe] -->|enqueue, 202 in ms| Q[(Durable job queue<br/>SQLite)]
    Q --> WK[Worker threads]
    WK --> INV[Investigator agent]
    INV -->|tools| T1[error_summary · search_logs<br/>dashboard_overview · get_metric<br/>recent_deploys · git_log · read_file]
    INV --> D{Diagnosis<br/>confident + fixable?}
    D -- no --> H[Hand over to humans<br/>with the diagnosis]
    D -- yes --> FX[Fixer agent<br/>edit · add test · run tests]
    FX --> V{Pipeline re-runs<br/>tests itself}
    V -- fail --> FX
    V -- pass --> PR[Branch · commit · draft PR]
    PR --> N[Slack / Google Chat / Jira]
```

Engineering decisions worth knowing (more in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)):

| Decision | Why |
|---|---|
| Webhooks only enqueue; workers do the slow work | Alerting tools get a 202 in milliseconds; a burst of alerts queues up instead of piling onto the LLM |
| Dedupe key `alert:{alertname}:{service}` while a job is active | Re-notifications, escalations and the *same* alert arriving via Grafana **and** GoAlert collapse into one investigation |
| SQLite queue with atomic claims and restart recovery | Durable with zero extra infrastructure; jobs left `running` by a crash are re-queued at startup |
| Structured telemetry tools instead of a raw query box | No LogQL/PromQL syntax for the model to get wrong, only allowed queries, and the same interface is served by live Grafana or recorded fixtures |
| **Agents propose, the pipeline verifies** | The fixer saying "tests pass" is not trusted: the pipeline re-runs the suite and sends failures back for another attempt |
| Sandboxed workspace | Paths can't escape the repo or touch `.git`; the only command allowed is the service's test command; the agent never commits or pushes |
| Secret redaction on every tool output | Logs and config go to an external LLM; tokens, keys and passwords are masked first |
| Provider-neutral, JSON-serialisable conversation | A job waiting for a human answer is stored in the DB and resumed later with the exact same context |
| The agent has metrics too | `/metrics` exposes jobs by outcome, duration, tool calls, tokens and PRs opened |

## Evaluation

The `evals/` suite runs Vigil end to end against **6 production incidents** and **3 Jira tickets** on a demo
e-commerce service and scores it objectively:

- **Incidents:** each scenario commits a real bug (null coupon, division by zero, missing optional field,
  thousands-separator parsing, a too-low payment timeout, a cache without eviction). The telemetry the agent sees
  was **recorded from actually running the buggy service under load**, and the alert payload is in the real format of
  the tool it comes from. The scores: did it name the right file, the right category, and **does a hidden regression
  test the agent never saw pass after its fix?**
- **Tickets:** two clear stories, plus one deliberately vague one where the right move is to ask first. The scores:
  do the hidden acceptance tests pass, and did it ask questions only when needed?

```bash
vigil eval                      # writes evals/results/latest.md
```

<!-- Paste evals/results/latest.md here after your run. -->

| Metric | Result |
|---|---|
| Incidents: correct root-cause file | _run `vigil eval`_ |
| Incidents: fix passes hidden test | _run `vigil eval`_ |
| Jira tasks: pass hidden acceptance tests | _run `vigil eval`_ |
| Jira tasks: asked questions only when needed | _run `vigil eval`_ |
| Median time / mean cost per scenario | _run `vigil eval`_ |

## Quick start

```bash
git clone https://github.com/Ketan-08/vigil && cd vigil
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest                                   # 38 tests, no network or API key needed
cp .env.example .env                     # add VIGIL_ANTHROPIC_API_KEY (or an OpenAI-compatible endpoint)
```

**Run one recorded incident with a real model** (dry run, nothing is pushed). The command creates a throwaway repo
containing the bug and points Vigil at it:

```bash
vigil eval --only rating-no-reviews
```

**Full local demo:** shop-service, live traffic, Prometheus, Loki, Grafana, optionally GoAlert, and Vigil in Docker.
Break the service and watch a real alert become a real PR. See [docs/DEMO.md](docs/DEMO.md).

```bash
scripts/demo.sh init-repo <you>/vigil-demo-shop
docker compose up -d --build
scripts/demo.sh break rating-no-reviews
```

**Connect your own tools** (Grafana / IRM / GoAlert / Jira / Slack / Google Chat / GitHub): [docs/SETUP.md](docs/SETUP.md).

## Webhook endpoints

| Endpoint | Sender |
|---|---|
| `POST /webhooks/grafana` | Grafana Alerting contact point (token or HMAC signature) |
| `POST /webhooks/grafana-irm` | Grafana IRM outgoing webhook (the successor to Grafana OnCall) |
| `POST /webhooks/goalert` | GoAlert webhook contact method |
| `POST /webhooks/jira` | Jira Cloud webhook: label added, comment created |
| `POST /webhooks/slack/events` | Slack Events API: thread replies to Vigil's questions |
| `POST /webhooks/gchat/events` | Google Chat app: thread replies |
| `POST /incidents` | Manual trigger |
| `GET /` · `GET /jobs` · `GET /jobs/{id}` · `GET /metrics` | Dashboard, job API, Prometheus metrics |

## Project layout

```
src/vigil/
  app.py               webhook API + job dashboard
  worker.py            worker threads
  store.py             durable job queue (dedupe, atomic claim, crash recovery, chat threads)
  ingest/              Grafana, Grafana IRM, GoAlert, Jira payload parsers
  agent/               agent loop, prompts, investigator / fixer / task agents
  tools/               telemetry tools (Grafana + fixture backends), sandboxed code tools
  llm/                 Claude and OpenAI-compatible adapters, scripted model for tests
  pipeline/            incident and Jira pipelines (incl. pause / resume)
  integrations/        GitHub PRs, Jira comments, Slack and Google Chat
  evals.py             evaluation harness
demo/shop-service/     the demo e-commerce service Vigil fixes
demo/stack/            Prometheus, Loki, Alloy, Grafana provisioning (datasources, dashboard, alert rules)
evals/scenarios/       incidents (bug patch, recorded telemetry, real alert payload, hidden test) and tickets
scripts/               fixture recorder, demo driver
```

## Limitations

- Single-process queue: fine for one team's alert volume. For multiple replicas, swap `store.py` for Postgres
  (`SELECT ... FOR UPDATE SKIP LOCKED`) or a broker.
- Vigil reasons over what the tools expose. Problems invisible in logs, metrics and the repo
  (a cloud-provider outage, a bad DNS record) end in a hand-off with a diagnosis, not a PR.
- Tests are the safety net, so a repo with weak tests gets weaker guarantees. That's one reason every PR is a draft.

## License

MIT
