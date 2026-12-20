# Connecting your tools

Set everything in `.env` (see `.env.example`). Only the LLM key is required; each integration is optional.
Vigil must be reachable from the tools that call it (a public URL, or a tunnel such as `ngrok http 8000` for testing).
Below, `https://vigil.example.com` stands for that URL and `TOKEN` for `VIGIL_WEBHOOK_TOKEN`.

## 1. Service catalog

Edit `config/services.yaml`: for each service, set the GitHub `repo`, the `path` of the service inside it, the
`test_command`, the Loki selector, named PromQL queries and the Grafana dashboard UID. Alerts are matched to a
service through their `service` label (or an `aliases` entry).

## 2. GitHub

Create a fine-grained personal access token (or a GitHub App) with **Contents: read/write** and **Pull requests:
read/write** on the target repos → `VIGIL_GITHUB_TOKEN`. A dedicated bot account makes it obvious which PRs came
from Vigil.

## 3. Grafana (telemetry)

Create a service account with the **Viewer** role and a token → `VIGIL_GRAFANA_URL`, `VIGIL_GRAFANA_TOKEN`.
Set `VIGIL_LOKI_DATASOURCE_UID` / `VIGIL_PROMETHEUS_DATASOURCE_UID` to your datasource UIDs.
Optional: post deploy annotations tagged `deploy` and `<service>` from CI. Vigil uses them to line errors up with releases.

## 4. Alert sources (pick any)

**Grafana Alerting:** *Alerting → Contact points → Add → Webhook*, URL
`https://vigil.example.com/webhooks/grafana?token=TOKEN`. Or enable HMAC signing and set
`VIGIL_GRAFANA_HMAC_SECRET`. Route the relevant alerts to this contact point in your notification policy.
Make sure alert rules carry a `service` label.

**Grafana IRM** (the successor to Grafana OnCall): *IRM → Integrations → Outgoing webhooks → New*, trigger
*Alert group created* (add *Resolved* too, so alerts that clear before Vigil starts are skipped), URL
`https://vigil.example.com/webhooks/grafana-irm?token=TOKEN`, and forward the whole payload.

**GoAlert:** in *Admin → Config*, enable webhooks. Then go to *Profile → Contact methods → Add → Webhook* and use
`https://vigil.example.com/webhooks/goalert?token=TOKEN`. Add that contact method to the escalation policy of the
services Vigil should handle. Name GoAlert services like the catalog entries, add an alias, or include
`service=<name>` in the alert details.

## 5. Jira

1. API token for the account Vigil comments as → `VIGIL_JIRA_BASE_URL`, `VIGIL_JIRA_EMAIL`, `VIGIL_JIRA_API_TOKEN`.
2. *System → Webhooks → Create*: URL `https://vigil.example.com/webhooks/jira?token=TOKEN` (or set a secret and
   `VIGIL_JIRA_WEBHOOK_SECRET`). Events: **Issue updated**, **Issue created**, **Comment created**. Optional JQL filter
   such as `project = SHOP`.
3. The trigger label defaults to `assigned-to-agent` (`VIGIL_JIRA_TRIGGER_LABEL`). Tickets map to a service via a
   `service:<name>` label, a component (`jira.component_map`) or `jira.default_service`.

## 6. Slack

Create an app at api.slack.com:
- Bot token scopes: `chat:write`, `channels:history` (and `groups:history` for private channels).
- Event Subscriptions: request URL `https://vigil.example.com/webhooks/slack/events`. Subscribe to bot events
  `message.channels` (and `message.groups`).
- Install the app, invite the bot to the channel, then set `VIGIL_SLACK_BOT_TOKEN`, `VIGIL_SLACK_SIGNING_SECRET` and
  `VIGIL_SLACK_CHANNEL`.

Vigil posts each job in its own thread. Replies in a thread where Vigil asked a question resume that job.

## 7. Google Chat

- **Posting:** in the space, go to *Apps & integrations → Webhooks → Add* → `VIGIL_GCHAT_WEBHOOK_URL`. Messages
  for one job share a thread (`threadKey`).
- **Replies:** create a Chat app in Google Cloud (Chat API → Configuration) with HTTP endpoint
  `https://vigil.example.com/webhooks/gchat/events`, and add it to the space. To verify requests, set
  `VIGIL_GCHAT_AUDIENCE` to your project number and `pip install vigil[gchat]`. Mention the app in a thread reply to
  answer a question.

## 8. Run

```bash
vigil serve                # or: docker build -t vigil . && docker run --env-file .env -p 8000:8000 vigil
```

Open `http://localhost:8000` for the job dashboard and `http://localhost:8000/metrics` for Prometheus metrics.
Start with `VIGIL_DRY_RUN=true` to see diagnoses and diffs without pushing anything.
