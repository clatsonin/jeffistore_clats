"""The call plan: split a call into stages and say what happened in each.

Design notes
------------
* A stage is a set of turns, not a fixed time window. Real calls loop back
  ("pricing" can come up twice), so a stage can have several spans.
* Who decides which turn belongs to which stage? Ideally the AI judge, which
  understands what was said. When it isn't available we fall back to keywords
  from the checklist YAML, and the report says "estimated from keywords".
* The keyword fallback scores each AGENT turn against every stage's keywords.
  A customer turn usually belongs to whatever the agent was doing, so it
  inherits the previous turn's stage, unless it clearly starts a new topic
  itself (asks about price, raises an objection, says yes/no).
* Status of a stage comes from facts we already have: did it happen, its
  checks, the flags inside it, and whether it came in the planned order.
"""
from __future__ import annotations

from .checklist import Checklist
from .models import (Call, CheckResult, Flag, JudgeOutput, StagePlan, StageResult,
                     StageSpan, AudioMetrics)

# stages a customer can start by themselves (e.g. "how much does it cost?")
CUSTOMER_CAN_START = {"pricing", "objections", "close"}


# ---------------------------------------------------------------- splitting

def split_by_keywords(call: Call, cl: Checklist) -> dict[str, list[str]]:
    """Return stage_id -> turn ids, using each stage's keywords."""
    order = [s.id for s in cl.stages]
    assigned: dict[str, str] = {}
    prev: str | None = None
    for t in call.turns:
        text = t.text.lower()
        scores = {s.id: sum(k in text for k in s.keywords) for s in cl.stages}
        if t.speaker == "customer":
            scores = {k: v for k, v in scores.items() if k in CUSTOMER_CAN_START}
        elif prev == "pricing" and assigned and _prev_turn(call, t).speaker == "customer":
            scores["pricing"] = scores.get("pricing", 0) + 1   # agent answering a price question
        best = max(scores.values(), default=0)
        if best == 0:
            stage = prev or order[0]
        else:
            tied = [k for k, v in scores.items() if v == best]
            stage = prev if prev in tied else min(tied, key=order.index)
        assigned[t.id] = stage
        prev = stage
    out: dict[str, list[str]] = {}
    for tid, sid in assigned.items():
        out.setdefault(sid, []).append(tid)
    return out


def _prev_turn(call: Call, turn):
    i = next(i for i, t in enumerate(call.turns) if t.id == turn.id)
    return call.turns[i - 1] if i else turn


def split_from_judge(call: Call, cl: Checklist, judge: JudgeOutput) -> dict[str, list[str]]:
    """Use the AI judge's stages, dropping any stage or turn id it made up."""
    known_stage = {s.id for s in cl.stages}
    known_turn = {t.id for t in call.turns}
    out: dict[str, list[str]] = {}
    for r in judge.stages:
        if r.stage_id in known_stage:
            out.setdefault(r.stage_id, []).extend(t for t in r.turn_ids if t in known_turn)
    return {k: sorted(set(v), key=lambda tid: _index(call, tid)) for k, v in out.items() if v}


def _index(call: Call, tid: str) -> int:
    return next(i for i, t in enumerate(call.turns) if t.id == tid)


# ---------------------------------------------------------------- spans + order

def spans_for(call: Call, turn_ids: list[str]) -> list[StageSpan]:
    """Group a stage's turns into runs of consecutive turns -> time spans."""
    idx = sorted(_index(call, t) for t in turn_ids)
    runs: list[list[int]] = []
    for i in idx:
        if runs and i == runs[-1][-1] + 1:
            runs[-1].append(i)
        else:
            runs.append([i])
    return [StageSpan(start=call.turns[r[0]].start, end=max(call.turns[i].end for i in r),
                      turn_ids=[call.turns[i].id for i in r]) for r in runs]


