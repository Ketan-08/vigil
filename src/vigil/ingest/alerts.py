"""Normalise alert webhooks from Grafana Alerting, Grafana IRM and GoAlert into Incident objects.

Dedupe key = "alert:{alertname}:{service}". The same problem often arrives more than once (Grafana
re-notifies, IRM escalates, GoAlert repeats), sometimes through several tools at once; all of those
collapse into a single job while it is active.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import Any

from vigil.config import ServiceCatalog
from vigil.models import Incident

SERVICE_LABELS = ("service", "service_name", "app", "application", "job", "container")


def _ts(value: str | None) -> datetime | None:
    if not value or value.startswith("0001-"):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def resolve_service(catalog: ServiceCatalog | None, *candidates: str | None) -> str | None:
    """Map whatever name the alert carries onto a service in the catalog."""
    names = [c.strip() for c in candidates if c and c.strip()]
    if catalog is None:
        return names[0] if names else None
    for name in names:
        if name in catalog.services:
            return name
        norm = re.sub(r"[^a-z0-9]", "", name.lower())
        for svc_name, svc in catalog.services.items():
            aliases = [svc_name, *getattr(svc, "aliases", [])]
            if any(re.sub(r"[^a-z0-9]", "", a.lower()) == norm for a in aliases):
                return svc_name
    return names[0] if names else None


def _dedupe(alertname: str, service: str | None) -> str:
    return f"alert:{alertname}:{service or 'unknown'}"


def _from_grafana_alert(alert: dict[str, Any], source: str, catalog: ServiceCatalog | None,
                        external_id: str | None = None, url: str | None = None,
                        status_override: str | None = None) -> Incident:
    labels = {str(k): str(v) for k, v in (alert.get("labels") or {}).items()}
    annotations = {str(k): str(v) for k, v in (alert.get("annotations") or {}).items()}
    service = resolve_service(catalog, *(labels.get(k) for k in SERVICE_LABELS))
    alertname = labels.get("alertname", "unnamed-alert")
    fingerprint = alert.get("fingerprint") or hashlib.sha1(repr(sorted(labels.items())).encode()).hexdigest()[:16]
    status = status_override or ("resolved" if alert.get("status") == "resolved" else "firing")
    return Incident(
        source=source,  # type: ignore[arg-type]
        external_id=external_id or fingerprint,
        dedupe_key=_dedupe(alertname, service),
        title=annotations.get("summary") or alertname,
        status=status,  # type: ignore[arg-type]
        service=service,
        severity=labels.get("severity"),
        description=annotations.get("description", ""),
        labels=labels,
        annotations=annotations,
        started_at=_ts(alert.get("startsAt")),
        url=url or alert.get("panelURL") or alert.get("dashboardURL") or alert.get("generatorURL"),
    )


def parse_grafana(payload: dict[str, Any], catalog: ServiceCatalog | None = None) -> list[Incident]:
    """Grafana Alerting contact-point webhook: one payload can carry several alerts."""
    return [_from_grafana_alert(a, "grafana", catalog) for a in payload.get("alerts", [])]


IRM_FIRING = {"alert group created", "escalation", "unresolve", "firing", "new", "alert group escalated"}
IRM_RESOLVED = {"resolve", "resolved", "alert group resolved"}


def parse_grafana_irm(payload: dict[str, Any], catalog: ServiceCatalog | None = None) -> list[Incident]:
    """Grafana IRM (formerly Grafana OnCall) outgoing webhook, default 'forward whole payload' body."""
    event_type = str((payload.get("event") or {}).get("type", "")).lower()
    if event_type in IRM_RESOLVED:
        status = "resolved"
    elif event_type in IRM_FIRING or not event_type:
        status = "firing"
    else:
        return []  # acknowledge, silence, personal notification...: nothing for the agent to do
    group = payload.get("alert_group") or {}
    alert = payload.get("alert_payload") or {}
    if isinstance(alert.get("alerts"), list) and alert["alerts"]:  # whole Grafana webhook body was stored
        alert = alert["alerts"][0]
    if not alert.get("labels"):
        alert = {**alert, "labels": {**(group.get("labels") or {}),
                                     "alertname": group.get("title", "irm-alert-group")}}
    incident = _from_grafana_alert(
        alert, "grafana_irm", catalog,
        external_id=str(payload.get("alert_group_id") or group.get("id") or ""),
        url=(group.get("permalinks") or {}).get("web"),
        status_override=status,
    )
    if group.get("title") and not alert.get("annotations", {}).get("summary"):
        incident.title = group["title"]
    return [incident]


def parse_goalert(payload: dict[str, Any], catalog: ServiceCatalog | None = None) -> list[Incident]:
    """GoAlert outgoing webhook (contact method type 'Webhook'). Field names are GoAlert's Go struct names."""
    kind = payload.get("Type")
    if kind == "Alert":
        status = "firing"
    elif kind == "AlertStatus" and "closed" in str(payload.get("LogEntry", "")).lower():
        status = "resolved"
    else:
        return []  # bundles, tests, verification codes, on-call notifications
    summary = str(payload.get("Summary", ""))
    details = str(payload.get("Details", ""))
    meta = {str(k): str(v) for k, v in (payload.get("Meta") or {}).items()}
    kv = dict(re.findall(r"\b([a-z_]+)=([\w.\-]+)", details))
    alertname = meta.get("alertname") or kv.get("alertname") or summary.split(":", 1)[0].strip() or "goalert-alert"
    service = resolve_service(catalog, meta.get("service"), kv.get("service"), payload.get("ServiceName"))
    alert_id = str(payload.get("AlertID", ""))
    base = str(payload.get("GoAlertURL", "")).rstrip("/")
    return [Incident(
        source="goalert",
        external_id=alert_id,
        dedupe_key=_dedupe(alertname, service),
        title=summary or alertname,
        status=status,  # type: ignore[arg-type]
        service=service,
        severity=kv.get("severity") or meta.get("severity"),
        description=details,
        labels={"alertname": alertname, **({"service": service} if service else {}), **meta},
        url=f"{base}/alerts/{alert_id}" if base and alert_id else None,
    )]
