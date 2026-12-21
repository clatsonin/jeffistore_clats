"""Issues: detection rules, auto-found problems, and the found -> fixed -> verified flow."""
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from calldoctor import insights, issues, llm, pipeline, reactions, store, web
from calldoctor.checklist import load_plan
from calldoctor.models import JudgeOutput, SuggestOutput

CALLS = Path(__file__).resolve().parent.parent / "fixtures" / "calls"


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "db.sqlite")
    monkeypatch.setattr(llm, "judge", lambda *a: JudgeOutput(turns=[], flags=[], checks=[], summary="s"))
    monkeypatch.setattr(llm, "suggest", lambda *a, **k: SuggestOutput(suggestions=[]))
    monkeypatch.setattr(reactions, "_add_llm_insights", lambda tree, cl: None)
    monkeypatch.setattr(insights, "AUTO", False)
    monkeypatch.setattr(insights, "INSIGHTS_DIR", tmp_path / "insights")
    for cid in ["fc_good", "fc_bad", "fc_mixed"]:
        pipeline.analyze_folder(CALLS / cid, log=lambda *_: None)
    return TestClient(web.app)


def _copy_call(src: str, new_id: str) -> Path:
    """A 'new' call with the same content as a fixture (transcript only)."""
    data = json.loads((CALLS / src / "call.json").read_text(encoding="utf-8"))
    data["call_id"] = new_id
    data.pop("audio", None)
    folder = Path(store.DB_PATH).parent / new_id
    folder.mkdir()
    (folder / "call.json").write_text(json.dumps(data), encoding="utf-8")
    return folder


def test_detection_rules(client):
    reps = {r.call_id: r for r in web.all_reports()}
    assert issues.occurrences(reps["fc_bad"], "missed:intro")
    assert not issues.occurrences(reps["fc_good"], "missed:intro")
    assert issues.occurrences(reps["fc_bad"], "flag:interruption")             # any stage
    assert issues.occurrences(reps["fc_mixed"], "flag:interruption@objections")
    assert not issues.occurrences(reps["fc_mixed"], "flag:interruption@intro")
    assert issues.occurrences(reps["fc_mixed"], "order:pitch")
    assert issues.occurrences(reps["fc_bad"], "check:intro_10s")
    assert issues.signatures_in(reps["fc_good"]) == set()                     # the clean call is clean


def test_candidates_skip_tracked_and_rank(client):
    reps = web.all_reports()
    names = web._names(load_plan("website_proposal"))
    cands = issues.find_candidates(reps, names, set())
    sigs = [c.signature for c in cands]
    assert "missed:intro" in sigs and "check:reply_latency" not in sigs       # duplicates of flags dropped
    assert [issues.SEV_RANK[c.severity] for c in cands] == sorted(issues.SEV_RANK[c.severity] for c in cands)
    assert "missed:intro" not in [c.signature for c in issues.find_candidates(reps, names, {"missed:intro"})]


def test_track_then_verify_fix(client, monkeypatch):
    html = client.get("/issues").text
    assert "Intro stage skipped" in html
    r = client.post("/issues/track", data={"signature": "missed:intro"}, follow_redirects=False)
    iid = int(r.headers["location"].rsplit("/", 1)[1])
    assert "Intro stage skipped" not in client.get("/issues").text.split("Problems found")[1]

    page = client.get(f"/issues/{iid}").text
    assert "1 of 3 calls" in page and "fc_bad" in page

    # plan the fix with steps, then ship it
    client.post(f"/issues/{iid}/update", data={"fix": "Open with: Vanakkam, naan Jeffi Stores-la irundhu"})
    client.post(f"/issues/{iid}/tasks", data={"action": "add", "text": "Update prompt"})
    client.post(f"/issues/{iid}/tasks", data={"action": "toggle", "index": 0})
    client.post(f"/issues/{iid}/update", data={"status": "fix_shipped", "verify_calls": 1})
    v = web._issue_views(web.all_reports(), "website_proposal")[0]
    assert v.step == 2 and v.verification == "waiting" and v.tasks[0]["done"]

    # a NEW clean call after the fix -> verified; re-analysing old calls doesn't count
    pipeline.analyze_folder(CALLS / "fc_bad", log=lambda *_: None)
    assert web._issue_views(web.all_reports(), "website_proposal")[0].verification == "waiting"
    pipeline.analyze_folder(_copy_call("fc_good", "after_fix_1"), log=lambda *_: None)
    v = web._issue_views(web.all_reports(), "website_proposal")[0]
    assert v.verification == "verified" and v.step == 3

    # a NEW bad call -> the problem is back
    pipeline.analyze_folder(_copy_call("fc_bad", "after_fix_2"), log=lambda *_: None)
    v = web._issue_views(web.all_reports(), "website_proposal")[0]
    assert v.verification == "back" and v.recurring_after == ["after_fix_2"]
    assert "Still happening" in client.get(f"/issues/{iid}").text

    # reopening clears the ship date; a second ship starts a fresh check
    client.post(f"/issues/{iid}/update", data={"status": "in_progress"})
    assert store.get_issue(iid)["shipped_at"] is None


