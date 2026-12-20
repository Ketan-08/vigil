"""Command line: run the server, run one alert by hand, or run the evals.

    vigil serve
    vigil run-alert evals/scenarios/rating-no-reviews/alert.json --source goalert \
        --fixture evals/scenarios/rating-no-reviews/telemetry.json --dry-run
    vigil eval
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

from vigil.config import ServiceCatalog, get_settings


def _setup_logging(level: str) -> None:
    logging.basicConfig(level=level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("httpx", "httpcore", "anthropic", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def cmd_serve(args: argparse.Namespace) -> None:
    import uvicorn

    uvicorn.run("vigil.app:app", host=args.host, port=args.port, log_level="info")


def cmd_run_alert(args: argparse.Namespace) -> None:
    from vigil.app import build_context
    from vigil.ingest.alerts import parse_goalert, parse_grafana, parse_grafana_irm
    from vigil.store import Store
    from vigil.tools.telemetry import FixtureTelemetry
    from vigil.worker import process_job

    settings = get_settings()
    if args.dry_run:
        settings = settings.model_copy(update={"dry_run": True})
    ctx = build_context(settings)
    ctx.store = Store(":memory:")
    if args.fixture:
        ctx.telemetry_factory = lambda svc: FixtureTelemetry(svc, args.fixture)
    parser = {"grafana": parse_grafana, "grafana_irm": parse_grafana_irm, "goalert": parse_goalert}[args.source]
    incident = parser(json.loads(Path(args.alert).read_text()), ctx.catalog)[0]
    job, _ = ctx.store.enqueue("incident", incident.dedupe_key, {"incident": incident.model_dump(mode="json")})
    job = process_job(ctx, ctx.store.claim_next())
    print(json.dumps({"status": job.status.value, **{k: job.result.get(k) for k in ("diagnosis", "usage")}},
                     indent=2, default=str))
    fix = job.result.get("fix") or {}
    if fix.get("diff"):
        print("\n--- diff ---\n" + fix["diff"])
    if fix.get("pr_body") and not fix.get("pr_url"):
        print("\n--- PR body (dry run) ---\n" + fix["pr_body"])
    if fix.get("pr_url"):
        print("\nPR:", fix["pr_url"])


def cmd_eval(args: argparse.Namespace) -> None:
    from vigil.evals import render_markdown, run_evals
    from vigil.llm import build_llm

    settings = get_settings()
    if args.model:
        settings = settings.model_copy(update={"llm_model": args.model})
    report = run_evals(Path(args.scenarios), build_llm(settings), settings, ServiceCatalog.load(settings.services_file),
                       Path(args.service_src), args.only or None, Path(args.out), args.repeats)
    print("\n" + render_markdown(report))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="vigil", description="Autonomous on-call engineer")
    sub = parser.add_subparsers(dest="command", required=True)

    s = sub.add_parser("serve", help="run the webhook server and workers")
    s.add_argument("--host", default="0.0.0.0")
    s.add_argument("--port", type=int, default=8000)
    s.set_defaults(func=cmd_serve)

    r = sub.add_parser("run-alert", help="handle one alert payload synchronously and print the result")
    r.add_argument("alert")
    r.add_argument("--source", choices=["grafana", "grafana_irm", "goalert"], required=True)
    r.add_argument("--fixture", help="telemetry.json to use instead of live Grafana")
    r.add_argument("--dry-run", action="store_true", help="commit locally only; no push, no PR")
    r.set_defaults(func=cmd_run_alert)

    e = sub.add_parser("eval", help="run the evaluation scenarios")
    e.add_argument("--scenarios", default="evals/scenarios")
    e.add_argument("--service-src", default="demo/shop-service")
    e.add_argument("--only", nargs="*")
    e.add_argument("--repeats", type=int, default=1)
    e.add_argument("--model")
    e.add_argument("--out", default="evals/results")
    e.set_defaults(func=cmd_eval)

    args = parser.parse_args(argv)
    _setup_logging(get_settings().log_level)
    args.func(args)


if __name__ == "__main__":
    sys.exit(main())
