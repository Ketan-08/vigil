"""GrafanaTelemetry against a fake Grafana: checks the queries it builds and how it reads answers."""

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx

from vigil.config import Settings
from vigil.tools.base import ToolRegistry
from vigil.tools.telemetry import GrafanaTelemetry, telemetry_tools

DASHBOARD = json.loads((Path(__file__).resolve().parents[1] / "demo/stack/grafana/dashboards/shop-overview.json").read_text())


def fake_grafana(seen):
    now = datetime.now(UTC).timestamp()

    def handler(request: httpx.Request):
        seen.append(request)
        path = request.url.path
        if path.endswith("/loki/api/v1/query_range"):
            line = json.dumps({"level": "error", "msg": "unhandled error", "exc_type": "KeyError",
                               "exc_message": "'gift_wrap'", "route": "/checkout", "version": "1.4.3",
                               "traceback": 'Traceback\n  File "app/orders.py", line 40, in create_order\nKeyError'})
            return httpx.Response(200, json={"data": {"result": [
                {"stream": {"service": "shop-service"}, "values": [[str(int(now * 1e9)), line]]}]}})
        if path.endswith("/api/v1/query_range"):
            return httpx.Response(200, json={"data": {"result": [
                {"metric": {"status": "500"}, "values": [[now - 120, "0.01"], [now - 60, "0.2"]]},
                {"metric": {"status": "502"}, "values": [[now - 60, "0.05"]]}]}})
        if path == "/api/dashboards/uid/shop-overview":
            return httpx.Response(200, json={"dashboard": DASHBOARD})
        if path == "/api/annotations":
            return httpx.Response(200, json=[{"time": int((now - 300) * 1000), "tags": ["deploy", "shop-service"],
                                              "text": "shop-service 1.4.3"}])
        return httpx.Response(404)
    return handler


def test_grafana_backend_queries(catalog):
    seen = []
    settings = Settings(_env_file=None, grafana_token="glsa_x")
    client = httpx.Client(base_url="http://grafana:3000", transport=httpx.MockTransport(fake_grafana(seen)))
    backend = GrafanaTelemetry(catalog.get("shop-service"), settings, client)
    r = ToolRegistry().extend(telemetry_tools(backend))

    summary = r.call("error_summary", {"since_minutes": 15})
    assert "KeyError" in summary and "app/orders.py" in summary
    loki_query = seen[-1].url.params["query"]
    assert loki_query.startswith('{service="shop-service"}') and 'level=~"critical|error"' in loki_query

    metric = r.call("get_metric", {"name": "error_rate", "since_minutes": 30})
    assert "last 0.25" in metric  # two series summed point-wise: 0.2 + 0.05
    prom_query = [q for q in seen if q.url.path.endswith("/api/v1/query_range") and "loki" not in q.url.path][-1]
    assert 'status=~"5.."' in prom_query.url.params["query"]

    overview = r.call("dashboard_overview", {"since_minutes": 30})
    assert "Request rate" in overview and "Error logs" not in overview  # log panels are skipped
    assert "1.4.3" in r.call("recent_deploys", {})
    assert "unhandled error" in r.call("logql_query", {"query": '{service="shop-service"}'})
