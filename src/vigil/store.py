"""A small durable job queue on SQLite.

Why SQLite and not Redis/RabbitMQ? Vigil runs as a single service, jobs are minutes long and few per
hour, and SQLite gives durability (jobs survive a restart) with zero extra infrastructure. The Store
interface is narrow, so swapping in Postgres or a broker later only touches this file.

Guarantees:
  * Dedupe: while a job with the same dedupe_key is active (queued/running/waiting), new events for
    that key are attached to it instead of creating a new job. An alert storm becomes one job.
  * Atomic claim: claim_next() moves one queued job to running inside a write transaction, so two
    worker threads never pick the same job.
  * Crash recovery: on startup, jobs stuck in "running" (the process died mid-job) are re-queued.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from vigil.models import Job, JobStatus

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    status      TEXT NOT NULL,
    dedupe_key  TEXT NOT NULL,
    payload     TEXT NOT NULL,
    state       TEXT NOT NULL DEFAULT '{}',
    result      TEXT NOT NULL DEFAULT '{}',
    error       TEXT,
    thread_ref  TEXT,
    attempts    INTEGER NOT NULL DEFAULT 0,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, id);
CREATE INDEX IF NOT EXISTS idx_jobs_dedupe ON jobs(dedupe_key, status);
CREATE INDEX IF NOT EXISTS idx_jobs_thread ON jobs(thread_ref);

CREATE TABLE IF NOT EXISTS job_events (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id     INTEGER NOT NULL,
    kind       TEXT NOT NULL,
    message    TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_job ON job_events(job_id, id);

-- A job can have one chat thread per tool (Slack, Google Chat...). Replies in any of them resume it.
CREATE TABLE IF NOT EXISTS job_threads (
    job_id     INTEGER NOT NULL,
    thread_ref TEXT NOT NULL,
    PRIMARY KEY (job_id, thread_ref)
);
CREATE INDEX IF NOT EXISTS idx_threads_ref ON job_threads(thread_ref);
"""

_ACTIVE = (JobStatus.QUEUED.value, JobStatus.RUNNING.value, JobStatus.WAITING_FOR_INPUT.value)


def _now() -> str:
    return datetime.now(UTC).isoformat()


