"""HTTP entry point: webhooks in, jobs out.

Webhook handlers only validate, normalise and enqueue, then return 202 within milliseconds. All slow
work (LLM calls, git, tests) happens on worker threads, so alerting tools never time out on us and a
burst of alerts queues up instead of overloading anything.
"""

from __future__ import annotations

import html
import json
import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from vigil.config import ServiceCatalog, Settings, get_settings
from vigil.ingest.alerts import parse_goalert, parse_grafana, parse_grafana_irm
from vigil.ingest.jira import parse_jira
from vigil.integrations.github import GitHub
from vigil.integrations.jira_client import Jira
from vigil.integrations.notify import build_notifier
from vigil.llm import build_llm
from vigil.metrics import EVENTS_RECEIVED
from vigil.models import Incident, JobStatus
from vigil.pipeline.context import PipelineContext
from vigil.security import token_matches, verify_hmac_sha256, verify_slack_signature
from vigil.store import Store
from vigil.worker import Worker

log = logging.getLogger("vigil")


def build_context(settings: Settings) -> PipelineContext:
    jira = None
    if settings.jira_base_url and settings.jira_email and settings.jira_api_token:
        jira = Jira(settings.jira_base_url, settings.jira_email, settings.jira_api_token)
    return PipelineContext(
        settings=settings,
        catalog=ServiceCatalog.load(settings.services_file),
        store=Store(settings.db_path),
        llm=build_llm(settings),
        notifier=build_notifier(settings),
        github=GitHub(settings.github_token, settings.github_api_url) if settings.github_token else None,
        jira=jira,
    )


