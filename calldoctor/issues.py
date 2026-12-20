"""Issues: problems with the agent, tracked from "found" to "fixed and verified".

Design notes
------------
* An issue is a problem with the AGENT, not with one call ("talks over the
  customer when they object"). Calls are its evidence.
* Each issue can carry detection rules ("signatures"). The same rules that find
  the problem in past calls later prove a fix worked: once the fix ships, calls
  analysed after that date should be clean. So "done" is measured, not declared.

  flag:<category>[@<stage>]     a flag of that kind (optionally only in that stage)
  check:<check_id>              that checklist item failed
  missed:<stage>                a required stage never happened
  order:<stage>                 the stage came out of the planned order
  reaction:<stage>/<reaction>   the agent handled that customer reaction poorly

* Finding issues: Call Doctor counts every signature across all calls and
  proposes the ones not tracked yet. Claude can then merge them by root cause
  and write a title, fix and steps (cached; optional; needs API credits).
* Call Doctor never changes the agent. Shipping the fix is the team's job;
  Call Doctor tells you whether it worked.
"""
from __future__ import annotations

import json
from collections import Counter
from typing import Literal, Optional

from pydantic import BaseModel, Field

from .models import Report

CATEGORY_LABELS = {
    "stiff_or_formal": "Stiff / formal", "rude": "Rude or pushy", "too_long": "Too long",
    "ignored_customer": "Ignored the customer", "pitched_too_early": "Pitched too early",
    "price_too_early": "Price too early", "unclear_ask": "Unclear ask",
    "sentiment_drop": "Customer mood dropped", "factual_or_promise_risk": "Risky promise",
    "other": "Other", "slow_reply": "Slow reply", "interruption": "Talked over customer",
    "long_silence": "Long silence",
}
SEV_RANK = {"high": 0, "medium": 1, "low": 2}
STATUSES = {"open": "Open", "in_progress": "In progress", "fix_shipped": "Fix shipped",
            "done": "Done", "wont_fix": "Won't fix"}
# Rule checks that only restate a flag; the flag is the better, more specific signature.
DUPLICATE_CHECKS = {"reply_latency", "no_interruptions"}


class Evidence(BaseModel):
    call_id: str
    turn_id: Optional[str] = None
    start: float = 0.0
    note: str = ""
    text: str = ""                         # what was said in that turn


# ---------------------------------------------------------------- detection

def _flag_stage(r: Report) -> dict[str, str]:
    return {fid: s.stage_id for s in (r.plan.stages if r.plan else []) for fid in s.flag_ids}


def occurrences(r: Report, sig: str) -> list[Evidence]:
    """Where in this call does the signature happen? Empty list = clean."""
    kind, _, arg = sig.partition(":")
    turns = {t.id: t for t in r.turns}

    def ev(turn_id, note, start=None):
        t = turns.get(turn_id) if turn_id else None
        return Evidence(call_id=r.call_id, turn_id=turn_id, note=note,
                        start=start if start is not None else (t.start if t else 0.0),
                        text=t.text if t else "")

    if kind == "flag":
        cat, _, stage = arg.partition("@")
        fs = _flag_stage(r)
        return [ev(f.turn_id, f.explanation, f.start) for f in r.flags
                if f.evidence_ok and f.category == cat and (not stage or fs.get(f.id) == stage)]
    if kind == "check":
        return [ev(c.turn_ids[0] if c.turn_ids else None, c.reason)
                for c in r.checks if c.check_id == arg and c.passed is False]
    stages = {s.stage_id: s for s in (r.plan.stages if r.plan else [])}
    if kind == "missed":
        s = stages.get(arg)
        return [ev(None, f"{s.name} never happened.")] if s and s.status == "missed" else []
    if kind == "order":
        s = stages.get(arg)
        return [ev(s.turn_ids[0], "; ".join(x for x in s.status_reasons if "before" in x))] \
            if s and s.out_of_order else []
    if kind == "reaction":
        stage, _, rid = arg.partition("/")
        return [ev(x.turn_id, "Agent handled this reaction poorly.") for x in r.reactions
                if x.stage_id == stage and x.reaction_id == rid and x.agent_handled == "poorly"]
    return []


