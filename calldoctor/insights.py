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
import re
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

# How a call ended, in display order: (key, label, css class)
OUTCOMES = [("positive", "Accepted", "c-good"), ("callback", "Call later", "c-cb"),
            ("neutral", "Undecided", "c-prob"), ("negative", "Declined", "c-miss"),
            ("none", "No clear outcome", "c-none")]
OUTCOME_LABELS = {k: lab for k, lab, _ in OUTCOMES}


class StageKPI(BaseModel):
    stage_id: str
    name: str
    required: bool
    reached: int
    good: int
    problems: int
    missed: int
    delivered_rate: Optional[float] = None   # done well / calls it applies to
    top_mistake: Optional[str] = None        # most common reason it wasn't done well
    mistake_calls: int = 0


class VersionKPI(BaseModel):
    version: str
    calls: int
    delivered_rate: Optional[float]
    avg_score: float
    accept_rate: float


class KPIs(BaseModel):
    calls: int
    outcomes: dict[str, int] = {}             # OUTCOMES key -> calls
    accept_rate: float = 0
    callback_rate: float = 0
    decline_rate: float = 0
    next_step_rate: float = 0                 # accepted or call later: something to do next
    assessed: int = 0                         # calls with a transcript, so the plan could be checked
    delivered: int = 0                        # ... of which delivered as planned
    delivered_rate: Optional[float] = None
    avg_score: Optional[float] = None         # plan delivery score, 0-100
    interrupted_share: Optional[float] = None
    avg_agent_talk: Optional[float] = None
    median_monologue: Optional[float] = None  # seconds
    questions_per_call: Optional[float] = None
    objections_seen: int = 0
    objections_well: int = 0
    median_p90_reply: Optional[float] = None
    ai_dislike: int = 0                       # customer said they don't want an AI / asked if it's a machine
    early_hangups: int = 0                    # ended within 30 s with no outcome
    ai_putoff_rate: float = 0                 # calls with either of the two
    ai_examples: list[tuple[str, str]] = []   # (call_id, what the customer said)
    funnel: list[StageKPI] = []
    scores: list[tuple[str, str, float]] = []   # (call_id, created_at, score), oldest first
    versions: list[VersionKPI] = []


def outcome_of(r: Report, plan: Checklist) -> str:
    """How the call ended: the outcome of the customer's last reaction that has one (see OUTCOMES)."""
    kinds = {x.id: x.outcome for s in plan.stages for x in s.reactions if x.outcome}
    order = {t.id: i for i, t in enumerate(r.turns)}
    found = sorted((order.get(x.turn_id, 0), kinds[x.reaction_id]) for x in r.reactions if x.reaction_id in kinds)
    return found[-1][1] if found else "none"


EARLY_HANGUP_SECONDS = 30
_AI_WORDS = re.compile(r"\b(robot|machine|recording|recorded|computer|ai-a|ai thaana|manushan illaya|aal illaya|"
                       r"aala pesa|real person|human|automatic)\b", re.I)


def dislikes_ai(r: Report) -> bool:
    """The customer showed they don't want to talk to an AI voice: the judge (or keywords) say so."""
    from .checklist import AI_DISLIKE_ID

    return (any(x.reaction_id == AI_DISLIKE_ID for x in r.reactions)
            or any(t.speaker == "customer" and _AI_WORDS.search(t.text) for t in r.turns))


def hung_up_early(r: Report, plan: Checklist) -> bool:
    """Call over within 30 s with no outcome: often the customer hanging up on hearing the AI voice."""
    end = r.audio.duration or max((t.end for t in r.turns), default=0)
    return 0 < end < EARLY_HANGUP_SECONDS and outcome_of(r, plan) == "none"


def delivered(r: Report) -> Optional[bool]:
    """Did the agent run the call as the plan says? Every required step done, none with problems.
    None when there's no transcript to check (audio-only uploads)."""
    if not r.plan:
        return None
    return all(s.status == "good" for s in r.plan.stages if s.required)


def longest_monologue(r: Report) -> float:
    """Longest stretch of agent talk with no customer turn in between, in seconds."""
    best, run_start, last_end = 0.0, None, None
    for t in r.turns:
        if t.speaker == "agent":
            run_start = t.start if run_start is None else run_start
            last_end = t.end
            best = max(best, last_end - run_start)
        else:
            run_start = None
    return round(best, 1)


_NOISE = ("not run yet",)