def create_app(ctx: PipelineContext | None = None, start_workers: bool = True) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if app.state.ctx is None:
            app.state.ctx = build_context(get_settings())
        worker = Worker(app.state.ctx, app.state.ctx.settings.worker_threads) if start_workers else None
        if worker:
            worker.start()
        yield
        if worker:
            worker.stop()

    app = FastAPI(title="Vigil", version="0.1.0", lifespan=lifespan)
    app.state.ctx = ctx

    def context() -> PipelineContext:
        return app.state.ctx

    # -- helpers --------------------------------------------------------------------------------------
    def enqueue_incidents(source: str, incidents: list[Incident]) -> dict[str, Any]:
        c = context()
        out = []
        for inc in incidents:
            if inc.status == "resolved":
                skipped = c.store.skip_if_queued(inc.dedupe_key, "alert resolved before investigation started")
                out.append({"dedupe_key": inc.dedupe_key, "action": "skipped" if skipped else "ignored_resolved"})
                EVENTS_RECEIVED.labels(source, "resolved").inc()
                continue
            job, created = c.store.enqueue("incident", inc.dedupe_key, {"incident": inc.model_dump(mode="json")})
            out.append({"job_id": job.id, "dedupe_key": inc.dedupe_key, "action": "queued" if created else "deduplicated"})
            EVENTS_RECEIVED.labels(source, "queued" if created else "deduplicated").inc()
        if not incidents:
            EVENTS_RECEIVED.labels(source, "ignored").inc()
        return {"results": out}

    def check_token(request: Request) -> None:
        provided = request.query_params.get("token") or request.headers.get("x-vigil-token")
        if not token_matches(context().settings.webhook_token, provided):
            raise HTTPException(401, "invalid token")

    def resume_with_answer(job_id: int, author: str, text: str) -> None:
        c = context()
        job = c.store.get(job_id)
        state = dict(job.state)
        state["answer"] = {"author": author, "text": text}
        c.store.update(job.id, state=state, status=JobStatus.QUEUED)
        c.store.add_event(job.id, "answer", f"{author}: {text[:500]}")

    # -- alert webhooks ------------------------------------------------------------------------------------
    @app.post("/webhooks/grafana", status_code=202)
    async def grafana(request: Request):
        body = await request.body()
        s = context().settings
        if s.grafana_hmac_secret:
            if not verify_hmac_sha256(s.grafana_hmac_secret, body, request.headers.get(s.grafana_hmac_header)):
                raise HTTPException(401, "bad signature")
        else:
            check_token(request)
        return enqueue_incidents("grafana", parse_grafana(json.loads(body), context().catalog))

    @app.post("/webhooks/grafana-irm", status_code=202)
    async def grafana_irm(request: Request):
        check_token(request)
        return enqueue_incidents("grafana_irm", parse_grafana_irm(await request.json(), context().catalog))

    @app.post("/webhooks/goalert", status_code=202)
    async def goalert(request: Request):
        check_token(request)
        return enqueue_incidents("goalert", parse_goalert(await request.json(), context().catalog))

    @app.post("/incidents", status_code=202)
    async def manual_incident(incident: Incident, request: Request):
        check_token(request)
        return enqueue_incidents("manual", [incident])

    # -- Jira ---------------------------------------------------------------------------------------------------
    @app.post("/webhooks/jira", status_code=202)
    async def jira(request: Request):
        body = await request.body()
        c = context()
        s = c.settings
        if s.jira_webhook_secret:
            if not verify_hmac_sha256(s.jira_webhook_secret, body, request.headers.get("x-hub-signature"), "sha256="):
                raise HTTPException(401, "bad signature")
        else:
            check_token(request)
        bot_id = c.extra.get("jira_account_id")
        if bot_id is None and c.jira:
            bot_id = c.extra["jira_account_id"] = c.jira.myself()
        event = parse_jira(json.loads(body), s.jira_trigger_label, s.jira_base_url, bot_id)
        if event.kind == "task":
            task = event.task
            if c.jira:  # webhook bodies omit comments; fetch the full ticket
                try:
                    task = c.jira.get_task(task.key)
                except Exception as exc:
                    log.warning("could not fetch %s, using webhook body: %s", task.key, exc)
            job, created = c.store.enqueue("task", task.dedupe_key, {"task": task.model_dump(mode="json")})
            EVENTS_RECEIVED.labels("jira", "queued" if created else "deduplicated").inc()
            return {"job_id": job.id, "action": "queued" if created else "deduplicated"}
        if event.kind == "comment" and not event.author_is_bot and event.body:
            waiting = c.store.find_waiting_by_dedupe(f"jira:{event.issue_key}")
            if waiting:
                resume_with_answer(waiting.id, event.author or "jira", event.body)
                EVENTS_RECEIVED.labels("jira", "answer").inc()
                return {"job_id": waiting.id, "action": "resumed"}
        EVENTS_RECEIVED.labels("jira", "ignored").inc()
        return {"action": "ignored"}

    # -- chat replies ----------------------------------------------------------------------------------------------
    @app.post("/webhooks/slack/events")
    async def slack_events(request: Request):
        body = await request.body()
        c = context()
        if c.settings.slack_signing_secret and not verify_slack_signature(
            c.settings.slack_signing_secret, request.headers.get("x-slack-request-timestamp"), body,
            request.headers.get("x-slack-signature"),
        ):
            raise HTTPException(401, "bad signature")
        payload = json.loads(body)
        if payload.get("type") == "url_verification":
            return {"challenge": payload["challenge"]}
        ev = payload.get("event") or {}
        if ev.get("type") == "message" and ev.get("thread_ts") and not ev.get("bot_id") and not ev.get("subtype"):
            job = c.store.find_waiting_by_thread(f"slack:{ev['channel']}:{ev['thread_ts']}")
            if job:
                resume_with_answer(job.id, ev.get("user", "slack-user"), ev.get("text", ""))
                EVENTS_RECEIVED.labels("slack", "answer").inc()
        return {"ok": True}

    @app.post("/webhooks/gchat/events")
    async def gchat_events(request: Request):
        c = context()
        if c.settings.gchat_audience:
            _verify_google_chat(request.headers.get("authorization", ""), c.settings.gchat_audience)
        payload = await request.json()
        if payload.get("type") != "MESSAGE":
            return {}
        message = payload.get("message") or {}
        thread = (message.get("thread") or {}).get("name")
        job = c.store.find_waiting_by_thread(f"gchat:{thread}") if thread else None
        if job is None:
            return {"text": "Vigil has no pending question in this thread."}
        text = (message.get("argumentText") or message.get("text") or "").strip()
        author = (message.get("sender") or {}).get("displayName", "gchat-user")
        resume_with_answer(job.id, author, text)
        EVENTS_RECEIVED.labels("gchat", "answer").inc()
        return {"text": f"Thanks {author}, Vigil is resuming job #{job.id}."}

    # -- read APIs ---------------------------------------------------------------------------------------------------
    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/metrics")
    def metrics():
        return PlainTextResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/jobs")
    def jobs(limit: int = 50):
        return [_job_summary(j) for j in context().store.list_recent(limit)]

    @app.get("/jobs/{job_id}")
    def job_detail(job_id: int):
        try:
            job = context().store.get(job_id)
        except KeyError:
            raise HTTPException(404, "no such job") from None
        data = job.model_dump(mode="json")
        data["state"] = {k: v for k, v in data["state"].items() if k != "messages"}
        data["events"] = context().store.events(job_id)
        return JSONResponse(data)

    @app.get("/", response_class=HTMLResponse)
    def dashboard():
        rows = []
        for j in context().store.list_recent(100):
            s = _job_summary(j)
            pr = f'<a href="{html.escape(s["pr_url"])}">PR</a>' if s["pr_url"] else ""
            rows.append(
                f"<tr><td><a href='/jobs/{j.id}'>#{j.id}</a></td><td>{j.kind}</td>"
                f"<td>{html.escape(s['title'])}</td><td class='{j.status.value}'>{j.status.value}</td>"
                f"<td>{html.escape(s.get('root_cause') or '')}</td><td>{pr}</td>"
                f"<td>{j.created_at:%Y-%m-%d %H:%M}</td></tr>"
            )
        return f"""<!doctype html><html><head><title>Vigil</title><meta http-equiv="refresh" content="5">
<style>body{{font-family:system-ui,sans-serif;margin:2rem;color:#1f2328}}table{{border-collapse:collapse;width:100%}}
td,th{{border-bottom:1px solid #d0d7de;padding:.5rem;text-align:left;vertical-align:top;font-size:14px}}
.succeeded{{color:#1a7f37}}.needs_human,.waiting_for_input{{color:#9a6700}}.failed{{color:#cf222e}}
.running,.queued{{color:#0969da}}</style></head><body><h1>Vigil jobs</h1>
<table><tr><th>Job</th><th>Kind</th><th>Title</th><th>Status</th><th>Root cause</th><th>PR</th><th>Created</th></tr>
{''.join(rows) or '<tr><td colspan=7>No jobs yet.</td></tr>'}</table></body></html>"""

    return app


