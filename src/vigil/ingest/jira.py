"""Jira Cloud webhooks: detect the trigger label being added, and comments on waiting tickets."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from vigil.models import Task, TaskComment


def adf_to_text(node: Any) -> str:
    """Flatten Atlassian Document Format (Jira Cloud's rich text) into plain text."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(adf_to_text(n) for n in node)
    kind = node.get("type")
    if kind == "text":
        return node.get("text", "")
    if kind == "hardBreak":
        return "\n"
    if kind == "mention":
        return "@" + node.get("attrs", {}).get("text", "").lstrip("@")
    inner = adf_to_text(node.get("content", []))
    if kind in ("paragraph", "heading", "codeBlock", "blockquote", "rule"):
        return inner + "\n"
    if kind == "listItem":
        return "- " + inner
    return inner


@dataclass
class JiraEvent:
    kind: str  # "task" | "comment" | "ignore"
    task: Task | None = None
    issue_key: str | None = None
    author: str | None = None
    body: str | None = None
    author_is_bot: bool = False


def task_from_issue(issue: dict[str, Any], base_url: str | None = None) -> Task:
    f = issue.get("fields", {})
    comments = (f.get("comment") or {}).get("comments", [])
    links = []
    for link in f.get("issuelinks", []) or []:
        other = link.get("outwardIssue") or link.get("inwardIssue") or {}
        if other.get("key"):
            links.append(f"{other['key']}: {(other.get('fields') or {}).get('summary', '')}")
    return Task(
        key=issue["key"],
        summary=f.get("summary", ""),
        description=adf_to_text(f.get("description")).strip(),
        issue_type=(f.get("issuetype") or {}).get("name", "Task"),
        labels=list(f.get("labels") or []),
        components=[c.get("name", "") for c in f.get("components") or []],
        comments=[TaskComment(author=(c.get("author") or {}).get("displayName", "unknown"),
                              body=adf_to_text(c.get("body")).strip(), created=c.get("created"))
                  for c in comments],
        linked_issues=links,
        url=f"{base_url.rstrip('/')}/browse/{issue['key']}" if base_url else None,
    )


def parse_jira(payload: dict[str, Any], trigger_label: str, base_url: str | None = None,
               bot_account_id: str | None = None) -> JiraEvent:
    event = payload.get("webhookEvent", "")
    issue = payload.get("issue") or {}
    if event == "comment_created":
        comment = payload.get("comment") or {}
        author = comment.get("author") or {}
        return JiraEvent(
            kind="comment", issue_key=issue.get("key"), author=author.get("displayName", "unknown"),
            body=adf_to_text(comment.get("body")).strip(),
            author_is_bot=bool(bot_account_id and author.get("accountId") == bot_account_id),
        )
    if event not in ("jira:issue_updated", "jira:issue_created"):
        return JiraEvent(kind="ignore")
    labels = (issue.get("fields") or {}).get("labels") or []
    if trigger_label not in labels:
        return JiraEvent(kind="ignore")
    if event == "jira:issue_updated":
        # Only react when the label was *added* in this change, not on every edit of a labelled issue.
        added = False
        for item in (payload.get("changelog") or {}).get("items", []):
            if item.get("field") == "labels":
                before = set((item.get("fromString") or "").split())
                after = set((item.get("toString") or "").split())
                added = trigger_label in after and trigger_label not in before
        if not added:
            return JiraEvent(kind="ignore")
    return JiraEvent(kind="task", task=task_from_issue(issue, base_url), issue_key=issue.get("key"))
