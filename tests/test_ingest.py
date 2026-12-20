import json

from tests.conftest import SCENARIOS
from vigil.ingest.alerts import parse_goalert, parse_grafana, parse_grafana_irm
from vigil.ingest.jira import adf_to_text, parse_jira

PARSERS = {"grafana": parse_grafana, "grafana_irm": parse_grafana_irm, "goalert": parse_goalert}


def load(name):
    return json.loads((SCENARIOS / name / "alert.json").read_text())


def test_all_three_alert_formats_normalise_to_the_same_dedupe_key(catalog):
    keys = set()
    for scenario, source in [("coupon-unknown-code", "grafana"), ("gift-wrap-required", "grafana_irm"),
                             ("rating-no-reviews", "goalert")]:
        [incident] = PARSERS[source](load(scenario), catalog)
        assert incident.service == "shop-service"
        assert incident.status == "firing"
        assert "error rate" in incident.title
        keys.add(incident.dedupe_key)
    assert keys == {"alert:ShopServiceHighErrorRate:shop-service"}


def test_grafana_payload_with_several_alerts(catalog):
    payload = load("coupon-unknown-code")
    second = dict(payload["alerts"][0], labels={**payload["alerts"][0]["labels"], "alertname": "Other"})
    payload["alerts"].append(second)
    incidents = parse_grafana(payload, catalog)
    assert [i.labels["alertname"] for i in incidents] == ["ShopServiceHighErrorRate", "Other"]


def test_grafana_resolved():
    payload = load("coupon-unknown-code")
    payload["alerts"][0]["status"] = "resolved"
    assert parse_grafana(payload)[0].status == "resolved"


def test_irm_events(catalog):
    payload = load("cache-without-eviction")
    [inc] = parse_grafana_irm(payload, catalog)
    assert inc.external_id == payload["alert_group_id"]
    assert inc.url.endswith(payload["alert_group_id"])
    payload["event"]["type"] = "resolve"
    assert parse_grafana_irm(payload, catalog)[0].status == "resolved"
    payload["event"]["type"] = "acknowledge"
    assert parse_grafana_irm(payload, catalog) == []


def test_goalert_status_and_ignored_types(catalog):
    payload = load("rating-no-reviews")
    [inc] = parse_goalert(payload, catalog)
    assert inc.url == f"http://goalert:8081/alerts/{payload['AlertID']}"
    closed = {**payload, "Type": "AlertStatus", "LogEntry": "Closed by Ketan"}
    assert parse_goalert(closed, catalog)[0].status == "resolved"
    assert parse_goalert({"Type": "Test", "AppName": "GoAlert"}, catalog) == []
    assert parse_goalert({**payload, "Type": "AlertStatus", "LogEntry": "Acknowledged by Ketan"}, catalog) == []


def test_service_alias_resolution(catalog):
    payload = load("rating-no-reviews")
    payload["Meta"] = {}
    payload["Details"] = "no labels here"
    payload["ServiceName"] = "Shop Service"
    assert parse_goalert(payload, catalog)[0].service == "shop-service"


def _jira_issue(labels):
    return {"key": "SHOP-1", "fields": {
        "summary": "Do a thing", "labels": labels, "issuetype": {"name": "Story"},
        "description": {"type": "doc", "content": [
            {"type": "paragraph", "content": [{"type": "text", "text": "First line"}]},
            {"type": "bulletList", "content": [{"type": "listItem", "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": "point"}]}]}]}]},
    }}


def test_jira_label_added_triggers_task():
    payload = {"webhookEvent": "jira:issue_updated", "issue": _jira_issue(["assigned-to-agent"]),
               "changelog": {"items": [{"field": "labels", "fromString": "", "toString": "assigned-to-agent"}]}}
    event = parse_jira(payload, "assigned-to-agent", "https://x.atlassian.net")
    assert event.kind == "task"
    assert event.task.description.startswith("First line")
    assert "- point" in event.task.description
    assert event.task.url == "https://x.atlassian.net/browse/SHOP-1"


def test_jira_unrelated_edit_of_labelled_issue_is_ignored():
    payload = {"webhookEvent": "jira:issue_updated", "issue": _jira_issue(["assigned-to-agent"]),
               "changelog": {"items": [{"field": "summary", "fromString": "a", "toString": "b"}]}}
    assert parse_jira(payload, "assigned-to-agent").kind == "ignore"


def test_jira_comment_event():
    payload = {"webhookEvent": "comment_created", "issue": {"key": "SHOP-1"},
               "comment": {"author": {"displayName": "Asha", "accountId": "u1"}, "body": "yes, 999"}}
    event = parse_jira(payload, "assigned-to-agent", bot_account_id="bot")
    assert (event.kind, event.issue_key, event.author, event.body, event.author_is_bot) == \
        ("comment", "SHOP-1", "Asha", "yes, 999", False)


def test_adf_handles_plain_strings():
    assert adf_to_text("plain") == "plain"
