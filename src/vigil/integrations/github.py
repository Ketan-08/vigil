"""Open pull requests through the GitHub REST API."""

from __future__ import annotations

import logging

import httpx

log = logging.getLogger(__name__)


class GitHub:
    def __init__(self, token: str | None, api_url: str = "https://api.github.com",
                 client: httpx.Client | None = None):
        self.token = token
        self.http = client or httpx.Client(
            base_url=api_url.rstrip("/"),
            headers={"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
                     **({"Authorization": f"Bearer {token}"} if token else {})},
            timeout=30,
        )

    def open_pull_request(self, repo: str, head: str, base: str, title: str, body: str,
                          draft: bool = True, labels: list[str] | None = None) -> str:
        r = self.http.post(f"/repos/{repo}/pulls",
                           json={"title": title, "head": head, "base": base, "body": body, "draft": draft})
        if r.status_code == 422 and draft and "draft" in r.text.lower():
            # Draft PRs are unavailable on some private-repo plans; fall back to a normal PR.
            r = self.http.post(f"/repos/{repo}/pulls", json={"title": title, "head": head, "base": base, "body": body})
        r.raise_for_status()
        pr = r.json()
        if labels:
            try:
                self.http.post(f"/repos/{repo}/issues/{pr['number']}/labels", json={"labels": labels})
            except httpx.HTTPError as exc:  # labels are nice to have
                log.warning("could not label PR: %s", exc)
        return pr["html_url"]