def test_manual_issue_and_home(client):
    r = client.post("/issues", data={"title": "Agent sounds robotic on numbers", "severity": "low"},
                    follow_redirects=False)
    iid = int(r.headers["location"].rsplit("/", 1)[1])
    assert "isn't linked to a detection rule" in client.get(f"/issues/{iid}").text
    client.post(f"/issues/{iid}/signatures", data={"action": "add", "signature": "flag:slow_reply"})
    assert json.loads(store.get_issue(iid)["signatures"]) == ["flag:slow_reply"]
    home = client.get("/").text
    assert "Agent sounds robotic on numbers" in client.get("/issues").text   # open issues: board + sidebar badge
    assert re.search(r'nav-badge">1<', home)
    client.post(f"/issues/{iid}/delete")
    assert store.get_issue(iid) is None


def test_track_all(client):
    n = len(issues.find_candidates(web.all_reports(), web._names(load_plan("website_proposal")), set()))
    client.post("/issues/track-all")
    assert len(store.list_issues("website_proposal")) == n
    assert "Nothing new" in client.get("/issues").text


def test_auto_issues_grouped_by_claude(client, monkeypatch):
    out = issues.AIIssues(issues=[
        issues.AIIssue(title="Skips the intro and discovery", description="d", severity="high",
                       signatures=["missed:intro", "missed:discovery", "made:up"], fix="f", tasks=["a"]),
        issues.AIIssue(title="Nothing real", description="d", severity="low", signatures=["nope:x"], fix="f", tasks=[])])
    monkeypatch.setattr(llm, "_cached_parse", lambda *a, **k: out)
    insights.refresh("website_proposal", log=lambda *_: None)
    rows = store.list_issues("website_proposal")
    assert [r["title"] for r in rows] == ["Skips the intro and discovery"]      # made-up rules dropped
    assert json.loads(rows[0]["signatures"]) == ["missed:intro", "missed:discovery"] and rows[0]["source"] == "ai"
    assert json.loads(rows[0]["tasks"]) == [{"text": "a", "done": False}]


def test_auto_issues_by_stage_without_claude(client, monkeypatch):
    def no_credits(*a, **k):
        raise RuntimeError("credit balance is too low")
    monkeypatch.setattr(llm, "_cached_parse", no_credits)
    stored = insights.refresh("website_proposal", log=lambda *_: None)
    assert "grouped by stage" in stored.note
    rows = store.list_issues("website_proposal")
    stages = [r["stage"] for r in rows]
    assert len(stages) == len(set(stages))                    # one issue per stage
    tracked = {s for r in rows for s in json.loads(r["signatures"])}
    assert not issues.find_candidates(web.all_reports(), web._names(load_plan("website_proposal")), tracked)
    # a second refresh finds nothing new; deleting an issue keeps it from coming back
    insights.refresh("website_proposal", log=lambda *_: None)
    assert len(store.list_issues("website_proposal")) == len(rows)
    client.post(f"/issues/{rows[0]['id']}/delete")
    insights.refresh("website_proposal", log=lambda *_: None)
    assert len(store.list_issues("website_proposal")) == len(rows) - 1


def test_claude_adds_to_existing_issues_instead_of_duplicating(client, monkeypatch):
    iid = store.create_issue(campaign="website_proposal", title="Skips intro", severity="high", stage="intro",
                             signatures=json.dumps(["missed:intro"]), source="ai")
    seen = {}
    def fake(kind, system, user, schema, effort):
        seen["user"] = user
        return issues.AIIssues(issues=[], additions=[
            issues.AIAddition(issue_id=iid, signatures=["missed:discovery", "made:up"]),
            issues.AIAddition(issue_id=999, signatures=["missed:pricing"])])
    monkeypatch.setattr(llm, "_cached_parse", fake)
    insights.refresh("website_proposal", log=lambda *_: None)
    assert f"issue {iid}: Skips intro" in seen["user"]
    assert json.loads(store.get_issue(iid)["signatures"]) == ["missed:intro", "missed:discovery"]
    assert len(store.list_issues("website_proposal")) == 1
