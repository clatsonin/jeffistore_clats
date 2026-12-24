"""Every page renders, upload works end to end, and the reactions tree is built.

Claude is replaced by canned answers (no API cost); the background worker runs
for real, so the tests wait for its jobs to finish.
"""
import json
import shutil
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from calldoctor import insights, jobs, llm, pipeline, reactions, store, web
from calldoctor.checklist import load_plan
from calldoctor.models import (JudgeOutput, ReactionReading, StageReading, SuggestOutput,
                               TurnReading)

CALLS = Path(__file__).resolve().parent.parent / "fixtures" / "calls"
IDS = ["fc_good", "fc_bad", "fc_mixed"]


def _no_claude(*a, **k):
    return JudgeOutput(turns=[], flags=[], checks=[], summary="s")


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "db.sqlite")
    monkeypatch.setattr(web, "UPLOADS_DIR", tmp_path / "uploads")
    monkeypatch.setattr(llm, "judge", _no_claude)
    monkeypatch.setattr(llm, "suggest", lambda *a, **k: SuggestOutput(suggestions=[]))
    monkeypatch.setattr(reactions, "_add_llm_insights", lambda tree, cl: None)
    monkeypatch.setattr(insights, "AUTO", False)
    monkeypatch.setattr(insights, "INSIGHTS_DIR", tmp_path / "insights")
    for cid in IDS:
        pipeline.analyze_folder(CALLS / cid, log=lambda *_: None)
    return TestClient(web.app)


def _wait_jobs(timeout=60):
    end = time.time() + timeout
    while any(j.status in ("queued", "running") for j in jobs.JOBS.values()):
        assert time.time() < end, "analysis jobs did not finish"
        time.sleep(0.2)


def test_pages_render(client):
    for url in ["/", "/calls", "/calls?q=busy", "/upload", "/insights", "/plan", "/issues", "/campaigns/new"]:
        assert client.get(url).status_code == 200, url
    assert client.get("/reactions", follow_redirects=False).headers["location"] == "/insights"
    for cid in IDS:
        r = client.get(f"/calls/{cid}")
        assert r.status_code == 200, cid
        assert "Call plan" in r.text and "Turn by turn" in r.text and "Key moments" in r.text
    assert client.get("/audio/fc_bad").headers["content-type"].startswith("audio/")
    assert client.get("/calls/nope").status_code == 404


def test_plan_tab_content(client):
    html = client.get("/calls/fc_bad").text
    assert "Intro missing" in html and "Discovery missing" in html
    assert "How the customer reacted" in html
    assert "No issues yet" in client.get("/calls/fc_good").text   # AI checks pending -> not "Done well"


def test_search_finds_words_in_transcripts(client):
    html = client.get("/calls?q=kettutu").text                     # "after asking" in fc_mixed
    assert "/calls/fc_mixed" in html and "/calls/fc_good" not in html


def test_upload_pairs_files_and_analyses(client):
    files = [("files", ("shop_7.wav", (CALLS / "fc_good" / "call.wav").read_bytes(), "audio/wav")),
             ("files", ("shop_7.json", (CALLS / "fc_good" / "call.json").read_bytes(), "application/json"))]
    r = client.post("/upload", files=files, data={"campaign": "website_proposal", "agent_channel": "left"},
                    follow_redirects=False)
    assert r.status_code == 303
    _wait_jobs()
    rep = client.get("/calls/shop_7")
    assert rep.status_code == 200 and "Timing from audio" in rep.text

    # same name again -> a new id, never overwriting
    client.post("/upload", files=files, data={"campaign": "website_proposal"}, follow_redirects=False)
    _wait_jobs()
    assert client.get("/calls/shop_7-2").status_code == 200


def test_transcript_without_times(client, tmp_path):
    """One channel with both voices + "1. Agent" lines: the times come from the recording."""
    import soundfile as sf

    call = json.loads((CALLS / "fc_good" / "call.json").read_text(encoding="utf-8"))
    x, sr = sf.read(str(CALLS / "fc_good" / "call.wav"))
    sf.write(str(tmp_path / "mono.wav"), x @ [.5, .15], sr)                    # the customer is quieter, as on real calls
    who = {"agent": "Agent", "customer": "Caller"}
    text = "\n".join(f"{i}. {who[t['speaker']]}\n{t['text']}" for i, t in enumerate(call["turns"], 1))
    data = {"campaign": "website_proposal", "pasted": text}
    r = client.post("/upload", data=data)
    assert r.status_code == 400 and "has no times" in r.text                   # nothing to take them from
    files = [("files", ("mono.wav", (tmp_path / "mono.wav").read_bytes(), "audio/wav"))]
    assert client.post("/upload", files=files, data=data, follow_redirects=False).status_code == 303
    _wait_jobs()
    rep = json.loads(Path(store.get_call("mono")["report_path"]).read_text(encoding="utf-8"))
    assert [t["text"] for t in rep["turns"]] == [t["text"] for t in call["turns"]] and rep["audio"]["source"] == "estimated"
    off = [abs(a["start"] - b["start"]) for a, b in zip(rep["turns"], call["turns"])]
    assert max(off) < 1, off
    assert next(c for c in rep["checks"] if c["check_id"] == "no_interruptions")["passed"] is None
    page = client.get("/calls/mono").text
    assert "Timing estimated from the recording" in page and 'id="play"' in page and "not measurable" in page
    assert client.get("/audio/mono").status_code == 200
    # a transcript of some other, much longer call
    r = client.post("/upload", files=files, data=data | {"pasted": "\n".join(["Agent: vanakkam sir", "Caller: haan"] * 60)})
    assert r.status_code == 400 and "stretches of speech" in r.text


