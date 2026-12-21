"""Run every stage on one call and save the report.

  ingest -> audio metrics -> Claude judge -> checklist + score -> merged flags
         -> Claude fix suggestions -> data/reports/<call_id>.json + SQLite index
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import anthropic

from . import audio as audio_stage
from . import llm, reactions as reactions_stage, store
from .checklist import evaluate, load_plan, score
from .ingest import load_call
from .models import Flag, JudgeOutput, Report, SuggestOutput
from .stages import build_plan

REPORTS_DIR = Path(__file__).resolve().parent.parent / "data" / "reports"
AUDIO_SEVERITY = {"interruption": "medium", "slow_reply": "low", "long_silence": "low"}


class _NoTranscript(Exception):
    pass


def merge_flags(call, judge_out, metrics) -> list[Flag]:
    turns = {t.id: t for t in call.turns}
    flags: list[Flag] = []
    for jf in judge_out.flags:
        t = turns.get(jf.turn_id)
        flags.append(Flag(
            id="", source="llm", turn_id=jf.turn_id if t else None,
            start=t.start if t else 0.0, end=t.end if t else 0.0,
            category=jf.category, severity=jf.severity, quote=jf.quote,
            translation=jf.translation, explanation=jf.explanation,
            evidence_ok=bool(t) and llm.check_evidence(jf.quote, t.text),
        ))
    for e in metrics.events:
        flags.append(Flag(
            id="", source="audio", turn_id=e.turn_id, start=e.start, end=e.end,
            category=e.kind, severity="medium" if e.value > 2 * audio_stage.SLOW_REPLY
            and e.kind == "slow_reply" else AUDIO_SEVERITY[e.kind],
            explanation=e.detail,
        ))
    flags.sort(key=lambda f: (f.start, f.source))
    for i, f in enumerate(flags, 1):
        f.id = f"f{i}"
    return flags


def analyze_folder(folder: str | Path, agent_prompt: str | None = None, log=print) -> Report:
    folder = Path(folder).resolve()
    call = load_call(folder)
    log(f"[{call.call_id}] {len(call.turns)} turns, campaign {call.campaign}")

    metrics = audio_stage.analyze(call, folder)
    log(f"[{call.call_id}] audio ({metrics.source}): {len(metrics.events)} events, "
        f"agent talk {metrics.talk_ratio_agent:.0%}, p90 reply {metrics.p90_agent_delay}s")

    cl = load_plan(call.campaign)
    warnings: list[str] = []
    has_text = any(t.text.strip() for t in call.turns)
    log(f"[{call.call_id}] judging with {llm.MODEL} ...")
    try:
        if not has_text:
            raise _NoTranscript()
        j = llm.judge(call, metrics, cl)
    except _NoTranscript:
        warnings.append("No transcript, so this report covers timing only (slow replies, talking "
                        "over the customer, silences). Upload a transcript to get the AI judge, stages and reactions.")
        j = JudgeOutput(turns=[], flags=[], checks=[], summary="(audio only - timing analysis)")
    except (anthropic.APIError, llm.AIUnavailable) as e:
        # Degrade instead of failing: audio flags and rule checks still stand on their own.
        msg = getattr(e, "message", str(e))
        warnings.append(f"LLM judge unavailable, so this report has only audio flags and rule checks: {msg}")
        log(f"[{call.call_id}] WARNING: {warnings[-1]}")
        j = JudgeOutput(turns=[], flags=[], checks=[], summary="(LLM judge unavailable - partial report)")
    checks = evaluate(cl, call, metrics, j.checks)
    flags = merge_flags(call, j, metrics)
    bad_evidence = [f.id for f in flags if not f.evidence_ok]
    log(f"[{call.call_id}] {len(flags)} flags"
        + (f" ({len(bad_evidence)} with quotes not found in the turn: {bad_evidence})" if bad_evidence else ""))

    sug = SuggestOutput(suggestions=[])
    if not warnings:
        log(f"[{call.call_id}] writing fix suggestions ...")
        try:
            sug = llm.suggest(call, [f for f in flags if f.evidence_ok], checks, agent_prompt, goal=cl.goal)
        except (anthropic.APIError, llm.AIUnavailable) as e:
            warnings.append(f"Fix suggestions unavailable: {getattr(e, 'message', e)}")

    customer_ids = {t.id for t in call.turns if t.speaker == "customer"}
    sentiment = {r.turn_id: r.sentiment for r in j.turns if r.turn_id in customer_ids}
    plan = build_plan(call, cl, metrics, checks, flags, j, sentiment) if has_text else None
    if plan:
        log(f"[{call.call_id}] stages ({plan.source}): {' > '.join(plan.actual)}")
    reactions = reactions_stage.classify(call, cl, plan, j, flags)

    report = Report(
        call_id=call.call_id, campaign=call.campaign, score=score(checks),
        summary=j.summary, checks=checks, flags=flags, suggestions=sug.suggestions,
        turns=call.turns,
        translations={r.turn_id: r.translation for r in j.turns},
        sentiment=sentiment,
        audio=metrics,
        plan=plan,
        reactions=reactions,
        versions={"checklist": cl.fingerprint, "judge_prompt": llm.JUDGE_PROMPT_VERSION,
                  "suggest_prompt": llm.SUGGEST_PROMPT_VERSION, "model": llm.MODEL},
        warnings=warnings,
        created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out = REPORTS_DIR / f"{call.call_id}.json"
    out.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    store.upsert_call(report, folder, out)
    log(f"[{call.call_id}] score {report.score:.0f}/100 -> {out}")
    return report
