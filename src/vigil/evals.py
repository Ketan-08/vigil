"""Evaluation harness: run Vigil end to end on known scenarios and score it objectively.

Incident scenarios: a bug patch is committed on top of the healthy demo service (at the time the
recorded telemetry shows the deploy), the recorded alert is fed through the real webhook parser, and
Vigil investigates with the recorded logs and metrics. Scored on:
  * root cause  - did the diagnosis point at the file(s) that contain the bug?
  * category    - code bug vs config vs infrastructure
  * fixed       - does a hidden regression test (never shown to the agent) pass after Vigil's change?

Task scenarios: a Jira ticket is handed over; if the agent asks a question, the scenario's canned answer
is replied, as a teammate would. Scored on hidden acceptance tests and on whether it asked a question
when (and only when) the ticket was genuinely ambiguous.

Nothing is pushed: runs use dry-run mode against a throwaway local git remote.
"""

from __future__ import annotations

import json
import os
import shutil
import statistics
import subprocess
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from vigil.config import ServiceCatalog, Settings
from vigil.ingest.alerts import parse_goalert, parse_grafana, parse_grafana_irm
from vigil.integrations.notify import LogNotifier, MultiNotifier
from vigil.llm.base import LLMClient
from vigil.models import JobStatus, Task
from vigil.pipeline.context import PipelineContext
from vigil.store import Store
from vigil.tools.telemetry import FixtureTelemetry
from vigil.worker import process_job

PARSERS = {"grafana": parse_grafana, "grafana_irm": parse_grafana_irm, "goalert": parse_goalert}


def _git(args: list[str], cwd: Path, date: str | None = None) -> None:
    env = {**os.environ, "GIT_AUTHOR_NAME": "Priya Nair", "GIT_AUTHOR_EMAIL": "priya@example.com",
           "GIT_COMMITTER_NAME": "Priya Nair", "GIT_COMMITTER_EMAIL": "priya@example.com"}
    if date:
        env.update(GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


def build_remote(service_src: Path, service_path: str, tmp: Path, bug_patch: Path | None, message: str | None,
                 base_date: str, bug_date: str | None) -> Path:
    """Create a bare git repo holding the healthy service, plus the bug commit if there is one."""
    work = tmp / "seed"
    shutil.copytree(service_src, work / service_path,
                    ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "*.pyc"))
    _git(["init", "-q", "-b", "main"], work)
    _git(["add", "-A"], work)
    _git(["commit", "-q", "-m", "release 1.4.2"], work, base_date)
    if bug_patch:
        _git(["apply", str(bug_patch.resolve())], work)
        _git(["add", "-A"], work)
        _git(["commit", "-q", "-m", message or "change"], work, bug_date)
    remote = tmp / "remote.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(work), str(remote)], check=True, capture_output=True)
    return remote


def run_hidden_test(ws_root: Path, service_path: str, hidden: Path) -> tuple[bool, str]:
    service_dir = ws_root / service_path
    target = service_dir / "tests" / "test_zz_hidden_eval.py"
    shutil.copy(hidden, target)
    proc = subprocess.run(["python", "-m", "pytest", "-q", "-p", "no:cacheprovider", str(target.relative_to(service_dir))],
                          cwd=service_dir, capture_output=True, text=True, timeout=300)
    target.unlink()
    return proc.returncode == 0, (proc.stdout + proc.stderr)[-2000:]


def _file_match(suspected: list[str], expected: list[str]) -> bool:
    norm = [s.replace("\\", "/") for s in suspected]
    return any(s.endswith(e) for s in norm for e in expected)


