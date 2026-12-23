"""Background analysis jobs for the dashboard (uploads and re-analyse).

Design note: one worker thread, jobs kept in memory. Analysis takes seconds to
a minute (mostly the Claude call), so the page shouldn't wait on it; a single
worker keeps calls in order and never hammers the API. If the server restarts,
running jobs are lost, but nothing is half-written: a report is saved only
when its analysis finishes.
"""
from __future__ import annotations

import queue
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional


@dataclass
class Job:
    id: str
    call_id: str
    folder: str
    kind: str = "analyse"           # analyse (one call) | insights (refresh a campaign) | task (anything else)
    status: str = "queued"          # queued | running | done | failed
    log: list[str] = field(default_factory=list)
    error: str | None = None
    created: float = field(default_factory=time.time)
    link: Optional[str] = None      # where "Open" goes when it's done (calls: the call page)
    fn: Optional[Callable] = None   # for tasks: fn(log)


JOBS: dict[str, Job] = {}
_queue: "queue.Queue[str]" = queue.Queue()
_worker: threading.Thread | None = None
_lock = threading.Lock()


def submit(call_id: str, folder: Path) -> Job:
    job = Job(id=uuid.uuid4().hex[:10], call_id=call_id, folder=str(folder))
    JOBS[job.id] = job
    _queue.put(job.id)
    _ensure_worker()
    return job


def submit_insights(campaign: str) -> Job:
    """Refresh a campaign's insights and issues; one queued refresh per campaign is enough."""
    for j in JOBS.values():
        if j.kind == "insights" and j.folder == campaign and j.status == "queued":
            return j
    job = Job(id=uuid.uuid4().hex[:10], call_id=f"Insights: {campaign}", folder=campaign, kind="insights")
    JOBS[job.id] = job
    _queue.put(job.id)
    _ensure_worker()
    return job


def submit_task(label: str, fn: Callable[[Callable[[str], None]], object], link: str | None = None) -> Job:
    """Run fn(log) on the worker, e.g. a lead search; label is what the jobs panel shows."""
    job = Job(id=uuid.uuid4().hex[:10], call_id=label, folder="", kind="task", link=link, fn=fn)
    JOBS[job.id] = job
    _queue.put(job.id)
    _ensure_worker()
    return job


def active() -> list[Job]:
    """Jobs still queued/running, plus ones that finished in the last 10 minutes."""
    now = time.time()
    return sorted((j for j in JOBS.values()
                   if j.status in ("queued", "running") or now - j.created < 600),
                  key=lambda j: j.created, reverse=True)


def _ensure_worker() -> None:
    global _worker
    with _lock:
        if _worker is None or not _worker.is_alive():
            _worker = threading.Thread(target=_run, daemon=True, name="calldoctor-jobs")
            _worker.start()


def _run() -> None:
    from . import insights
    from .pipeline import analyze_folder

    while True:
        job = JOBS[_queue.get()]
        job.status = "running"
        try:
            if job.fn is not None:
                if job.fn(job.log.append) is False:     # nothing to open: "Open" would lead to an empty list
                    job.link = None
            elif job.kind == "insights":
                insights.refresh(job.folder, log=job.log.append)
            else:
                report = analyze_folder(job.folder, log=job.log.append)
                if insights.AUTO:                   # every new call updates its campaign's insights
                    submit_insights(report.campaign)
            job.status = "done"
        except Exception as e:                      # shown on the page; the worker keeps going
            job.status, job.error = "failed", f"{type(e).__name__}: {e}"
        finally:
            _queue.task_done()