class Store:
    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)

    # -- helpers -----------------------------------------------------------------------------------
    def _row_to_job(self, row: sqlite3.Row) -> Job:
        return Job(
            id=row["id"],
            kind=row["kind"],
            status=JobStatus(row["status"]),
            dedupe_key=row["dedupe_key"],
            payload=json.loads(row["payload"]),
            state=json.loads(row["state"]),
            result=json.loads(row["result"]),
            error=row["error"],
            thread_ref=row["thread_ref"],
            attempts=row["attempts"],
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    # -- writes -------------------------------------------------------------------------------------
    def enqueue(self, kind: str, dedupe_key: str, payload: dict[str, Any]) -> tuple[Job, bool]:
        """Create a job unless an active one exists for dedupe_key. Returns (job, created)."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    f"SELECT * FROM jobs WHERE dedupe_key = ? AND status IN ({','.join('?' * len(_ACTIVE))}) "
                    "ORDER BY id DESC LIMIT 1",
                    (dedupe_key, *_ACTIVE),
                ).fetchone()
                if row is not None:
                    self._conn.execute("COMMIT")
                    self.add_event(row["id"], "duplicate", "Duplicate notification attached to this job")
                    return self._row_to_job(row), False
                now = _now()
                cur = self._conn.execute(
                    "INSERT INTO jobs(kind, status, dedupe_key, payload, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (kind, JobStatus.QUEUED.value, dedupe_key, json.dumps(payload, default=str), now, now),
                )
                job_id = cur.lastrowid
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        self.add_event(job_id, "queued", f"{kind} job queued")
        return self.get(job_id), True

    def claim_next(self) -> Job | None:
        """Atomically move the oldest queued job to running and return it."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT id FROM jobs WHERE status = ? ORDER BY id LIMIT 1", (JobStatus.QUEUED.value,)
                ).fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    return None
                self._conn.execute(
                    "UPDATE jobs SET status = ?, attempts = attempts + 1, updated_at = ? WHERE id = ?",
                    (JobStatus.RUNNING.value, _now(), row["id"]),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return self.get(row["id"])

    def update(self, job_id: int, **fields: Any) -> Job:
        allowed = {"status", "state", "result", "error", "thread_ref"}
        sets, values = [], []
        for key, value in fields.items():
            if key not in allowed:
                raise ValueError(f"cannot update field {key}")
            if key in ("state", "result"):
                value = json.dumps(value, default=str)
            if isinstance(value, JobStatus):
                value = value.value
            sets.append(f"{key} = ?")
            values.append(value)
        sets.append("updated_at = ?")
        values.append(_now())
        with self._lock:
            self._conn.execute(f"UPDATE jobs SET {', '.join(sets)} WHERE id = ?", (*values, job_id))
        return self.get(job_id)

    def requeue_stuck(self) -> int:
        """Called at startup: jobs left 'running' by a crash go back to the queue."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE jobs SET status = ?, updated_at = ? WHERE status = ?",
                (JobStatus.QUEUED.value, _now(), JobStatus.RUNNING.value),
            )
            return cur.rowcount

    def skip_if_queued(self, dedupe_key: str, reason: str) -> Job | None:
        """An alert resolved before work started: skip the queued job instead of investigating."""
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE dedupe_key = ? AND status = ? ORDER BY id DESC LIMIT 1",
                (dedupe_key, JobStatus.QUEUED.value),
            ).fetchone()
            if row is None:
                return None
            self._conn.execute(
                "UPDATE jobs SET status = ?, error = ?, updated_at = ? WHERE id = ?",
                (JobStatus.SKIPPED.value, reason, _now(), row["id"]),
            )
        self.add_event(row["id"], "skipped", reason)
        return self.get(row["id"])

    def add_event(self, job_id: int, kind: str, message: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO job_events(job_id, kind, message, created_at) VALUES (?, ?, ?, ?)",
                (job_id, kind, message[:4000], _now()),
            )

    # -- reads --------------------------------------------------------------------------------------
    def get(self, job_id: int) -> Job:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        return self._row_to_job(row)

    def add_threads(self, job_id: int, thread_refs: list[str]) -> None:
        with self._lock:
            for ref in thread_refs:
                self._conn.execute("INSERT OR IGNORE INTO job_threads(job_id, thread_ref) VALUES (?, ?)",
                                   (job_id, ref))
            if thread_refs:
                self._conn.execute("UPDATE jobs SET thread_ref = COALESCE(thread_ref, ?) WHERE id = ?",
                                   (thread_refs[0], job_id))

    def find_waiting_by_thread(self, thread_ref: str) -> Job | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT j.* FROM jobs j JOIN job_threads t ON t.job_id = j.id "
                "WHERE t.thread_ref = ? AND j.status = ? ORDER BY j.id DESC LIMIT 1",
                (thread_ref, JobStatus.WAITING_FOR_INPUT.value),
            ).fetchone()
        return self._row_to_job(row) if row else None

    def queue_depth(self) -> int:
        with self._lock:
            return self._conn.execute("SELECT COUNT(*) FROM jobs WHERE status = ?",
                                      (JobStatus.QUEUED.value,)).fetchone()[0]

    def find_waiting_by_dedupe(self, dedupe_key: str) -> Job | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM jobs WHERE dedupe_key = ? AND status = ? ORDER BY id DESC LIMIT 1",
                (dedupe_key, JobStatus.WAITING_FOR_INPUT.value),
            ).fetchone()
        return self._row_to_job(row) if row else None

    def list_recent(self, limit: int = 50) -> list[Job]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [self._row_to_job(r) for r in rows]

    def events(self, job_id: int) -> list[dict[str, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT kind, message, created_at FROM job_events WHERE job_id = ? ORDER BY id", (job_id,)
            ).fetchall()
        return [dict(r) for r in rows]