def run_scenario(scn_dir: Path, llm: LLMClient, settings: Settings, catalog: ServiceCatalog,
                 service_src: Path) -> dict[str, Any]:
    scn = yaml.safe_load((scn_dir / "scenario.yaml").read_text())
    service = catalog.get(scn["service"]).model_copy(deep=True)
    started = time.time()
    with tempfile.TemporaryDirectory() as tmp_str:
        tmp = Path(tmp_str)
        if scn["kind"] == "incident":
            telemetry_path = scn_dir / "telemetry.json"
            tele = json.loads(telemetry_path.read_text())
            base_date = tele["deploys"][0]["ts"]
            bug_date = tele["deploys"][-1]["ts"]
            remote = build_remote(service_src, service.path, tmp, scn_dir / "bug.patch",
                                  (scn_dir / "commit_message.txt").read_text().strip(), base_date, bug_date)
        else:
            telemetry_path = None
            remote = build_remote(service_src, service.path, tmp, None, None, "2026-12-01T10:00:00+00:00", None)

        run_settings = settings.model_copy(update={
            "dry_run": True, "data_dir": str(tmp / "data"),
            "git_clone_url_template": f"file://{remote}",
        })
        ctx = PipelineContext(
            settings=run_settings, catalog=catalog, store=Store(":memory:"), llm=llm,
            notifier=MultiNotifier([LogNotifier()]),
            telemetry_factory=(lambda svc: FixtureTelemetry(svc, str(telemetry_path))) if telemetry_path else None,
        )
        record: dict[str, Any] = {"id": scn["id"], "kind": scn["kind"], "title": scn.get("title") or
                                  scn.get("issue", {}).get("summary")}
        if scn["kind"] == "incident":
            payload = json.loads((scn_dir / "alert.json").read_text())
            incident = PARSERS[scn["source"]](payload, catalog)[0]
            job, _ = ctx.store.enqueue("incident", incident.dedupe_key, {"incident": incident.model_dump(mode="json")})
            job = process_job(ctx, ctx.store.claim_next())
            diag = job.result.get("diagnosis") or {}
            record.update(
                source=scn["source"], status=job.status.value,
                root_cause_ok=_file_match(diag.get("suspected_files", []), scn["expected"]["files"]),
                category_ok=diag.get("category") == scn["expected"]["category"],
                confidence=diag.get("confidence"), root_cause=diag.get("root_cause"),
                suspected_files=diag.get("suspected_files", []),
            )
        else:
            task = Task(**scn["issue"])
            job, _ = ctx.store.enqueue("task", task.dedupe_key, {"task": task.model_dump(mode="json")})
            job = process_job(ctx, ctx.store.claim_next())
            asked = job.status == JobStatus.WAITING_FOR_INPUT
            rounds = 0
            while job.status == JobStatus.WAITING_FOR_INPUT and rounds < 2:
                rounds += 1
                state = dict(job.state)
                answer = scn.get("clarification_answer") or "Use your proposed defaults."
                state["answer"] = {"author": "Product owner", "text": answer}
                ctx.store.update(job.id, state=state, status=JobStatus.QUEUED)
                job = process_job(ctx, ctx.store.claim_next())
            record.update(status=job.status.value, asked_clarification=asked,
                          clarification_ok=asked == bool(scn.get("expect_clarification")),
                          questions=(job.result.get("qa") or [{}])[0].get("question") if asked else None)

        ws_root = run_settings.workspace_root / f"job-{job.id}"
        fixed, hidden_out = (False, "no workspace")
        if job.status == JobStatus.SUCCEEDED and ws_root.exists():
            fixed, hidden_out = run_hidden_test(ws_root, service.path, scn_dir / "hidden_test.py")
        fix = job.result.get("fix") or {}
        usage = job.result.get("usage") or {}
        record.update(
            fixed=fixed, files_changed=fix.get("files_changed", []), diff=fix.get("diff", ""),
            hidden_test_output=hidden_out if not fixed else "", error=job.error,
            duration_s=round(time.time() - started, 1),
            input_tokens=usage.get("input_tokens", 0), output_tokens=usage.get("output_tokens", 0),
            llm_calls=usage.get("llm_calls", 0), tool_calls=usage.get("tool_calls", 0),
            cost_usd=round(usage.get("input_tokens", 0) / 1e6 * settings.price_input_per_mtok
                           + usage.get("output_tokens", 0) / 1e6 * settings.price_output_per_mtok, 4),
        )
        return record


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    inc = [r for r in records if r["kind"] == "incident"]
    tasks = [r for r in records if r["kind"] == "task"]

    def rate(items, key):
        return f"{sum(1 for r in items if r.get(key))}/{len(items)}" if items else "n/a"

    durations = [r["duration_s"] for r in records]
    costs = [r["cost_usd"] for r in records]
    return {
        "incidents": len(inc),
        "root_cause_correct": rate(inc, "root_cause_ok"),
        "category_correct": rate(inc, "category_ok"),
        "incidents_fixed_hidden_tests": rate(inc, "fixed"),
        "tasks": len(tasks),
        "tasks_done_hidden_tests": rate(tasks, "fixed"),
        "clarification_behaviour_correct": rate(tasks, "clarification_ok"),
        "median_duration_s": round(statistics.median(durations), 1) if durations else None,
        "mean_cost_usd": round(statistics.fmean(costs), 4) if costs else None,
        "total_cost_usd": round(sum(costs), 4),
    }


