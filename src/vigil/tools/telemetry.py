"""Telemetry tools: logs, metrics, dashboards and deploy markers.

The agent gets *structured* tools (search_logs, error_summary, get_metric, ...) instead of a raw query
box. That makes it more reliable (no LogQL/PromQL syntax to get wrong), safer (it can only run the
queries the service catalog allows, plus read-only raw queries in Grafana mode), and testable: the same
tool interface is served by two backends.

  * GrafanaTelemetry - real Loki and Prometheus, through Grafana's datasource proxy.
  * FixtureTelemetry - recorded telemetry from a JSON file, for evals and offline runs.
"""

from __future__ import annotations

import json
import statistics
from abc import ABC, abstractmethod
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field

from vigil.config import ServiceConfig, Settings
from vigil.tools.base import Tool


def _parse_ts(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _fmt(v: float | None) -> str:
    if v is None:
        return "n/a"
    if abs(v) >= 1e6:
        return f"{v / 1e6:.1f}M"
    if abs(v) >= 1000:
        return f"{v:,.0f}"
    return f"{v:.4g}"


def summarize_series(points: list[tuple[datetime, float | None]], split_at: datetime | None = None) -> str:
    vals = [(t, v) for t, v in points if v is not None]
    if not vals:
        return "no data"
    nums = [v for _, v in vals]
    first_t, last_t = vals[0][0], vals[-1][0]
    line = (f"{len(nums)} points {first_t:%H:%M}-{last_t:%H:%M} UTC | first {_fmt(nums[0])} | last {_fmt(nums[-1])} "
            f"| min {_fmt(min(nums))} | max {_fmt(max(nums))} | mean {_fmt(statistics.fmean(nums))}")
    if split_at:
        before = [v for t, v in vals if t < split_at]
        after = [v for t, v in vals if t >= split_at]
        if before and after:
            line += (f"\n  before {split_at:%H:%M}: mean {_fmt(statistics.fmean(before))} | "
                     f"after: mean {_fmt(statistics.fmean(after))}")
    # A compact sparkline-like sample so the model can see the shape.
    step = max(1, len(vals) // 12)
    sample = ", ".join(f"{t:%H:%M}={_fmt(v)}" for t, v in vals[::step])
    return line + f"\n  samples: {sample}"


class TelemetryBackend(ABC):
    def __init__(self, service: ServiceConfig):
        self.service = service

    @abstractmethod
    def now(self) -> datetime: ...

    @abstractmethod
    def logs(self, since: datetime, until: datetime, level: str | None, contains: str | None,
             limit: int) -> list[dict[str, Any]]:
        """Newest first. Each item: {"ts": datetime, "level": str, "entry": dict | None, "line": str}."""

    @abstractmethod
    def metric_series(self, name: str, since: datetime, until: datetime) -> list[tuple[datetime, float | None]]: ...

    @abstractmethod
    def metric_names(self) -> list[str]: ...

    @abstractmethod
    def deploys(self, since: datetime, until: datetime) -> list[dict[str, Any]]: ...

    def dashboard_panels(self) -> list[tuple[str, str]]:
        """(panel title, metric name or expression) pairs that make up the service overview."""
        return [(name.replace("_", " "), name) for name in self.metric_names()]

    def raw_logql(self, query: str, since: datetime, until: datetime, limit: int) -> str:
        return "Raw LogQL is not available in this telemetry mode; use search_logs."

    def raw_promql(self, query: str, since: datetime, until: datetime) -> str:
        return "Raw PromQL is not available in this telemetry mode; use get_metric."


# ---------------------------------------------------------------------------------------------------
class FixtureTelemetry(TelemetryBackend):
    def __init__(self, service: ServiceConfig, path: str):
        super().__init__(service)
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        self._end = _parse_ts(data["window"]["end"])
        self._logs = []
        for item in data["logs"]:
            try:
                entry = json.loads(item["line"])
            except json.JSONDecodeError:
                entry = None
            self._logs.append({"ts": _parse_ts(item["ts"]), "level": item.get("level", "info"),
                               "entry": entry, "line": item["line"]})
        self._logs.sort(key=lambda x: x["ts"], reverse=True)
        self._metrics = {
            name: [(_parse_ts(ts), v) for ts, v in series] for name, series in data["metrics"].items()
        }
        self._deploys = [{**d, "ts": _parse_ts(d["ts"])} for d in data.get("deploys", [])]

    def now(self) -> datetime:
        return self._end

    def logs(self, since, until, level, contains, limit):
        out = []
        for item in self._logs:
            if not (since <= item["ts"] <= until):
                continue
            if level and item["level"] not in _levels_at_or_above(level):
                continue
            if contains and contains.lower() not in item["line"].lower():
                continue
            out.append(item)
            if len(out) >= limit:
                break
        return out

    def metric_series(self, name, since, until):
        if name not in self._metrics:
            raise KeyError(f"unknown metric '{name}'. Known: {', '.join(self._metrics)}")
        return [(t, v) for t, v in self._metrics[name] if since <= t <= until]

    def metric_names(self):
        return list(self._metrics)

    def deploys(self, since, until):
        return [d for d in self._deploys if since <= d["ts"] <= until]


def _levels_at_or_above(level: str) -> set[str]:
    order = ["debug", "info", "warning", "error", "critical"]
    level = {"warn": "warning", "fatal": "critical"}.get(level.lower(), level.lower())
    if level not in order:
        return {level}
    return set(order[order.index(level):])


# ---------------------------------------------------------------------------------------------------
class GrafanaTelemetry(TelemetryBackend):
    """Loki and Prometheus through Grafana's datasource proxy, with a Grafana service-account token."""

    def __init__(self, service: ServiceConfig, settings: Settings, client: httpx.Client | None = None):
        super().__init__(service)
        self.settings = settings
        headers = {"Authorization": f"Bearer {settings.grafana_token}"} if settings.grafana_token else {}
        auth = (settings.grafana_user, settings.grafana_password or "") if settings.grafana_user else None
        self.http = client or httpx.Client(base_url=settings.grafana_url.rstrip("/"), headers=headers, auth=auth,
                                           timeout=30)

    def now(self) -> datetime:
        return datetime.now(UTC)

    def _loki(self, query: str, since: datetime, until: datetime, limit: int) -> list[tuple[datetime, str]]:
        r = self.http.get(
            f"/api/datasources/proxy/uid/{self.settings.loki_datasource_uid}/loki/api/v1/query_range",
            params={"query": query, "start": int(since.timestamp() * 1e9), "end": int(until.timestamp() * 1e9),
                    "limit": limit, "direction": "backward"},
        )
        r.raise_for_status()
        rows = []
        for stream in r.json()["data"]["result"]:
            for ts_ns, line in stream["values"]:
                rows.append((datetime.fromtimestamp(int(ts_ns) / 1e9, UTC), line))
        rows.sort(key=lambda x: x[0], reverse=True)
        return rows[:limit]

    def _prom_range(self, expr: str, since: datetime, until: datetime) -> list[tuple[datetime, float | None]]:
        step = max(15, int((until - since).total_seconds() / 120))
        r = self.http.get(
            f"/api/datasources/proxy/uid/{self.settings.prometheus_datasource_uid}/api/v1/query_range",
            params={"query": expr, "start": since.timestamp(), "end": until.timestamp(), "step": step},
        )
        r.raise_for_status()
        result = r.json()["data"]["result"]
        if not result:
            return []
        # Sum multiple series point-wise so a panel with several label sets reads as one line.
        acc: dict[float, float] = defaultdict(float)
        for series in result:
            for ts, val in series["values"]:
                try:
                    acc[float(ts)] += float(val)
                except ValueError:
                    pass
        return [(datetime.fromtimestamp(ts, UTC), v) for ts, v in sorted(acc.items())]

    def logs(self, since, until, level, contains, limit):
        query = self.service.telemetry.loki_selector
        if contains:
            query += f' |= `{contains}`'
        if level:
            query += f' | json | level=~"{"|".join(sorted(_levels_at_or_above(level)))}"'
        out = []
        for ts, line in self._loki(query, since, until, limit):
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                entry = None
            out.append({"ts": ts, "level": (entry or {}).get("level", "info"), "entry": entry, "line": line})
        return out

    def metric_series(self, name, since, until):
        expr = self.service.telemetry.metrics.get(name)
        if expr is None:
            raise KeyError(f"unknown metric '{name}'. Known: {', '.join(self.service.telemetry.metrics)}")
        return self._prom_range(expr, since, until)

    def metric_names(self):
        return list(self.service.telemetry.metrics)

    def deploys(self, since, until):
        r = self.http.get("/api/annotations", params={
            "tags": ["deploy", self.service.name], "matchAny": "false",
            "from": int(since.timestamp() * 1000), "to": int(until.timestamp() * 1000), "limit": 50,
        })
        r.raise_for_status()
        return [{"ts": datetime.fromtimestamp(a["time"] / 1000, UTC), "version": a.get("tags", []),
                 "description": a.get("text", "")} for a in r.json()]

    def dashboard_panels(self):
        uid = self.service.telemetry.dashboard_uid
        if not uid:
            return super().dashboard_panels()
        r = self.http.get(f"/api/dashboards/uid/{uid}")
        r.raise_for_status()
        panels = []

        def walk(items):
            for p in items:
                if p.get("type") == "row":
                    walk(p.get("panels", []))
                    continue
                ds_type = (p.get("datasource") or {}).get("type", "prometheus")
                if p.get("type") in ("logs", "text", "news") or ds_type not in ("prometheus", "datasource"):
                    continue  # only metric panels can be summarised as series
                for target in p.get("targets", [])[:1]:
                    if target.get("expr"):
                        panels.append((p.get("title", "panel"), "expr:" + target["expr"]))
        walk(r.json()["dashboard"].get("panels", []))
        return panels or super().dashboard_panels()

    def series_for_panel(self, ref: str, since, until):
        if ref.startswith("expr:"):
            expr = ref[5:].replace("$__rate_interval", "5m").replace("$__interval", "1m")
            return self._prom_range(expr, since, until)
        return self.metric_series(ref, since, until)

    def raw_logql(self, query, since, until, limit):
        rows = self._loki(query, since, until, limit)
        return "\n".join(f"{ts:%H:%M:%S} {line}" for ts, line in rows) or "no results"

    def raw_promql(self, query, since, until):
        return summarize_series(self._prom_range(query, since, until))


# ---------------------------------------------------------------------------------------------------
# Tool definitions
# ---------------------------------------------------------------------------------------------------
class SearchLogsArgs(BaseModel):
    since_minutes: int = Field(30, ge=1, le=1440, description="How far back to look.")
    level: Literal["debug", "info", "warning", "error", "critical"] | None = Field(
        None, description="Minimum level, e.g. 'error'.")
    contains: str | None = Field(None, description="Case-insensitive substring filter, e.g. an exception name.")
    limit: int = Field(20, ge=1, le=100)


class ErrorSummaryArgs(BaseModel):
    since_minutes: int = Field(30, ge=1, le=1440)


class MetricArgs(BaseModel):
    name: str = Field(description="Metric name from list_metrics, e.g. 'error_rate'.")
    since_minutes: int = Field(60, ge=5, le=10080)


class NoArgs(BaseModel):
    pass


class OverviewArgs(BaseModel):
    since_minutes: int = Field(60, ge=5, le=1440)


class DeploysArgs(BaseModel):
    since_minutes: int = Field(180, ge=5, le=10080)


class RawQueryArgs(BaseModel):
    query: str
    since_minutes: int = Field(30, ge=1, le=1440)


def _top_frame(traceback_text: str) -> str:
    frames = [ln.strip() for ln in traceback_text.splitlines() if ln.strip().startswith('File "')]
    app_frames = [f for f in frames if "site-packages" not in f and "/lib/python" not in f]
    return (app_frames or frames or [""])[-1]


def telemetry_tools(backend: TelemetryBackend) -> list[Tool]:
    def window(minutes: int) -> tuple[datetime, datetime]:
        now = backend.now()
        return now - timedelta(minutes=minutes), now

    def search_logs(a: SearchLogsArgs) -> str:
        since, until = window(a.since_minutes)
        rows = backend.logs(since, until, a.level, a.contains, a.limit)
        if not rows:
            return "No matching log lines."
        out = []
        for r in rows:
            e = r["entry"]
            if e and "traceback" in e:
                tb = e["traceback"].strip().splitlines()
                e = {k: v for k, v in e.items() if k != "traceback"}
                e["traceback_tail"] = "\n".join(tb[-12:])
            out.append(json.dumps(e, ensure_ascii=False) if e else r["line"])
        return f"{len(rows)} lines, newest first:\n" + "\n".join(out)

    def error_summary(a: ErrorSummaryArgs) -> str:
        since, until = window(a.since_minutes)
        rows = backend.logs(since, until, "error", None, 5000)
        if not rows:
            return "No error-level logs in this window."
        groups: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            e = r["entry"] or {"msg": r["line"]}
            exc = e.get("exc_type") or "-"
            where = _top_frame(e.get("traceback", "")) or e.get("route", "") or "-"
            key = (exc, where)
            g = groups.setdefault(key, {"count": 0, "first": r["ts"], "last": r["ts"], "sample": e,
                                        "routes": defaultdict(int), "versions": defaultdict(int)})
            g["count"] += 1
            g["first"] = min(g["first"], r["ts"])
            g["last"] = max(g["last"], r["ts"])
            g["routes"][e.get("route") or e.get("path") or "-"] += 1
            g["versions"][e.get("version", "?")] += 1
        lines = [f"{len(rows)} error lines in {len(groups)} groups (last {a.since_minutes} min):"]
        for (exc, where), g in sorted(groups.items(), key=lambda kv: -kv[1]["count"]):
            s = g["sample"]
            lines.append(
                f"\n- {g['count']}x {exc}: {s.get('exc_message') or s.get('msg', '')}\n"
                f"  first {g['first']:%H:%M:%S} last {g['last']:%H:%M:%S} UTC | routes {dict(g['routes'])} "
                f"| versions {dict(g['versions'])}\n  top frame: {where}"
            )
            if s.get("traceback"):
                tb = s["traceback"].strip().splitlines()
                lines.append("  sample traceback (tail):\n    " + "\n    ".join(tb[-10:]))
        return "\n".join(lines)

    def list_metrics(_: NoArgs) -> str:
        return "Available metrics: " + ", ".join(backend.metric_names())

    def get_metric(a: MetricArgs) -> str:
        since, until = window(a.since_minutes)
        deploys = backend.deploys(since, until)
        split = deploys[-1]["ts"] if deploys else None
        return f"{a.name}: " + summarize_series(backend.metric_series(a.name, since, until), split)

    def dashboard_overview(a: OverviewArgs) -> str:
        since, until = window(a.since_minutes)
        deploys = backend.deploys(since, until)
        split = deploys[-1]["ts"] if deploys else None
        lines = [f"Service overview for {backend.service.name}, last {a.since_minutes} min"
                 + (f" (last deploy {split:%H:%M} UTC)" if split else "") + ":"]
        for title, ref in backend.dashboard_panels():
            try:
                series = (backend.series_for_panel(ref, since, until) if hasattr(backend, "series_for_panel")
                          else backend.metric_series(ref, since, until))
                lines.append(f"- {title}: {summarize_series(series, split)}")
            except Exception as exc:  # one broken panel should not hide the others
                lines.append(f"- {title}: unavailable ({exc})")
        return "\n".join(lines)

    def recent_deploys(a: DeploysArgs) -> str:
        since, until = window(a.since_minutes)
        rows = backend.deploys(since, until)
        if not rows:
            return "No deploy markers in this window (also check git_log for recent commits)."
        return "\n".join(f"- {d['ts']:%Y-%m-%d %H:%M} UTC version {d.get('version')}: {d.get('description', '')}"
                         for d in rows)

    def logql(a: RawQueryArgs) -> str:
        since, until = window(a.since_minutes)
        return backend.raw_logql(a.query, since, until, 50)

    def promql(a: RawQueryArgs) -> str:
        since, until = window(a.since_minutes)
        return backend.raw_promql(a.query, since, until)

    return [
        Tool("error_summary", "Group recent error logs by exception type and code location, with counts, "
             "first/last seen, affected routes and versions, and a sample traceback. Start here for error alerts.",
             ErrorSummaryArgs, error_summary),
        Tool("search_logs", "Search the service's logs (newest first) by level and/or substring.", SearchLogsArgs,
             search_logs),
        Tool("dashboard_overview", "Summarise every panel of the service's Grafana overview dashboard "
             "(traffic, errors, latency, memory...), split before/after the last deploy.", OverviewArgs,
             dashboard_overview),
        Tool("list_metrics", "List the named metrics available for this service.", NoArgs, list_metrics),
        Tool("get_metric", "Get one named metric over a time window, with before/after-deploy comparison.",
             MetricArgs, get_metric),
        Tool("recent_deploys", "List deploy markers (version and description) for the service.", DeploysArgs,
             recent_deploys),
        Tool("logql_query", "Run a raw read-only LogQL query (Grafana mode only).", RawQueryArgs, logql),
        Tool("promql_query", "Run a raw read-only PromQL range query (Grafana mode only).", RawQueryArgs, promql),
    ]


def build_telemetry(service: ServiceConfig, settings: Settings, fixture_path: str | None = None) -> TelemetryBackend:
    path = fixture_path or settings.fixture_path
    if settings.telemetry_mode == "fixture" or fixture_path:
        if not path:
            raise RuntimeError("fixture telemetry needs VIGIL_FIXTURE_PATH or an explicit fixture path")
        return FixtureTelemetry(service, path)
    return GrafanaTelemetry(service, settings)
