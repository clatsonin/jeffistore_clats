"""The job queue: seeing it and stopping jobs."""
import subprocess
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient

from calldoctor import jobs, leads, scraper, store, web


@pytest.fixture(autouse=True)
def own_queue(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "db.sqlite")
    monkeypatch.setattr(jobs, "JOBS", {})


def wait(job, *states, seconds=15):
    end = time.time() + seconds
    while job.status not in states:
        assert time.time() < end, f"{job.call_id} is still {job.status}"
        time.sleep(0.02)


def test_stop_running_and_waiting_jobs():
    ran, told = [], []
    a = jobs.submit_task("a", lambda log: jobs.sleep(60))
    b = jobs.submit_task("b", lambda log: ran.append("b"), on_stop=lambda: told.append("b"))
    c = jobs.submit_task("c", lambda log: ran.append("c"))
    wait(a, "running")
    assert jobs.stop(b.id) and b.status == "stopped" and told == ["b"]
    assert jobs.stop(a.id)
    wait(a, "stopped", seconds=3)
    wait(c, "done")                                  # the next one still gets its turn
    assert ran == ["c"] and not jobs.stop(c.id) and not jobs.stop("nope")


def test_stop_ends_a_program_the_job_waits_for():
    seen = {}

    def work(log):
        seen["p"] = p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        with p, jobs.waiting_for(p):
            seen["ready"] = True
            p.wait()
    job = jobs.submit_task("claude", work)
    while "ready" not in seen:
        time.sleep(0.02)
    jobs.stop(job.id)
    wait(job, "stopped", seconds=8)
    assert seen["p"].poll() is not None


def test_queue_page_and_buttons():
    go = threading.Event()
    a = jobs.submit_task("Reading a.in", lambda log: (log("page 1"), go.wait(10), jobs.check()))
    b = jobs.submit_task("Reading b.in", lambda log: None)
    wait(a, "running")
    c = TestClient(web.app)
    page = c.get("/queue").text
    assert "Reading a.in" in page and "page 1" in page and "Waiting (1)" in page and "Stop all" in page
    assert f"/jobs/{a.id}/stop" in c.get("/leads").text
    r = c.post(f"/jobs/{b.id}/stop", headers={"referer": "http://evil.example//x.in/leads?q=1"}, follow_redirects=False)
    assert r.headers["location"] == "/x.in/leads?q=1" and b.status == "stopped"
    assert "Stopping" in c.post("/jobs/stop").text
    go.set()
    wait(a, "stopped")
    page = c.get("/queue").text
    assert "Nothing is running" in page and "Stop all" not in page
    assert c.post("/jobs/nope/stop").status_code == 404


def test_stop_before_the_browser_opens_is_recorded():
    run = scraper.create_run(scraper.save_site("t", "https://a.invalid"), "", "", 1)

    def work(log):
        jobs.JOBS[job_id[0]].stopping = True         # Stop pressed while it was getting ready
        scraper.run_site(run, log)
    job_id = []
    gate = jobs.submit_task("first", lambda log: jobs.sleep(0.3))
    job = jobs.submit_task("t", work)
    job_id.append(job.id)
    wait(gate, "done")
    wait(job, "stopped", seconds=40)
    assert scraper.get_run(run)["status"] == "stopped"


def test_unfinished_searches_are_marked_after_a_restart():
    run = scraper.create_run(scraper.save_site("t", "https://a.in"), "", "", 1)
    leads.connect().close()
    scraper.clear_stale(), leads.clear_stale()
    assert scraper.get_run(run)["status"] == "stopped" and "closed" in scraper.get_run(run)["error"]