def _reason(text: str) -> Optional[str]:
    if any(n in text for n in _NOISE):
        return None
    if text.lower().startswith("never happened"):
        return "Skipped"
    return re.sub(r"\s+at t\d+", "", text).strip().capitalize() or None


def _rate(a: int, b: int) -> Optional[float]:
    return a / b if b else None


def kpis(reps: list[Report], plan: Checklist) -> KPIs:
    k = KPIs(calls=len(reps))
    if not reps:
        return k
    n = len(reps)
    k.outcomes = dict(Counter(outcome_of(r, plan) for r in reps))
    k.accept_rate = k.outcomes.get("positive", 0) / n
    k.callback_rate = k.outcomes.get("callback", 0) / n
    k.decline_rate = k.outcomes.get("negative", 0) / n
    k.next_step_rate = k.accept_rate + k.callback_rate

    d = [delivered(r) for r in reps]
    k.assessed, k.delivered = sum(x is not None for x in d), sum(x is True for x in d)
    k.delivered_rate = _rate(k.delivered, k.assessed)
    k.avg_score = round(sum(r.score for r in reps) / n, 1)

    k.interrupted_share = sum(any(e.kind == "interruption" for e in r.audio.events) for r in reps) / n
    k.avg_agent_talk = sum(r.audio.talk_ratio_agent for r in reps) / n
    with_text = [r for r in reps if r.turns]
    if with_text:
        k.median_monologue = median(longest_monologue(r) for r in with_text)
        k.questions_per_call = round(sum(sum("?" in t.text for t in r.turns if t.speaker == "agent")
                                         for r in with_text) / len(with_text), 1)
    obj = {x.id for s in plan.stages if not s.ordered for x in s.reactions}
    judged = [x for r in reps for x in r.reactions if x.reaction_id in obj and x.agent_handled != "unknown"]
    k.objections_seen, k.objections_well = len(judged), sum(x.agent_handled == "well" for x in judged)
    p90s = [r.audio.p90_agent_delay for r in reps if r.audio.p90_agent_delay is not None]
    k.median_p90_reply = round(median(p90s), 2) if p90s else None
    dis = {r.call_id for r in reps if dislikes_ai(r)}
    early = {r.call_id for r in reps if hung_up_early(r, plan)}
    k.ai_dislike, k.early_hangups, k.ai_putoff_rate = len(dis), len(early), len(dis | early) / n
    for r in reps:
        if r.call_id in dis:
            t = next((t for t in r.turns if t.speaker == "customer" and _AI_WORDS.search(t.text)), None)
            k.ai_examples.append((r.call_id, t.text if t else "(found by the AI judge)"))

    for s in plan.stages:
        got = [st for r in reps if r.plan for st in r.plan.stages if st.stage_id == s.id]
        reached = sum(bool(st.turn_ids) for st in got)
        good = sum(st.status == "good" for st in got)
        reasons = Counter(x for st in got if st.status in ("problems", "missed")
                          for x in {_reason(t) for t in st.status_reasons} if x)
        if not reasons:
            reasons = Counter("Skipped" for st in got if st.status == "missed")
        top = reasons.most_common(1)
        k.funnel.append(StageKPI(
            stage_id=s.id, name=s.name, required=s.required, reached=reached, good=good,
            problems=sum(st.status == "problems" for st in got), missed=sum(st.status == "missed" for st in got),
            delivered_rate=_rate(good, len(got) if s.required else reached),
            top_mistake=top[0][0] if top else None, mistake_calls=top[0][1] if top else 0))
    k.scores = sorted(((r.call_id, r.created_at, r.score) for r in reps), key=lambda x: x[1])

    by_v: dict[str, list[Report]] = {}
    for r in reps:
        by_v.setdefault(r.versions.get("checklist", "?").split("-")[0], []).append(r)
    for v, rs in sorted(by_v.items(), key=lambda x: int(x[0][1:]) if x[0][1:].isdigit() else 0):
        dd = [delivered(r) for r in rs]
        k.versions.append(VersionKPI(
            version=v, calls=len(rs), delivered_rate=_rate(sum(x is True for x in dd), sum(x is not None for x in dd)),
            avg_score=round(sum(r.score for r in rs) / len(rs), 1),
            accept_rate=sum(outcome_of(r, plan) == "positive" for r in rs) / len(rs)))
    return k


# ---------------------------------------------------------------- metric definitions (the ⓘ buttons)

