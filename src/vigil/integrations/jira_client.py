"""Minimal Jira Cloud REST client: fetch a ticket's full context and post comments."""

from __future__ import annotations

import httpx

from vigil.ingest.jira import task_from_issue
from vigil.models import Task


def _adf(text: str) -> dict:
    """Plain text -> Atlassian Document Format (one paragraph per line, URLs left as text)."""
    paragraphs = []
    for line in text.split("\n"):
        paragraphs.append({"type": "paragraph", "content": [{"type": "text", "text": line}] if line else []})
    return {"type": "doc", "version": 1, "content": paragraphs}


class Jira:
    def __init__(self, base_url: str, email: str, api_token: str, client: httpx.Client | None = None):
        self.base_url = base_url.rstrip("/")
        self.http = client or httpx.Client(base_url=self.base_url, auth=(email, api_token), timeout=30,
                                           headers={"Accept": "application/json"})

    def get_task(self, key: str) -> Task:
        r = self.http.get(f"/rest/api/3/issue/{key}",
                          params={"fields": "summary,description,labels,components,issuetype,comment,issuelinks"})
        r.raise_for_status()
        return task_from_issue(r.json(), self.base_url)

    def comment(self, key: str, text: str) -> None:
        r = self.http.post(f"/rest/api/3/issue/{key}/comment", json={"body": _adf(text)})
        r.raise_for_status()

    def myself(self) -> str | None:
        r = self.http.get("/rest/api/3/myself")
        return r.json().get("accountId") if r.status_code == 200 else None