def test_upload_audio_only_gives_timing(client):
    files = [("files", ("raw.wav", (CALLS / "fc_bad" / "call.wav").read_bytes(), "audio/wav"))]
    client.post("/upload", files=files, data={"campaign": "website_proposal"}, follow_redirects=False)
    _wait_jobs()
    rep = store.get_call("raw")
    assert rep is not None
    report = json.loads(Path(rep["report_path"]).read_text(encoding="utf-8"))
    kinds = {f["category"] for f in report["flags"]}
    assert "interruption" in kinds and "slow_reply" in kinds   # timing faults found without text
    assert report["plan"] is None and any("No transcript" in w for w in report["warnings"])
    assert client.get("/calls/raw").status_code == 200


def test_upload_rejects_bad_input(client):
    r = client.post("/upload", data={"pasted": "this is not a transcript line", "campaign": "website_proposal"})
    assert r.status_code == 400 and "line 1" in r.text
    r = client.post("/upload", files=[("files", ("x.pdf", b"%PDF", "application/pdf"))],
                    data={"campaign": "website_proposal"})
    assert r.status_code == 400 and "x.pdf" in r.text
    r = client.post("/upload", data={"campaign": "website_proposal"})
    assert r.status_code == 400


def test_upload_pasted_transcript(client):
    text = ("[00:00.5 - 00:05.0] Agent: Vanakkam sir, naan Jeffi Stores-la irundhu pesuren.\n"
            "[00:05.4 - 00:07.0] Customer: Evlo panam aagum?\n")
    r = client.post("/upload", data={"pasted": text, "campaign": "website_proposal", "call_id": "paste test"},
                    follow_redirects=False)
    assert r.status_code == 303
    _wait_jobs()
    assert client.get("/calls/paste_test").status_code == 200


def test_reanalyze(client):
    r = client.post("/calls/fc_good/reanalyze", follow_redirects=False)
    assert r.status_code == 303
    _wait_jobs()
    assert all(j.status == "done" for j in jobs.JOBS.values() if j.call_id == "fc_good")


def test_reactions_tree(client):
    html = client.get("/insights").text
    assert "Questions they asked" in html and "Wants to ask family first" in html
    tree = reactions.build_tree(web.all_reports(), load_plan("website_proposal"), summarize=False)
    pricing = next(s for s in tree.stages if s.stage_id == "pricing")
    asks = next(n for n in pricing.reactions if n.id == "asks_cost")
    assert asks.calls == 2                       # fc_good and fc_mixed ask the price
    assert {u.call_id for u in asks.items} == {"fc_good", "fc_mixed"}
    assert all(u.agent_reply for u in asks.items)


def test_judge_reactions_override_keywords():
    from calldoctor.ingest import load_call
    from calldoctor.stages import build_plan
    from calldoctor import audio

    call = load_call(CALLS / "fc_mixed")
    cl = load_plan("website_proposal")
    m = audio.analyze(call, CALLS / "fc_mixed")
    j = JudgeOutput(turns=[TurnReading(turn_id="t2", translation="x", sentiment=0)],
                    stages=[StageReading(stage_id="intro", turn_ids=["t1", "t2"], quality="ok", note="n"),
                            StageReading(stage_id="pitch", turn_ids=["t3", "t4"], quality="ok", note="n")],
                    reactions=[ReactionReading(turn_id="t2", reaction_id="who_is_calling", is_question=True,
                                               question_en="Who is this?", agent_handled="well"),
                               ReactionReading(turn_id="t4", reaction_id="made_up", is_question=False,
                                               agent_handled="poorly")],
                    flags=[], checks=[], summary="")
    plan = build_plan(call, cl, m, [], [], j, {})
    out = {r.turn_id: r for r in reactions.classify(call, cl, plan, j, [])}
    assert out["t2"].reaction_id == "who_is_calling" and out["t2"].source == "llm"
    assert out["t2"].question_en == "Who is this?"
    assert out["t4"].reaction_id == "other"              # made-up id from the model is not trusted
