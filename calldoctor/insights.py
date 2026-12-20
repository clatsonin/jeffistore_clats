"""Campaign insights, worked out in the background after every analysed call.

Design notes
------------
* Nobody should have to press a button to get insight. After each call is
  analysed, a background job refreshes its campaign (see jobs.py):
    1. the reactions summary per stage (Claude, cached), stored on disk;
    2. new problems become issues automatically: Claude groups them by root
       cause; without Claude they are grouped by stage, one issue per stage.
  Pages only read what's stored, so they stay fast and never wait for Claude.
* KPIs are plain counting over the reports, so they're computed on request.
* Deleting an auto-created issue records its detection rules as dismissed, so
  the next refresh doesn't create it again.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from typing import Optional

from pydantic import BaseModel

from . import issues, reactions, store
from .checklist import Checklist
from .models import Report

INSIGHTS_DIR = Path(__file__).resolve().parent.parent / "data" / "insights"
AUTO = True            # tests switch this off to control when refreshes happen
OPEN = ("open", "in_progress", "fix_shipped")


# ---------------------------------------------------------------- KPIs

class StageKPI(BaseModel):
    stage_id: str
    name: str
    reached: int
    good: int
    problems: int
    missed: int


class KPIs(BaseModel):
    calls: int
    avg_score: Optional[float] = None
    outcomes: dict[str, int] = {}          # positive / neutral / negative / none -> calls
    yes_rate: Optional[float] = None       # positive outcomes / calls
    interrupted_share: Optional[float] = None
    median_p90_reply: Optional[float] = None
    avg_agent_talk: Optional[float] = None
    funnel: list[StageKPI] = []
    scores: list[tuple[str, str, float]] = []   # (call_id, created_at, score), oldest first
    outcome_labels: dict[str, str] = {}


def outcome_of(r: Report, plan: Checklist) -> str:
    """The call's result from its closing reactions: positive / neutral / negative / none."""
    kinds = {x.id: x.outcome for s in plan.stages for x in s.reactions if x.outcome}
    order = {t.id: i for i, t in enumerate(r.turns)}
    found = sorted((order.get(x.turn_id, 0), kinds[x.reaction_id]) for x in r.reactions if x.reaction_id in kinds)
    return found[-1][1] if found else "none"


def kpis(reps: list[Report], plan: Checklist) -> KPIs:
    k = KPIs(calls=len(reps))
    if not reps:
        return k
    k.avg_score = round(sum(r.score for r in reps) / len(reps), 1)
    k.outcomes = dict(Counter(outcome_of(r, plan) for r in reps))
    k.yes_rate = k.outcomes.get("positive", 0) / len(reps)
    k.outcome_labels = {"positive": "Reached the goal", "neutral": "Callback / undecided",
                        "negative": "Said no", "none": "No clear outcome"}
    k.interrupted_share = sum(any(e.kind == "interruption" for e in r.audio.events) for r in reps) / len(reps)
    p90s = [r.audio.p90_agent_delay for r in reps if r.audio.p90_agent_delay is not None]
    k.median_p90_reply = round(median(p90s), 2) if p90s else None
    k.avg_agent_talk = sum(r.audio.talk_ratio_agent for r in reps) / len(reps)
    for s in plan.stages:
        got = [st for r in reps if r.plan for st in r.plan.stages if st.stage_id == s.id]
        k.funnel.append(StageKPI(
            stage_id=s.id, name=s.name,
            reached=sum(bool(st.turn_ids) for st in got),
            good=sum(st.status == "good" for st in got),
            problems=sum(st.status == "problems" for st in got),
            missed=sum(st.status == "missed" for st in got)))
    k.scores = sorted(((r.call_id, r.created_at, r.score) for r in reps), key=lambda x: x[1])
    return k


# ---------------------------------------------------------------- stored insights

class Stored(BaseModel):
    fingerprint: str
    updated_at: str
    tree: reactions.ReactionTree
    note: Optional[str] = None             # e.g. "Claude unavailable: problems grouped by stage"


def _fp(reps: list[Report], plan: Checklist) -> str:
    return f"{plan.fingerprint}:{reactions.fingerprint(reps)}"


def _path(campaign: str) -> Path:
    return INSIGHTS_DIR / f"{campaign}.json"


