"""Chat notifications: Slack and Google Chat, each with threads so a job's updates stay together.

Thread references look like "slack:<channel>:<ts>" or "gchat:<thread name>". When the task agent asks a
question, replies in that thread are routed back to the waiting job (see app.py).
"""

from __future__ import annotations

import logging
from typing import Protocol

import httpx

log = logging.getLogger(__name__)


class Notifier(Protocol):
    name: str

    def post(self, text: str, thread_ref: str | None = None, thread_key: str | None = None) -> str | None: ...


class LogNotifier:
    """Used when no chat tool is configured: messages go to the log."""

    name = "log"

    def __init__(self) -> None:
        self.messages: list[tuple[str | None, str]] = []

    def post(self, text, thread_ref=None, thread_key=None):
        self.messages.append((thread_ref or thread_key, text))
        log.info("[notify %s] %s", thread_ref or thread_key or "-", text.replace("\n", " | ")[:500])
        return thread_ref or (f"log:{thread_key}" if thread_key else None)


class SlackNotifier:
    name = "slack"

    def __init__(self, bot_token: str, channel: str, client: httpx.Client | None = None):
        self.channel = channel
        self.http = client or httpx.Client(base_url="https://slack.com/api",
                                           headers={"Authorization": f"Bearer {bot_token}"}, timeout=15)

    def post(self, text, thread_ref=None, thread_key=None):
        payload = {"channel": self.channel, "text": text, "unfurl_links": False, "mrkdwn": True}
        if thread_ref and thread_ref.startswith("slack:"):
            _, channel, ts = thread_ref.split(":", 2)
            payload.update(channel=channel, thread_ts=ts)
        r = self.http.post("/chat.postMessage", json=payload)
        data = r.json()
        if not data.get("ok"):
            raise RuntimeError(f"Slack error: {data.get('error')}")
        return thread_ref or f"slack:{data['channel']}:{data['ts']}"


class GoogleChatNotifier:
    """Posts through an incoming webhook. threadKey keeps one job's messages in one thread."""

    name = "gchat"

    def __init__(self, webhook_url: str, client: httpx.Client | None = None):
        self.webhook_url = webhook_url
        self.http = client or httpx.Client(timeout=15)

    def post(self, text, thread_ref=None, thread_key=None):
        params = {"messageReplyOption": "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"}
        body: dict = {"text": text}
        if thread_ref and thread_ref.startswith("gchat:"):
            body["thread"] = {"name": thread_ref.split(":", 1)[1]}
        elif thread_key:
            params["threadKey"] = thread_key
        r = self.http.post(self.webhook_url, params=params, json=body)
        r.raise_for_status()
        thread = (r.json().get("thread") or {}).get("name")
        return thread_ref or (f"gchat:{thread}" if thread else None)


class MultiNotifier:
    """Fan out to every configured chat tool and remember each tool's thread for the job."""

    name = "multi"

    def __init__(self, notifiers: list[Notifier]):
        self.notifiers = notifiers or [LogNotifier()]

    def post_all(self, text: str, threads: dict[str, str], thread_key: str) -> dict[str, str]:
        """Post to each notifier, replying in its existing thread if there is one. Returns updated threads."""
        threads = dict(threads)
        for n in self.notifiers:
            try:
                ref = n.post(text, thread_ref=threads.get(n.name), thread_key=thread_key)
                if ref:
                    threads[n.name] = ref
            except Exception as exc:  # chat being down must not fail the job
                log.warning("notifier %s failed: %s", n.name, exc)
        return threads


def build_notifier(settings) -> MultiNotifier:
    notifiers: list[Notifier] = []
    if settings.slack_bot_token and settings.slack_channel:
        notifiers.append(SlackNotifier(settings.slack_bot_token, settings.slack_channel))
    if settings.gchat_webhook_url:
        notifiers.append(GoogleChatNotifier(settings.gchat_webhook_url))
    return MultiNotifier(notifiers)
