"""Worker threads: take jobs from the queue and run the matching pipeline."""

from __future__ import annotations

import logging
import threading
import time
import traceback

from vigil.metrics import JOB_DURATION, JOBS_FINISHED, QUEUE_DEPTH
from vigil.models import Job, JobStatus
from vigil.pipeline.context import PipelineContext
from vigil.pipeline.incident import run_incident
from vigil.pipeline.task import run_task_job

log = logging.getLogger(__name__)

PIPELINES = {"incident": run_incident, "task": run_task_job}


def process_job(ctx: PipelineContext, job: Job) -> Job:
    started = time.time()
    log.info("job %s (%s) started", job.id, job.kind)
    try:
        status, result = PIPELINES[job.kind](ctx, job)
        error = None
    except Exception as exc:
        log.exception("job %s crashed", job.id)
        status, result, error = JobStatus.FAILED, {}, f"{type(exc).__name__}: {exc}"
        ctx.store.add_event(job.id, "error", traceback.format_exc()[-3000:])
        threads = ctx.store.get(job.id).state.get("threads", {})
        ctx.notifier.post_all(f":rotating_light: Vigil job #{job.id} failed: {error}", threads, f"vigil-job-{job.id}")
    if status != JobStatus.WAITING_FOR_INPUT:
        merged = {**ctx.store.get(job.id).result, **result}
        job = ctx.store.update(job.id, status=status, result=merged, error=error)
        if not ctx.settings.dry_run:
            ctx.cleanup_workspace(job.id)
    else:
        job = ctx.store.update(job.id, status=status)
    ctx.store.add_event(job.id, "status", status.value)
    JOBS_FINISHED.labels(job.kind, status.value).inc()
    JOB_DURATION.labels(job.kind).observe(time.time() - started)
    log.info("job %s finished: %s in %.1fs", job.id, status.value, time.time() - started)
    return job


class Worker:
    def __init__(self, ctx: PipelineContext, threads: int = 2, poll_seconds: float = 1.0):
        self.ctx = ctx
        self.n_threads = threads
        self.poll_seconds = poll_seconds
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        requeued = self.ctx.store.requeue_stuck()
        if requeued:
            log.warning("re-queued %d jobs interrupted by a restart", requeued)
        for i in range(self.n_threads):
            t = threading.Thread(target=self._loop, name=f"vigil-worker-{i}", daemon=True)
            t.start()
            self._threads.append(t)

    def stop(self, timeout: float = 5) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(timeout)

    def _loop(self) -> None:
        while not self._stop.is_set():
            QUEUE_DEPTH.set(self.ctx.store.queue_depth())
            job = self.ctx.store.claim_next()
            if job is None:
                self._stop.wait(self.poll_seconds)
                continue
            process_job(self.ctx, job)