METRICS = {
    "accepted": ("Calls where the customer's last word was a yes to the offer.",
                 "Read the Declined and Undecided calls: the objection that comes just before a no is the one "
                 "instruction.md needs a better answer for."),
    "call_later": ("Calls that ended with the customer asking to be called another time (busy, asking family, later).",
                   "Fine as long as a specific time was fixed. Make sure instruction.md says to ask for one."),
    "declined": ("Calls that ended with a clear no.",
                 "Compare with Accepted: which step went worse in the calls that ended in a no?"),
    "undecided": ("The customer didn't say yes, no or call later: the call ended without a decision.",
                  "Usually the close is weak. Make the last step in instruction.md end with one direct question."),
    "next_step": ("Accepted + Call later: calls that ended with something to do next.",
                  "The best single number for whether calls are going somewhere."),
    "delivered": ("Calls where the agent did every required step of instruction.md, in order, with no problem "
                  "found in any of them. It measures the agent, not whether the customer said yes.",
                  "Look at the step with the lowest rate in 'Your plan, step by step' and its most common mistake."),
    "score": ("Plan delivery score: the share of the call plan's checks a call passed, weighted by importance, "
              "0 to 100. The checks come from instruction.md's steps and rules, plus timing checks. Checks that need "
              "the AI judge aren't counted while it's unavailable.",
              "Open the lowest-scoring calls on the Calls page; each shows which checks failed."),
    "talked_over": ("Calls where the agent started talking before the customer had finished, at least once.",
                    "Target 0%. This is technical: raise the end-of-speech wait in the voice settings."),
    "talk_share": ("The agent's share of all talking time, averaged over calls.",
                   "Sales-call research (Gong) puts good cold calls at roughly 45-55% rep talk, and discovery calls "
                   "lower (about 43%). Well above 60% means the agent isn't letting the customer talk: shorter turns."),
    "monologue": ("The longest stretch the agent talked without the customer saying anything, median over calls.",
                  "Gong found the longest rep monologue was longer on successful cold calls (about 37 s vs 25 s): "
                  "one clear pitch helps. Over a minute and people drift; split it with a question."),
    "questions": ("Agent turns that ask something, averaged per call.",
                  "Discovery needs questions about the shop before the pitch. If this is low, add the questions "
                  "you want asked to that step in instruction.md."),
    "objections": ("Of the customer's objections, the share the agent's next turn handled well. Judged by the AI, "
                   "so it's empty while the AI judge is unavailable.",
                   "Add an example answer for each objection in instruction.md's Objections list."),
    "ai_putoff": ("Calls where the customer didn't want to talk to an AI: they asked if it's a machine or a "
                  "recording, called it a robot, or asked for a real person (found by the AI judge, and by those "
                  "words in the transcript), plus calls that ended within 30 seconds with no answer either way, "
                  "which is often a hang-up on hearing the voice.",
                  "Say early and honestly that it's Jeffi Stores' assistant, sound natural (colloquial Tanglish, "
                  "short turns, no talking over), and offer a call from a person. Add that to instruction.md's Objections."),
    "reply_speed": ("How long the customer waits for the agent to start replying: the 90th-percentile wait in each "
                    "call, median across calls.",
                    "Target 1.5 s or less. Technical: model speed, when text-to-speech starts, end-of-speech timeout."),
    "step": ("For each step in instruction.md: the share of calls where the agent did it with no problem found. "
             "Optional steps (like objections) count only calls where they came up.",
             "Fix the step with the lowest rate first; its most common mistake is shown beside it."),
}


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
        open_rows = [dict(r) for r in rows if r["status"] in OPEN]
        grouped = issues.ai_group(cands, plan.goal, open_rows)
        by_id = {r["id"]: r for r in open_rows}
        for a in grouped.additions:               # same root cause as an issue already open: add to it
            row = by_id[a.issue_id]
            store.update_issue(a.issue_id, signatures=json.dumps(json.loads(row["signatures"]) + a.signatures))
        for i in grouped.issues:
            store.create_issue(campaign=campaign, title=i.title, description=i.description, severity=i.severity,
                               stage=i.stage, signatures=json.dumps(i.signatures), fix=i.fix, source="ai",
                               tasks=json.dumps([{"text": t, "done": False} for t in i.tasks]))
        log(f"[{campaign}] Claude grouped {len(cands)} problems: {len(grouped.issues)} new issue(s), "
            f"{len(grouped.additions)} added to existing ones")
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
                fix="\n".join(dict.fromkeys(f"[{issues.CHANGE_TYPES[c.change][0]}] {c.fix or c.suggestion}"
                                             for c in group if c.fix or c.suggestion)), source="auto")
        touched += 1
    return touched