def signatures_in(r: Report) -> set[str]:
    """Every signature that fires in this call."""
    sigs = set()
    fs = _flag_stage(r)
    for f in r.flags:
        if f.evidence_ok:
            sigs.add(f"flag:{f.category}@{fs[f.id]}" if f.id in fs else f"flag:{f.category}")
    sigs |= {f"check:{c.check_id}" for c in r.checks
             if c.passed is False and c.check_id not in DUPLICATE_CHECKS}
    for s in (r.plan.stages if r.plan else []):
        if s.status == "missed":
            sigs.add(f"missed:{s.stage_id}")
        if s.out_of_order:
            sigs.add(f"order:{s.stage_id}")
    sigs |= {f"reaction:{x.stage_id}/{x.reaction_id}" for x in r.reactions if x.agent_handled == "poorly"}
    return sigs


def describe(sig: str, names: dict) -> str:
    """Plain-English name of a signature, e.g. 'Talked over customer in Objections'."""
    kind, _, arg = sig.partition(":")
    st = names.get("stages", {})
    if kind == "flag":
        cat, _, stage = arg.partition("@")
        label = CATEGORY_LABELS.get(cat, cat)
        return f"{label} in {st.get(stage, stage)}" if stage else label
    if kind == "check":
        return f"Fails: {names.get('checks', {}).get(arg, arg)}"
    if kind == "missed":
        return f"{st.get(arg, arg)} stage skipped"
    if kind == "order":
        return f"{st.get(arg, arg)} comes out of order"
    if kind == "reaction":
        stage, _, rid = arg.partition("/")
        return f"Handles “{names.get('reactions', {}).get(rid, rid)}” poorly ({st.get(stage, stage)})"
    return sig


def names_for(checklists) -> dict:
    return {"stages": {s.id: s.name for cl in checklists for s in cl.stages},
            "checks": {c.id: c.description for cl in checklists for c in cl.checks},
            "reactions": {r.id: r.label for cl in checklists for s in cl.stages for r in s.reactions}}


# ---------------------------------------------------------------- candidates (auto-found)

class Candidate(BaseModel):
    signature: str
    title: str
    severity: Literal["high", "medium", "low"]
    stage: Optional[str]
    calls: int
    total: int
    examples: list[Evidence]
    fix: str = ""


def _sig_severity(sig: str, reps: list[Report]) -> str:
    kind, _, arg = sig.partition(":")
    if kind == "flag":
        cat = arg.partition("@")[0]
        sev = {f.severity for r in reps for f in r.flags if f.category == cat}
        return "high" if "high" in sev else ("medium" if "medium" in sev else "low")
    return {"missed": "high", "check": "medium", "order": "medium", "reaction": "medium"}[kind]


def _stage_of(sig: str) -> Optional[str]:
    kind, _, arg = sig.partition(":")
    if kind == "flag":
        return arg.partition("@")[2] or None
    if kind in ("missed", "order"):
        return arg
    if kind == "reaction":
        return arg.partition("/")[0]
    return None


def _fix_hint(sig: str, reps: list[Report]) -> str:
    """The most common fix Claude suggested for the flags behind this signature."""
    if not sig.startswith("flag:"):
        return ""
    cat, _, stage = sig[5:].partition("@")
    changes = Counter()
    for r in reps:
        fs = _flag_stage(r)
        ids = {f.id for f in r.flags
               if f.evidence_ok and f.category == cat and (not stage or fs.get(f.id) == stage)}
        for s in r.suggestions:
            if ids & set(s.flag_ids):
                changes[s.change] += 1
    return changes.most_common(1)[0][0] if changes else ""


def find_candidates(reports: list[Report], names: dict, tracked: set[str]) -> list[Candidate]:
    hits: dict[str, list[Report]] = {}
    for r in reports:
        for sig in signatures_in(r):
            hits.setdefault(sig, []).append(r)
    out = []
    for sig, reps in hits.items():
        if sig in tracked:
            continue
        sev = _sig_severity(sig, reps)
        if len(reps) >= 2 and len(reps) / len(reports) >= 0.5 and sev == "medium":
            sev = "high"                         # common problems matter more
        examples = [e for r in reps for e in occurrences(r, sig)][:4]
        out.append(Candidate(signature=sig, title=describe(sig, names), severity=sev,
                             stage=_stage_of(sig), calls=len(reps), total=len(reports),
                             examples=examples, fix=_fix_hint(sig, reps)))
    out.sort(key=lambda c: (SEV_RANK[c.severity], -c.calls, c.title))
    return out


# ---------------------------------------------------------------- tracked issues: evidence + progress