def actual_flow(call: Call, by_stage: dict[str, list[str]], cl: Checklist) -> list[str]:
    """Stage ids in the order they happened, with consecutive repeats collapsed."""
    order = [s.id for s in cl.stages]
    turn_stage: dict[str, str] = {}
    for sid in sorted(by_stage, key=order.index, reverse=True):   # earlier plan stage wins a shared turn
        for tid in by_stage[sid]:
            turn_stage[tid] = sid
    flow: list[str] = []
    for t in call.turns:
        sid = turn_stage.get(t.id)
        if sid and (not flow or flow[-1] != sid):
            flow.append(sid)
    return flow


def order_problems(by_stage: dict[str, list[str]], call: Call, cl: Checklist) -> dict[str, str]:
    """stage_id -> 'came before X' when a stage started before an earlier planned stage."""
    ordered = [s for s in cl.stages if s.ordered]
    first = {s.id: min(_index(call, t) for t in by_stage[s.id]) for s in ordered if s.id in by_stage}
    problems = {}
    for i, s in enumerate(ordered):
        if s.id not in first:
            continue
        later_planned_earlier = [e.name for e in ordered[:i] if e.id in first and first[e.id] > first[s.id]]
        if later_planned_earlier:
            problems[s.id] = "came before " + " and ".join(later_planned_earlier)
    return problems


# ---------------------------------------------------------------- the stage report

def build_plan(call: Call, cl: Checklist, audio: AudioMetrics, checks: list[CheckResult],
               flags: list[Flag], judge: JudgeOutput, sentiment: dict[str, int]) -> StagePlan | None:
    if not cl.stages:
        return None
    by_stage = split_from_judge(call, cl, judge) if judge.stages else {}
    source = "llm" if by_stage else "keywords"
    if not by_stage:
        by_stage = split_by_keywords(call, cl)

    readings = {r.stage_id: r for r in judge.stages}
    out_of_order = order_problems(by_stage, call, cl)
    turns = {t.id: t for t in call.turns}
    results = []
    for s in cl.stages:
        tids = by_stage.get(s.id, [])
        stage_checks = [c for c in checks if c.stage == s.id]
        stage_flags = [f for f in flags if f.turn_id in tids and f.evidence_ok]
        spans = spans_for(call, tids) if tids else []

        reasons: list[str] = []
        if not tids:
            status = "missed" if s.required else "not_needed"
            reasons.append("Never happened in this call." if s.required
                           else "Didn't come up in this call.")
        else:
            failed = [c for c in stage_checks if c.passed is False]
            reasons += [f"Failed: {c.description}" for c in failed]
            reasons += [f"{f.category.replace('_', ' ')} at {f.turn_id}" for f in stage_flags]
            if s.id in out_of_order:
                reasons.append(f"Out of order: {out_of_order[s.id]}")
            r = readings.get(s.id)
            if r and r.quality == "poor":
                reasons.append("AI judge rated this stage poor")
            status = "problems" if reasons else "good"
            pending = [c for c in stage_checks if c.passed is None and c.kind == "llm"]
            if pending and source == "keywords":
                reasons.append(f"{len(pending)} AI check(s) not run yet")

        talk = {"agent": 0.0, "customer": 0.0}
        for tid in tids:
            talk[turns[tid].speaker] += turns[tid].end - turns[tid].start
        moods = [sentiment[t] for t in tids if t in sentiment]
        r = readings.get(s.id)
        results.append(StageResult(
            stage_id=s.id, name=s.name, goal=s.goal, required=s.required, status=status,
            status_reasons=reasons, spans=spans, turn_ids=tids,
            duration=round(sum(sp.end - sp.start for sp in spans), 1),
            agent_share=round(talk["agent"] / sum(talk.values()), 2) if sum(talk.values()) else None,
            out_of_order=out_of_order.get(s.id),
            check_ids=[c.check_id for c in stage_checks], flag_ids=[f.id for f in stage_flags],
            mood_in=moods[0] if moods else None, mood_out=moods[-1] if moods else None,
            quality=r.quality if r else None, note=r.note if r else None,
        ))
    return StagePlan(source=source, expected=[s.id for s in cl.stages if s.ordered],
                     actual=actual_flow(call, by_stage, cl), stages=results)
