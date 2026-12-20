"""Domain models shared by the ingest layer, the agents and the pipelines."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


def utcnow() -> datetime:
    return datetime.now(UTC)


class Incident(BaseModel):
    """An alert, normalised from whichever tool sent it."""

    source: Literal["grafana", "grafana_irm", "goalert", "manual"]
    external_id: str
    # Repeated notifications for the same problem share this key, so they collapse into one job.
    dedupe_key: str
    title: str
    status: Literal["firing", "resolved"] = "firing"
    service: str | None = None
    severity: str | None = None
    description: str = ""
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    started_at: datetime | None = None
    url: str | None = None


class TaskComment(BaseModel):
    author: str
    body: str
    created: str | None = None


class Task(BaseModel):
    """A Jira story or task handed to the agent."""

    key: str
    summary: str
    description: str = ""
    issue_type: str = "Task"
    labels: list[str] = Field(default_factory=list)
    components: list[str] = Field(default_factory=list)
    comments: list[TaskComment] = Field(default_factory=list)
    linked_issues: list[str] = Field(default_factory=list)
    url: str | None = None

    @property
    def dedupe_key(self) -> str:
        return f"jira:{self.key}"


class Diagnosis(BaseModel):
    summary: str
    root_cause: str
    category: Literal["code_bug", "config", "infrastructure", "dependency", "unknown"] = "unknown"
    evidence: list[str] = Field(default_factory=list)
    suspected_files: list[str] = Field(default_factory=list)
    confidence: float = 0.0
    fix_possible: bool = False
    recommended_action: str = ""


class FixOutcome(BaseModel):
    success: bool
    summary: str = ""
    branch: str | None = None
    files_changed: list[str] = Field(default_factory=list)
    diff: str = ""
    test_output: str = ""
    tests_passed: bool = False
    attempts: int = 0
    pr_url: str | None = None
    pr_body: str | None = None


class Usage(BaseModel):
    input_tokens: int = 0
    output_tokens: int = 0
    llm_calls: int = 0
    tool_calls: int = 0

    def add(self, other: Usage) -> None:
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.llm_calls += other.llm_calls
        self.tool_calls += other.tool_calls

    def cost_usd(self, price_in: float, price_out: float) -> float:
        return round(self.input_tokens / 1e6 * price_in + self.output_tokens / 1e6 * price_out, 4)


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_FOR_INPUT = "waiting_for_input"
    SUCCEEDED = "succeeded"
    NEEDS_HUMAN = "needs_human"  # finished, but handed back to a person (low confidence, failing tests...)
    FAILED = "failed"  # crashed
    SKIPPED = "skipped"  # e.g. the alert resolved before the agent started

    @property
    def active(self) -> bool:
        return self in (JobStatus.QUEUED, JobStatus.RUNNING, JobStatus.WAITING_FOR_INPUT)


class Job(BaseModel):
    id: int
    kind: Literal["incident", "task"]
    status: JobStatus
    dedupe_key: str
    payload: dict[str, Any]
    state: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] = Field(default_factory=dict)
    error: str | None = None
    thread_ref: str | None = None
    attempts: int = 0
    created_at: datetime
    updated_at: datetime