class IssueView(BaseModel):
    id: int
    title: str
    description: str
    severity: str
    status: str
    stage: Optional[str]
    signatures: list[str]
    tasks: list[dict]
    fix: str
    source: str
    verify_calls: int
    shipped_at: Optional[str]
    created_at: str
    updated_at: str
    evidence: list[Evidence] = []
    calls_affected: int = 0
    calls_total: int = 0
    # after the fix shipped
    calls_after: int = 0
    clean_after: int = 0
    recurring_after: list[str] = []
    verification: Literal["none", "untracked", "waiting", "checking", "verified", "back"] = "none"
    step: int = 0                            # 0 found, 1 fix planned, 2 shipped, 3 verified/done


def view(row, reports: list[Report], first_seen: dict[str, str]) -> IssueView:
    v = IssueView(**{**dict(row), "signatures": json.loads(row["signatures"]),
                     "tasks": json.loads(row["tasks"])})
    affected = set()
    for r in reports:
        for sig in v.signatures:
            occ = occurrences(r, sig)
            if occ:
                affected.add(r.call_id)
                v.evidence.extend(occ)
    v.evidence.sort(key=lambda e: (e.call_id, e.start))
    v.calls_affected, v.calls_total = len(affected), len(reports)

    if v.shipped_at:
        after = [r for r in reports if first_seen.get(r.call_id, r.created_at) > v.shipped_at]
        v.calls_after = len(after)
        v.recurring_after = sorted(r.call_id for r in after if r.call_id in affected)
        v.clean_after = v.calls_after - len(v.recurring_after)
    if not v.signatures:
        v.verification = "untracked"
    elif not v.shipped_at:
        v.verification = "none"
    elif v.recurring_after:
        v.verification = "back"
    elif v.clean_after >= v.verify_calls:
        v.verification = "verified"
    else:
        v.verification = "waiting" if not v.calls_after else "checking"

    planned = bool(v.fix.strip()) or bool(v.tasks) or v.status == "in_progress"
    v.step = 3 if v.status == "done" or v.verification == "verified" else \
        2 if v.shipped_at else 1 if planned else 0
    return v


# ---------------------------------------------------------------- Claude: group by root cause

class AIIssue(BaseModel):
    title: str = Field(description="the problem with the agent, short, e.g. 'Talks over customers who raise an objection'")
    description: str = Field(description="2-3 sentences: what happens, in how many calls, why it hurts the call goal")
    severity: Literal["high", "medium", "low"]
    stage: Optional[str] = Field(default=None, description="stage id where it happens, or null for the whole call")
    signatures: list[str] = Field(description="the signature strings (copied exactly from the input) this issue covers")
    fix: str = Field(description="the concrete change to the agent's prompt, script, flow or voice settings")
    tasks: list[str] = Field(description="2-4 short steps for the team to complete the fix")


class AIIssues(BaseModel):
    issues: list[AIIssue]


AI_SYSTEM = """\
You turn automatic call-review findings into an issue list for the team that runs \
an AI voice agent for Jeffi Stores (calls to small shop owners in Chennai, in \
Tamil/Tanglish). The campaign's goal is given first.

You get findings, each with a signature string, how many calls it appears in, and \
example lines. Merge findings that share one root cause into one issue (list all \
their signatures), drop nothing important, and order issues by impact on the call \
goal. Each issue is a problem with the agent, not with a customer. Fixes must be \
things the team can do: change the prompt, a script line, the call flow, or voice \
settings. Copy signature strings exactly."""


def ai_group(cands: list[Candidate], call_goal: str) -> AIIssues:
    from . import llm

    lines = [f"Call goal: {call_goal}", ""]
    for c in cands:
        lines.append(f"- signature {c.signature} | {c.title} | severity {c.severity} | "
                     f"in {c.calls} of {c.total} calls")
        for e in c.examples[:2]:
            lines.append(f"    e.g. {e.call_id} {e.turn_id or ''}: {e.text[:120]} ({e.note[:100]})")
        if c.fix:
            lines.append(f"    suggested fix so far: {c.fix[:200]}")
    out = llm._cached_parse("issues", AI_SYSTEM, "\n".join(lines), AIIssues, effort="medium")
    known = {c.signature for c in cands}
    for i in out.issues:                         # never trust made-up signatures
        i.signatures = [s for s in i.signatures if s in known]
    out.issues = [i for i in out.issues if i.signatures]
    return out
