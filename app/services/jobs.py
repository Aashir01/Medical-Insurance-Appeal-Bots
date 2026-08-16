"""Durable, database-backed job queue.

Replaces FastAPI ``BackgroundTasks``, which runs work in the web process: a
deploy or crash mid-pipeline left an appeal stuck in ``processing`` forever with
no retry and no way to notice.

A table rather than Redis/Celery, deliberately:
  * one less piece of infrastructure to run under a BAA,
  * the job payload carries identifiers only, so PHI never leaves Postgres,
  * volumes here are tens of jobs per clinic per day, not thousands per second.

Claiming is done with a conditional UPDATE, so several workers can poll the same
table without double-processing a job.
"""

from __future__ import annotations

import logging
import os
import socket
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import Callable

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db import SessionLocal
from app.models import Job, JobStatus

logger = logging.getLogger(__name__)

#: kind -> handler. Handlers take (db, payload) and must be idempotent: a job
#: can run twice if a worker dies after committing work but before marking done.
_HANDLERS: dict[str, Callable[[Session, dict], None]] = {}


def handler(kind: str):
    def decorate(fn: Callable[[Session, dict], None]):
        _HANDLERS[kind] = fn
        return fn

    return decorate


def worker_identity() -> str:
    return f"{socket.gethostname()}:{os.getpid()}"


def enqueue(
    db: Session,
    kind: str,
    payload: dict | None = None,
    *,
    clinic_id: str | None = None,
    run_after: datetime | None = None,
    max_attempts: int = 3,
    dedupe_key: str | None = None,
) -> Job | None:
    """Queue a job. Returns None when `dedupe_key` matches pending work.

    The caller is responsible for committing -- enqueueing inside the same
    transaction as the state change it describes is what makes the pair atomic.
    """
    if kind not in _HANDLERS:
        raise ValueError(f"No handler registered for job kind '{kind}'")

    if dedupe_key:
        existing = db.execute(
            select(Job).where(
                Job.dedupe_key == dedupe_key,
                Job.status.in_([JobStatus.queued, JobStatus.running]),
            )
        ).scalars().first()
        if existing:
            return None

    job = Job(
        clinic_id=clinic_id,
        kind=kind,
        payload=payload or {},
        run_after=run_after or datetime.now(timezone.utc),
        max_attempts=max_attempts,
        dedupe_key=dedupe_key,
    )
    db.add(job)
    return job


def reclaim_stalled(db: Session) -> int:
    """Return jobs from dead workers to the queue.

    This is what makes a mid-run crash recoverable rather than terminal.
    """
    timeout = get_settings().job_lock_timeout_seconds
    cutoff = datetime.now(timezone.utc) - timedelta(seconds=timeout)
    result = db.execute(
        update(Job)
        .where(Job.status == JobStatus.running, Job.locked_at < cutoff)
        .values(status=JobStatus.queued, locked_at=None, locked_by=None)
    )
    db.commit()
    count = result.rowcount or 0
    if count:
        logger.warning("Reclaimed %d stalled job(s) from dead workers", count)
    return count


def claim_one(db: Session, worker: str) -> Job | None:
    """Atomically claim the oldest runnable job."""
    now = datetime.now(timezone.utc)
    candidates = db.execute(
        select(Job.id)
        .where(Job.status == JobStatus.queued, Job.run_after <= now)
        .order_by(Job.run_after, Job.created_at)
        .limit(10)
    ).scalars().all()

    for job_id in candidates:
        # The status predicate makes this a compare-and-swap: only one worker's
        # UPDATE can match, so the loser simply tries the next candidate.
        result = db.execute(
            update(Job)
            .where(Job.id == job_id, Job.status == JobStatus.queued)
            .values(
                status=JobStatus.running,
                locked_at=now,
                locked_by=worker,
                attempts=Job.attempts + 1,
            )
        )
        db.commit()
        if result.rowcount:
            return db.get(Job, job_id)
    return None


def run_job(db: Session, job: Job) -> None:
    """Execute one claimed job, recording success or scheduling a retry."""
    fn = _HANDLERS.get(job.kind)
    if fn is None:
        job.status = JobStatus.failed
        job.last_error = f"No handler registered for '{job.kind}'"
        job.finished_at = datetime.now(timezone.utc)
        db.commit()
        return

    try:
        fn(db, job.payload or {})
    except Exception as exc:  # noqa: BLE001 - the queue must survive any handler
        db.rollback()
        # Log the type and message, not the traceback body: a pipeline traceback
        # can contain document text, which is PHI.
        logger.error("Job %s (%s) failed: %s: %s", job.id, job.kind, type(exc).__name__, exc)
        logger.debug("Job %s traceback:\n%s", job.id, traceback.format_exc())

        job = db.get(Job, job.id)  # refresh after rollback
        if job is None:
            return
        job.last_error = f"{type(exc).__name__}: {exc}"[:2000]
        if job.attempts >= job.max_attempts:
            job.status = JobStatus.failed
            job.finished_at = datetime.now(timezone.utc)
        else:
            # Exponential backoff: 30s, 2m, 8m...
            delay = 30 * (4 ** (job.attempts - 1))
            job.status = JobStatus.queued
            job.run_after = datetime.now(timezone.utc) + timedelta(seconds=delay)
            job.locked_at = None
            job.locked_by = None
        db.commit()
        return

    job = db.get(Job, job.id)
    if job is not None:
        job.status = JobStatus.succeeded
        job.finished_at = datetime.now(timezone.utc)
        job.locked_at = None
        job.locked_by = None
        db.commit()


def drain(db: Session, limit: int = 100) -> int:
    """Run queued jobs until the queue is empty. Used by tests and the CLI."""
    worker = worker_identity()
    processed = 0
    while processed < limit:
        job = claim_one(db, worker)
        if job is None:
            break
        run_job(db, job)
        processed += 1
    return processed


def run_forever(poll_seconds: float | None = None) -> None:  # pragma: no cover - loop
    """Worker entrypoint: `python -m app.worker`."""
    settings = get_settings()
    poll = poll_seconds or settings.worker_poll_seconds
    worker = worker_identity()
    logger.info("Job worker %s started (poll=%.1fs)", worker, poll)

    last_reclaim = 0.0
    while True:
        try:
            now = time.monotonic()
            if now - last_reclaim > 60:
                with SessionLocal() as db:
                    reclaim_stalled(db)
                last_reclaim = now

            with SessionLocal() as db:
                job = claim_one(db, worker)
                if job is None:
                    time.sleep(poll)
                    continue
                logger.info("Running job %s (%s) attempt %d", job.id, job.kind, job.attempts)
                run_job(db, job)
        except KeyboardInterrupt:
            logger.info("Job worker stopping")
            return
        except Exception:  # noqa: BLE001 - the loop itself must never die
            logger.exception("Worker loop error; backing off")
            time.sleep(min(poll * 5, 30))
