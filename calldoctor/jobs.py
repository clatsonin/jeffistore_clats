"""Background analysis jobs for the dashboard (uploads and re-analyse).

Design note: one worker thread, jobs kept in memory. Analysis takes seconds to
a minute (mostly the Claude call), so the page shouldn't wait on it; a single
worker keeps calls in order and never hammers the API. If the server restarts,
running jobs are lost, but nothing is half-written: a report is saved only
when its analysis finishes.

Stopping: a waiting job is simply never started. A running one is asked to stop;
the work calls check() between its steps (every log line does too), and a Claude
Code process it's waiting for is ended right away.
"""
from __future__ import annotations

import queue
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional


class Stopped(BaseException):
    """The user pressed Stop. A BaseException, so work that handles every Exception doesn't swallow it."""


@dataclass
class Job:
    id: str
    call_id: str
    folder: str
    kind: str = "analyse"           # analyse (one call) | insights (refresh a campaign) | task (anything else)
    status: str = "queued"          # queued | running | done | failed | stopped
    log: list[str] = field(default_factory=list)
    error: str | None = None
    created: float = field(default_factory=time.time)
    link: Optional[str] = None      # where "Open" goes when it's done (calls: the call page)
    fn: Optional[Callable] = None   # for tasks: fn(log)
    on_stop: Optional[Callable] = None      # called when it's stopped while still waiting
    stopping: bool = False          # Stop was pressed; it ends at its next step
    started: float | None = None
    finished: float | None = None
    proc: Optional[subprocess.Popen] = None     # a program it's waiting for


JOBS: dict[str, Job] = {}
_queue: "queue.Queue[str]" = queue.Queue()
_worker: threading.Thread | None = None
_lock = threading.Lock()
_here = threading.local()           # .job: the job this thread is working on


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


def submit_task(label: str, fn: Callable[[Callable[[str], None]], object], link: str | None = None,
                on_stop: Callable[[], object] | None = None) -> Job:
    """Run fn(log) on the worker, e.g. a lead search; label is what the jobs panel shows."""
    job = Job(id=uuid.uuid4().hex[:10], call_id=label, folder="", kind="task", link=link, fn=fn, on_stop=on_stop)
    JOBS[job.id] = job
    _queue.put(job.id)
    _ensure_worker()
    return job


# ---------------------------------------------------------------- stopping

def check() -> None:
    """Call between steps of long work: raises Stopped if this job was asked to stop. Does nothing outside a job."""
    job = getattr(_here, "job", None)
    if job is not None and job.stopping:
        raise Stopped()


def sleep(seconds: float) -> None:
    """time.sleep that ends early when the job is stopped."""
    end = time.time() + seconds
    while (left := end - time.time()) > 0:
        check()
        time.sleep(min(left, 0.25))
    check()


@contextmanager
def waiting_for(proc: subprocess.Popen):
    """While inside, Stop also ends this program."""
    job = getattr(_here, "job", None)
    if job is None:
        yield
        return
    with _lock:
        job.proc = proc
        late = job.stopping                         # Stop was pressed just before the program started
    if late:
        _kill(proc)
    try:
        yield
    finally:
        with _lock:
            job.proc = None
    check()


def _kill(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    if sys.platform == "win32":                     # also what it started itself
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True)
    else:
        proc.kill()


def stop(job_id: str) -> bool:
    """Stop one job, waiting or running. False if there's nothing to stop."""
    job = JOBS.get(job_id)
    if job is None:
        return False
    with _lock:
        waiting, proc = job.status == "queued", job.proc
        if waiting:
            job.status, job.finished = "stopped", time.time()
            job.log.append("Stopped before it started.")
        elif job.status == "running":
            job.stopping = True
        else:
            return False
    if waiting and job.on_stop:
        job.on_stop()
    if proc is not None:
        _kill(proc)
    return True


def stop_all() -> int:
    """Waiting jobs first, so none of them starts when the running one ends."""
    todo = sorted((j for j in list(JOBS.values()) if j.status in ("queued", "running")), key=lambda j: j.status)
    return sum(stop(j.id) for j in todo)


# ---------------------------------------------------------------- looking at the queue

def pending() -> int:
    return sum(j.status in ("queued", "running") for j in list(JOBS.values()))


def overview() -> dict[str, list[Job]]:
    """Running, waiting (next one first) and the last 30 that ended (newest first)."""
    all_jobs = list(JOBS.values())
    return {"running": [j for j in all_jobs if j.status == "running"],
            "waiting": [j for j in all_jobs if j.status == "queued"],
            "ended": sorted((j for j in all_jobs if j.status not in ("queued", "running")),
                            key=lambda j: j.finished or j.created, reverse=True)[:30]}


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
    while True:
        job_id = _queue.get()
        job = JOBS[job_id]
        with _lock:
            skip = job.status != "queued"           # stopped while it was waiting
            if not skip:
                job.status, job.started = "running", time.time()
        if skip:
            _queue.task_done()
            continue
        _here.job = job

        def log(line: str, job: Job = job) -> None:
            job.log.append(line)
            check()

        try:
            if job.fn is not None:
                if job.fn(log) is False:     # nothing to open: "Open" would lead to an empty list
                    job.link = None
            elif job.kind == "insights":
                from . import insights             # loaded when needed: slow, and searches don't use it
                insights.refresh(job.folder, log=log)
            else:
                from . import insights
                from .pipeline import analyze_folder
                report = analyze_folder(job.folder, log=log)
                if insights.AUTO:                   # every new call updates its campaign's insights
                    submit_insights(report.campaign)
            job.status = "done"
        except Stopped:
            job.log.append("Stopped.")
            job.status = "stopped"
        except Exception as e:                      # shown on the page; the worker keeps going
            job.status, job.error = "failed", f"{type(e).__name__}: {e}"
        finally:
            _here.job, job.stopping, job.finished = None, False, time.time()
            _queue.task_done()
