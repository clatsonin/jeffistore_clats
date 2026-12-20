from pathlib import Path

from calldoctor import audio
from calldoctor.checklist import evaluate, load_checklist, score
from calldoctor.ingest import load_call
from calldoctor.models import CheckVerdict

CALLS = Path(__file__).resolve().parent.parent / "fixtures" / "calls"


def rule_results(call_id):
    folder = CALLS / call_id
    call = load_call(folder)
    cl = load_checklist(call.call_type)
    res = evaluate(cl, call, audio.analyze(call, folder), [])
    return {r.check_id: r for r in res if r.kind == "rule"}


def test_checklist_loads_with_fingerprint():
    cl = load_checklist("first_call")
    assert cl.fingerprint.startswith(f"v{cl.version}-")
    assert {c.stage for c in cl.checks} <= {s.id for s in cl.stages} | {"overall"}
    assert {c.id for c in cl.llm_checks} >= {"asks_about_shop", "clear_outcome"}


def test_rules_on_good_call():
    r = rule_results("fc_good")
    assert r["intro_10s"].passed and r["reply_latency"].passed and r["no_interruptions"].passed


def test_rules_on_bad_call():
    r = rule_results("fc_bad")
    assert r["intro_10s"].passed is False          # never says Jeffi
    assert r["reply_latency"].passed is False      # 2.8 s and 2.6 s replies
    assert r["no_interruptions"].passed is False
    assert r["no_interruptions"].turn_ids == ["t5"]


def test_score_ignores_unevaluated_checks():
    folder = CALLS / "fc_good"
    call = load_call(folder)
    cl = load_checklist("first_call")
    verdicts = [CheckVerdict(check_id=c.id, passed=True, turn_ids=[], reason="ok") for c in cl.llm_checks]
    assert score(evaluate(cl, call, audio.analyze(call, folder), verdicts)) == 100.0
    # without LLM verdicts those checks are "unknown", not failed
    res = evaluate(cl, call, audio.analyze(call, folder), [])
    assert all(r.passed is None for r in res if r.kind == "llm")