def load(campaign: str, reps: list[Report], plan: Checklist) -> tuple[Stored, bool]:
    """What's stored, and whether it's current. Never calls Claude: pages use this."""
    p = _path(campaign)
    if p.exists():
        s = Stored.model_validate_json(p.read_text(encoding="utf-8"))
        if s.fingerprint == _fp(reps, plan):
            return s, True
    tree = reactions.build_tree(reps, plan, summarize=False)
    return Stored(fingerprint="", updated_at="", tree=tree), False


def ensure(campaign: str, reps: list[Report], plan: Checklist) -> None:
    """Queue a refresh if the stored insights are out of date (e.g. after a server restart)."""
    from . import jobs

    busy = any(j.kind == "insights" and j.folder == campaign and j.status in ("queued", "running")
               for j in jobs.JOBS.values())
    if AUTO and reps and not busy and not load(campaign, reps, plan)[1]:
        jobs.submit_insights(campaign)


def refresh(campaign: str, log=print) -> Stored:
    """Rebuild the campaign's insights and turn new problems into issues. Runs in the job worker."""
    from .checklist import load_plan

    plan = load_plan(campaign)
    reps = [Report.model_validate_json(Path(row["report_path"]).read_text(encoding="utf-8"))
            for row in store.list_calls(campaign) if Path(row["report_path"]).exists()]
    log(f"[{campaign}] summarising reactions in {len(reps)} calls ...")
    tree = reactions.build_tree(reps, plan)
    log(f"[{campaign}] looking for new problems ...")
    note = sync_issues(campaign, reps, plan, log)
    out = Stored(fingerprint=_fp(reps, plan), updated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                 tree=tree, note=note or tree.warning)
    INSIGHTS_DIR.mkdir(parents=True, exist_ok=True)
    _path(campaign).write_text(out.model_dump_json(indent=1), encoding="utf-8")
    return out


# ---------------------------------------------------------------- automatic issues

def sync_issues(campaign: str, reps: list[Report], plan: Checklist, log=print) -> Optional[str]:
    """Create issues for problems not tracked yet. Returns a note if Claude was unavailable."""
    import anthropic

    rows = store.list_issues(campaign)
    tracked = {s for r in rows for s in json.loads(r["signatures"])} | store.dismissed(campaign)
    names = issues.names_for([plan])
    cands = issues.find_candidates(reps, names, tracked)
    if not cands:
        return None
    try:
        grouped = issues.ai_group(cands, plan.goal)
        for i in grouped.issues:
            store.create_issue(campaign=campaign, title=i.title, description=i.description, severity=i.severity,
                               stage=i.stage, signatures=json.dumps(i.signatures), fix=i.fix, source="ai",
                               tasks=json.dumps([{"text": t, "done": False} for t in i.tasks]))
        log(f"[{campaign}] Claude grouped {len(cands)} problems into {len(grouped.issues)} issues")
        return None
    except (anthropic.APIError, RuntimeError) as e:
        n = _group_by_stage(campaign, cands, rows, names)
        log(f"[{campaign}] Claude unavailable; {len(cands)} problems grouped by stage into {n} issue(s)")
        from .llm import why_unavailable
        return f"Claude is unavailable ({why_unavailable(e)}), so new problems were grouped by stage."


def _group_by_stage(campaign: str, cands: list[issues.Candidate], rows, names: dict) -> int:
    by_stage: dict[Optional[str], list[issues.Candidate]] = {}
    for c in cands:
        by_stage.setdefault(c.stage, []).append(c)
    touched = 0
    for stage, group in by_stage.items():
        sigs = [c.signature for c in group]
        lines = "\n".join(f"• {c.title}: {c.calls} of {c.total} calls" for c in group)
        existing = next((r for r in rows if r["source"] == "auto" and r["status"] == "open"
                         and r["stage"] == stage), None)
        if existing:                         # same stage, still open: add to it instead of a new issue
            store.update_issue(existing["id"], signatures=json.dumps(json.loads(existing["signatures"]) + sigs),
                               description=existing["description"] + "\n" + lines)
        else:
            where = names["stages"].get(stage, stage) if stage else "Whole call"
            title = group[0].title if len(group) == 1 else f"{where}{' stage' if stage else ''}: {len(group)} problems"
            store.create_issue(campaign=campaign, title=title, severity=min(
                (c.severity for c in group), key=issues.SEV_RANK.get), stage=stage, signatures=json.dumps(sigs),
                description=f"Found automatically in {where}:\n{lines}",
                fix=next((c.fix for c in group if c.fix), ""), source="auto")
        touched += 1
    return touched
