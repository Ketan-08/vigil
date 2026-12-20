# Recording the demo

The goal is a 2-3 minute video (or GIF) of a real alert turning into a real pull request.

## One-time setup

1. Create an empty GitHub repo, e.g. `Ketan-08/vigil-demo-shop`. Vigil will open PRs there.
2. `cp .env.example .env` and set `VIGIL_ANTHROPIC_API_KEY`, `VIGIL_GITHUB_TOKEN` (access to the demo repo),
   `VIGIL_WEBHOOK_TOKEN`, and optionally Slack or Google Chat.
3. `scripts/demo.sh init-repo Ketan-08/vigil-demo-shop`. If the repo name differs, update `config/services.demo.yaml`.
4. `docker compose up -d --build`, then wait about a minute.
   - Grafana: http://localhost:3000 (admin/admin). Open the **shop-service overview** dashboard; traffic is flowing.
   - Vigil: http://localhost:8000

## Recording (suggested shots)

1. **Healthy system.** The Grafana dashboard shows steady traffic and 0% errors.
2. **Bad deploy.** In a terminal: `scripts/demo.sh break rating-no-reviews`. A bug is committed to the demo repo and
   deployed, and a deploy marker appears on the dashboard.
3. **Symptoms.** The 5xx panel jumps. After about a minute the alert fires (*Alerting → Alert rules*).
4. **Vigil takes over.** The job appears on http://localhost:8000. Open `/jobs/1` to show the live timeline of tool
   calls (error_summary → recent_deploys → git_log → read_file → diagnosis → edit → run_tests → PR). Show the Slack
   thread if you connected it.
5. **The PR.** Open the draft PR on GitHub: diagnosis, evidence, root cause, the fix, the regression test, and the
   passing test output.
6. **Recovery.** Merge the PR, then run `scripts/demo.sh reset` (or redeploy) and watch the error rate drop.

Optional second take: `scripts/demo.sh break cache-without-eviction` shows a memory-growth alert with no errors
at all. Vigil has to reason from metrics and the deploy diff alone.

**GoAlert variant:** `docker compose --profile goalert up -d`. In GoAlert (http://localhost:8081, admin/admin123),
create service `shop-service` with a *Grafana* integration key. Add a Grafana webhook contact point pointing at that
key's URL. Then add a *Webhook* contact method for your user pointing to
`http://vigil:8000/webhooks/goalert?token=<VIGIL_WEBHOOK_TOKEN>`. Alerts now travel Grafana → GoAlert → Vigil.

**Jira variant:** connect Jira ([SETUP.md](SETUP.md)), create a story from one of `evals/scenarios/task-*`, and add
the `assigned-to-agent` label. For `task-free-shipping`, Vigil asks a question in Slack first. Reply in the thread
and it carries on.

## Tips

- Record at 1080p, zoom the browser to 125%, and speed up the waiting parts 2-4x.
- Put the GIF at the top of the README (`docs/demo.gif`) and the full video link (YouTube unlisted or Loom)
  under it.
