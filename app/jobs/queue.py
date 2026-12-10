"""Persistent SQLite-backed job queue with leases, retries, deduplication and crash recovery."""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Optional

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database.models import Job
from app.database.session import utcnow


def enqueue(s: Session, kind: str, payload: dict[str, Any] | None = None, dedupe_key: str | None = None,
            delay_seconds: float = 0, max_attempts: int = 5) -> Optional[str]:
    """Add a job. Returns job id, or None if ``dedupe_key`` already exists."""
    if dedupe_key:
        existing = s.scalar(select(Job.id).where(Job.dedupe_key == dedupe_key))
        if existing:
            return None
    job = Job(kind=kind, payload=payload or {}, dedupe_key=dedupe_key, max_attempts=max_attempts,
              run_at=utcnow() + timedelta(seconds=delay_seconds))
    try:
        with s.begin_nested():
            s.add(job)
            s.flush()
    except IntegrityError:
        return None
    return job.id


def claim_next(s: Session, worker_id: str, lease_seconds: int = 60) -> Optional[dict[str, Any]]:
    """Atomically claim the oldest runnable job (compare-and-set on status)."""
    now = utcnow()
    candidates = s.scalars(select(Job.id).where(Job.status == "PENDING", Job.run_at <= now)
                           .order_by(Job.run_at).limit(5)).all()
    for jid in candidates:
        res = s.execute(update(Job).where(Job.id == jid, Job.status == "PENDING").values(
            status="RUNNING", locked_by=worker_id, locked_until=now + timedelta(seconds=lease_seconds),
            attempts=Job.attempts + 1))
        if res.rowcount == 1:
            job = s.get(Job, jid)
            s.refresh(job)
            return {"id": job.id, "kind": job.kind, "payload": job.payload, "attempts": job.attempts,
                    "max_attempts": job.max_attempts}
    return None


def complete(s: Session, job_id: str) -> None:
    s.execute(update(Job).where(Job.id == job_id).values(status="DONE", finished_at=utcnow(),
                                                           locked_by=None, locked_until=None))


def fail(s: Session, job_id: str, error: str, retry_in: float | None = None) -> None:
    job = s.get(Job, job_id)
    if job is None:
        return
    job.last_error = error[:500]
    job.locked_by = None
    job.locked_until = None
    if job.attempts >= job.max_attempts:
        job.status = "DEAD"
        job.finished_at = utcnow()
    else:
        job.status = "PENDING"
        delay = retry_in if retry_in is not None else min(2 ** job.attempts * 5, 600)
        job.run_at = utcnow() + timedelta(seconds=delay)


def recover_stale(s: Session) -> int:
    """Return jobs whose lease expired (e.g. after a crash/restart) to the queue."""
    res = s.execute(update(Job).where(Job.status == "RUNNING", Job.locked_until < utcnow()).values(
        status="PENDING", locked_by=None, locked_until=None))
    return res.rowcount or 0


def purge_finished(s: Session, older_than_days: int = 7) -> int:
    from sqlalchemy import delete
    cutoff = utcnow() - timedelta(days=older_than_days)
    res = s.execute(delete(Job).where(Job.status.in_(("DONE", "DEAD")), Job.finished_at < cutoff))
    return res.rowcount or 0