def _job_summary(job) -> dict[str, Any]:
    payload = job.payload
    title = (payload.get("incident") or {}).get("title") or (
        f"{payload['task']['key']}: {payload['task']['summary']}" if payload.get("task") else "")
    result = job.result or {}
    return {
        "id": job.id, "kind": job.kind, "status": job.status.value, "title": title,
        "root_cause": (result.get("diagnosis") or {}).get("root_cause"),
        "pr_url": (result.get("fix") or {}).get("pr_url"),
        "created_at": job.created_at.isoformat(), "updated_at": job.updated_at.isoformat(),
    }


def _verify_google_chat(auth_header: str, audience: str) -> None:
    """Google Chat signs app requests with a JWT from chat@system.gserviceaccount.com."""
    try:
        from google.auth.transport import requests as g_requests
        from google.oauth2 import id_token
    except ImportError as exc:
        raise HTTPException(500, "install vigil[gchat] to verify Google Chat requests") from exc
    token = auth_header.removeprefix("Bearer ").strip()
    try:
        claims = id_token.verify_token(token, g_requests.Request(), audience=audience,
                                       certs_url="https://www.googleapis.com/service_accounts/v1/metadata/x509/chat@system.gserviceaccount.com")
    except Exception as exc:
        raise HTTPException(401, "invalid Google Chat token") from exc
    if claims.get("iss") != "chat@system.gserviceaccount.com":
        raise HTTPException(401, "unexpected issuer")


app = create_app()
