"""Prometheus metrics for Vigil itself. Exposed at GET /metrics.

An agent that watches production should be observable too: how many jobs, how long they take, how
often they end in a PR versus a hand-off to a human, and what they cost in tokens.
"""

from prometheus_client import Counter, Gauge, Histogram

EVENTS_RECEIVED = Counter(
    "vigil_events_received_total", "Webhook events received", ["source", "outcome"]
)
JOBS_FINISHED = Counter("vigil_jobs_finished_total", "Jobs finished", ["kind", "status"])
JOB_DURATION = Histogram(
    "vigil_job_duration_seconds",
    "Wall-clock time per job run",
    ["kind"],
    buckets=(5, 15, 30, 60, 120, 300, 600, 1200, 1800),
)
LLM_TOKENS = Counter("vigil_llm_tokens_total", "LLM tokens used", ["direction"])
TOOL_CALLS = Counter("vigil_tool_calls_total", "Tool calls made by agents", ["tool", "outcome"])
PRS_OPENED = Counter("vigil_pull_requests_opened_total", "Pull requests opened", ["kind"])
QUEUE_DEPTH = Gauge("vigil_queue_depth", "Jobs waiting in the queue")
