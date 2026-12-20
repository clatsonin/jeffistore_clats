"""The whole pipeline with Claude replaced by a canned answer (no API cost)."""
from pathlib import Path

import pytest

from calldoctor import llm, pipeline, store
from calldoctor.models import (CheckVerdict, JudgeFlag, JudgeOutput, Suggestion,
                               SuggestOutput, TurnReading)

CALLS = Path(__file__).resolve().parent.parent / "fixtures" / "calls"


def test_evidence_check():
    text = "Sir, naan ippo kadaila busy-a irukken. Customer nikkuraanga."
    assert llm.check_evidence("ippo kadaila busy-a irukken", text)
    assert llm.check_evidence("IPPO kadaila, busy-a irukken!", text)      # case/punctuation
    assert not llm.check_evidence("romba nandri sir", text)               # made-up quote
    assert not llm.check_evidence("", text)


@pytest.fixture
def fake_claude(monkeypatch, tmp_path):
    monkeypatch.setattr(pipeline, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "db.sqlite")
    calls = {}

    def judge(call, audio, cl):
        calls["judge_prompt"] = llm.render_transcript(call, audio)
        return JudgeOutput(
            turns=[TurnReading(turn_id=t.id, translation=f"EN {t.id}", sentiment=-1 if t.speaker == "customer" else 0)
                   for t in call.turns],
            flags=[
                JudgeFlag(turn_id="t1", category="stiff_or_formal", severity="high",
                          quote="vaadikkaiyaalare", translation="dear customer",
                          explanation="Formal written Tamil."),
                JudgeFlag(turn_id="t5", category="ignored_customer", severity="high",
                          quote="this quote is invented", translation="-",
                          explanation="Ignores 'I am busy'."),
                JudgeFlag(turn_id="t99", category="other", severity="low",
                          quote="x", translation="x", explanation="Bad turn id."),
            ],
            checks=[CheckVerdict(check_id=c.id, passed=False, turn_ids=["t3"], reason="no")
                    for c in cl.llm_checks],
            summary="Bad call.")

    def suggest(call, flags, checks, agent_prompt=None, goal=""):
        calls["suggest_flags"] = [f.id for f in flags]
        return SuggestOutput(suggestions=[Suggestion(
            flag_ids=["f1"], target="opening_line", change="Change the opening line to: ...",
            example_tanglish="Vanakkam sir, naan Priya, Jeffi Stores la irundhu", rationale="r")])

    monkeypatch.setattr(llm, "judge", judge)
    monkeypatch.setattr(llm, "suggest", suggest)
    return calls


def test_pipeline_with_fake_judge(fake_claude):
    r = pipeline.analyze_folder(CALLS / "fc_bad", log=lambda *_: None)

    # audio facts reach the judge's prompt
    assert "Agent started talking 0.9s" in fake_claude["judge_prompt"]
    assert "customer voice: pitch" in fake_claude["judge_prompt"]

    llm_flags = {f.category: f for f in r.flags if f.source == "llm"}
    assert llm_flags["stiff_or_formal"].evidence_ok
    assert not llm_flags["ignored_customer"].evidence_ok   # invented quote caught
    assert llm_flags["other"].turn_id is None              # unknown turn id caught
    assert [f.id for f in r.flags] == [f"f{i}" for i in range(1, len(r.flags) + 1)]
    assert len([f for f in r.flags if f.source == "audio"]) == 3

    # flags with bad evidence are not sent on to the fix suggester
    bad = {f.id for f in r.flags if not f.evidence_ok}
    assert bad and not bad & set(fake_claude["suggest_flags"])

    assert r.score == 0 and not r.warnings
    assert set(r.sentiment) == {t.id for t in r.turns if t.speaker == "customer"}
    assert r.versions["model"] == llm.MODEL
    assert store.get_call("fc_bad")["score"] == 0
