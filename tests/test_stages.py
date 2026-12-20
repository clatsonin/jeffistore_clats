from pathlib import Path

from calldoctor import audio
from calldoctor.checklist import evaluate, load_checklist
from calldoctor.ingest import load_call
from calldoctor.models import JudgeOutput, StageReading
from calldoctor.stages import build_plan, spans_for, split_by_keywords

CALLS = Path(__file__).resolve().parent.parent / "fixtures" / "calls"
EMPTY = JudgeOutput(turns=[], flags=[], checks=[], summary="")


def plan_for(call_id, judge=EMPTY):
    folder = CALLS / call_id
    call = load_call(folder)
    cl = load_checklist(call.call_type)
    m = audio.analyze(call, folder)
    checks = evaluate(cl, call, m, judge.checks)
    from calldoctor.pipeline import merge_flags
    flags = merge_flags(call, judge, m)
    return build_plan(call, cl, m, checks, flags, judge, {})


def test_good_call_follows_the_plan():
    p = plan_for("fc_good")
    assert p.source == "keywords"
    assert p.actual == ["intro", "discovery", "pitch", "pricing", "close"]
    st = {s.stage_id: s for s in p.stages}
    assert st["objections"].status == "not_needed"          # optional, never came up
    assert all(st[s].status == "good" for s in ["intro", "discovery", "pitch", "pricing", "close"])


def test_bad_call_misses_intro_and_discovery():
    st = {s.stage_id: s for s in plan_for("fc_bad").stages}
    assert st["intro"].status == "missed"
    assert st["discovery"].status == "missed"
    assert st["pricing"].status == "problems"               # slow reply inside it
    assert len(st["pitch"].spans) == 2                      # the pitch came back after the objection
    assert st["objections"].turn_ids == ["t4", "t6", "t7", "t8"]


def test_mixed_call_pitches_before_discovery():
    st = {s.stage_id: s for s in plan_for("fc_mixed").stages}
    assert st["pitch"].out_of_order == "came before Discovery"
    assert st["pitch"].status == "problems"
    assert "t9" in st["objections"].turn_ids                # the interruption happened while handling an objection
    assert any("interruption" in r for r in st["objections"].status_reasons)


def test_judge_stages_win_over_keywords_and_made_up_ids_are_dropped():
    judge = EMPTY.model_copy(update={"stages": [
        StageReading(stage_id="intro", turn_ids=["t1", "t2"], quality="good", note="ok"),
        StageReading(stage_id="pitch", turn_ids=["t3", "t99"], quality="poor", note="long"),
        StageReading(stage_id="smalltalk", turn_ids=["t4"], quality="ok", note="?"),
    ]})
    p = plan_for("fc_mixed", judge)
    st = {s.stage_id: s for s in p.stages}
    assert p.source == "llm"
    assert st["pitch"].turn_ids == ["t3"] and st["pitch"].quality == "poor"
    assert "AI judge rated this stage poor" in st["pitch"].status_reasons
    assert "smalltalk" not in st


def test_spans_group_consecutive_turns():
    call = load_call(CALLS / "fc_bad")
    spans = spans_for(call, ["t1", "t2", "t5"])
    assert [s.turn_ids for s in spans] == [["t1", "t2"], ["t5"]]