def run_evals(scenarios_dir: Path, llm: LLMClient, settings: Settings, catalog: ServiceCatalog,
              service_src: Path, only: list[str] | None = None, out_dir: Path | None = None,
              repeats: int = 1) -> dict[str, Any]:
    records = []
    scenarios_dir, service_src = scenarios_dir.resolve(), service_src.resolve()
    dirs = sorted(d for d in scenarios_dir.iterdir() if (d / "scenario.yaml").exists())
    if only:
        dirs = [d for d in dirs if d.name in only]
    for d in dirs:
        for i in range(repeats):
            print(f"-> {d.name}" + (f" (run {i + 1}/{repeats})" if repeats > 1 else ""), flush=True)
            try:
                rec = run_scenario(d, llm, settings, catalog, service_src)
            except Exception as exc:  # one broken scenario should not end the whole run
                rec = {"id": d.name, "kind": "incident" if "task" not in d.name else "task", "error": repr(exc),
                       "duration_s": 0, "cost_usd": 0}
            records.append(rec)
            flags = {k: rec.get(k) for k in ("root_cause_ok", "category_ok", "clarification_ok", "fixed") if k in rec}
            print(f"   {rec.get('status', 'error')} {flags} {rec.get('duration_s')}s ${rec.get('cost_usd')}", flush=True)
    summary = summarize(records)
    report = {"model": getattr(llm, "model", "?"), "run_at": datetime.now(UTC).isoformat(),
              "summary": summary, "scenarios": records}
    if out_dir:
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        (out_dir / f"eval-{stamp}.json").write_text(json.dumps(report, indent=2, default=str))
        (out_dir / "latest.md").write_text(render_markdown(report))
    return report


def render_markdown(report: dict[str, Any]) -> str:
    s = report["summary"]
    lines = ["# Vigil eval results", "", f"Model: `{report['model']}` · run at {report['run_at']}", "",
             "| Metric | Result |", "|---|---|"]
    labels = {
        "root_cause_correct": "Incidents: correct root-cause file",
        "category_correct": "Incidents: correct category",
        "incidents_fixed_hidden_tests": "Incidents: fix passes hidden test",
        "tasks_done_hidden_tests": "Jira tasks: passes hidden acceptance tests",
        "clarification_behaviour_correct": "Jira tasks: asked questions only when needed",
        "median_duration_s": "Median time per scenario (s)",
        "mean_cost_usd": "Mean LLM cost per scenario (USD)",
    }
    for key, label in labels.items():
        lines.append(f"| {label} | {s.get(key)} |")
    lines += ["", "| Scenario | Status | Root cause | Fixed | Time (s) | Cost (USD) |", "|---|---|---|---|---|---|"]
    for r in report["scenarios"]:
        rc = {True: "yes", False: "no"}.get(r.get("root_cause_ok"), "-")
        lines.append(f"| {r['id']} | {r.get('status', 'error')} | {rc} | {'yes' if r.get('fixed') else 'no'} "
                     f"| {r.get('duration_s')} | {r.get('cost_usd')} |")
    return "\n".join(lines) + "\n"
