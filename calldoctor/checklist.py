"""Checklists: editable YAML, one per call type, plus the score.

Design note: checks are data, not code. A `rule` check names a function in
RULES below and passes it the YAML `params`; an `llm` check's `guidance` text
goes into the judge's prompt verbatim. So most tuning never touches Python.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Callable, Literal, Optional

import yaml
from pydantic import BaseModel

from .models import AudioMetrics, Call, CheckResult, CheckVerdict

CAMPAIGNS_DIR = Path(__file__).resolve().parent.parent / "campaigns"


# Customers who don't want to talk to an AI voice: tracked in every campaign (see insights.dislikes_ai).
AI_DISLIKE_ID = "dislikes_ai"
AI_DISLIKE_KEYWORDS = ["robot", "machine", "recording", "recorded", "computer", "ai-a", "ai thaana",
                       "manushan illaya", "aal illaya", "aala pesa", "real person", "human", "automatic"]


class ReactionDef(BaseModel):
    id: str
    label: str
    keywords: list[str] = []
    outcome: Optional[Literal["positive", "callback", "negative", "neutral"]] = None   # how the call ended if this is the last word: feeds the KPIs


class StageDef(BaseModel):
    id: str
    name: str
    goal: str
    required: bool = True        # expected in every call (False = only when relevant)
    ordered: bool = True         # part of the expected order (False = can happen anywhere)
    keywords: list[str] = []     # fallback stage detection when the AI judge isn't available
    reactions: list[ReactionDef] = []   # typical customer responses in this stage


class CheckDef(BaseModel):
    id: str
    kind: Literal["rule", "llm"]
    weight: float
    description: str
    stage: str = "overall"
    params: dict = {}
    guidance: str = ""


class Checklist(BaseModel):
    """The call plan of one campaign: stages, checks, reaction types (campaigns/<id>/plan.yaml)."""
    version: int
    campaign: str
    name: str = ""
    goal: str = ""
    source: str = "manual"          # manual | ai | outline: how the plan was made from instruction.md
    instruction_hash: str = ""      # hash of the instruction.md this plan matches
    questions: list[str] = []       # open questions about instruction.md, to discuss
    stages: list[StageDef] = []
    checks: list[CheckDef]
    fingerprint: str = ""        # hash of the file, recorded with every report

    @property
    def llm_checks(self) -> list[CheckDef]:
        return [c for c in self.checks if c.kind == "llm"]

    def stage(self, stage_id: str) -> StageDef | None:
        return next((s for s in self.stages if s.id == stage_id), None)


def load_plan(campaign: str) -> Checklist:
    from .models import LEGACY_CAMPAIGNS

    campaign = LEGACY_CAMPAIGNS.get(campaign, campaign)
    path = CAMPAIGNS_DIR / campaign / "plan.yaml"
    if not path.exists():
        raise FileNotFoundError(f"Campaign '{campaign}' has no call plan yet ({path})")
    raw = path.read_text(encoding="utf-8")
    return validate_plan(Checklist.model_validate(yaml.safe_load(raw)), raw, path.name)


def validate_plan(cl: Checklist, raw: str, name: str = "plan.yaml") -> Checklist:
    path = Path(name)
    cl.fingerprint = f"v{cl.version}-{hashlib.sha1(raw.encode()).hexdigest()[:8]}"
    unknown = [c.id for c in cl.checks if c.kind == "rule" and c.id not in RULES]
    if unknown:
        raise ValueError(f"{path.name}: rule checks with no code behind them: {unknown}")
    stage_ids = {s.id for s in cl.stages} | {"overall"}
    bad_stage = [f"{c.id} -> {c.stage}" for c in cl.checks if c.stage not in stage_ids]
    if bad_stage:
        raise ValueError(f"{path.name}: checks pointing at stages that don't exist: {bad_stage}")
    return cl


# ---------------------------------------------------------------- rule checks
# Each returns (passed, reason, turn_ids). passed=None means "couldn't evaluate".

RuleResult = tuple[Optional[bool], str, list[str]]


def _intro_10s(call: Call, audio: AudioMetrics, p: dict) -> RuleResult:
    limit = p.get("seconds", 10)
    words = [w.lower() for w in p.get("must_mention", ["jeffi"])]
    t0 = min(t.start for t in call.turns)
    early = [t for t in call.turns if t.speaker == "agent" and t.start - t0 < limit]
    if early and not any(t.text.strip() for t in early):
        return None, "No transcript, so the words can't be checked.", []
    hit = [t for t in early if any(w in t.text.lower() for w in words)]
    if hit:
        return True, f"Mentions {words[0].title()} at {hit[0].start:.1f}s ({hit[0].id}).", [hit[0].id]
    ids = [t.id for t in early]
    return False, f"No mention of {', '.join(words)} by the agent in the first {limit}s.", ids


def _reply_latency(call: Call, audio: AudioMetrics, p: dict) -> RuleResult:
    if audio.p90_agent_delay is None:
        return None, "No agent replies to measure.", []
    limit = p.get("max_p90_seconds", 1.5)
    slow = [e.turn_id for e in audio.events if e.kind == "slow_reply" and e.turn_id]
    ok = audio.p90_agent_delay <= limit
    return ok, (f"90th-percentile reply delay {audio.p90_agent_delay:.1f}s "
                f"(median {audio.median_agent_delay:.1f}s, limit {limit}s)."), slow


def _no_interruptions(call: Call, audio: AudioMetrics, p: dict) -> RuleResult:
    if audio.source == "estimated":
        return None, "Can't be measured: both voices are on one channel in this recording.", []
    hits = [e for e in audio.events if e.kind == "interruption"]
    ok = len(hits) <= p.get("max_interruptions", 0)
    reason = "No interruptions." if not hits else \
        f"Agent talked over the customer {len(hits)} time(s)."
    return ok, reason, [e.turn_id for e in hits if e.turn_id]


def _talk_balance(call: Call, audio: AudioMetrics, p: dict) -> RuleResult:
    limit = p.get("max_agent_ratio", 0.75)
    r = audio.talk_ratio_agent
    return r <= limit, f"Agent talked {r:.0%} of the time (limit {limit:.0%}).", []


RULES: dict[str, Callable[[Call, AudioMetrics, dict], RuleResult]] = {
    "intro_10s": _intro_10s,
    "reply_latency": _reply_latency,
    "no_interruptions": _no_interruptions,
    "talk_balance": _talk_balance,
}


# ---------------------------------------------------------------- run + score

def evaluate(cl: Checklist, call: Call, audio: AudioMetrics,
             llm_verdicts: list[CheckVerdict]) -> list[CheckResult]:
    by_id = {v.check_id: v for v in llm_verdicts}
    results = []
    for c in cl.checks:
        if c.kind == "rule":
            passed, reason, ids = RULES[c.id](call, audio, c.params)
        elif c.id in by_id:
            v = by_id[c.id]
            passed = v.passed if v.applicable else None
            reason = v.reason if v.applicable else f"Not applicable: {v.reason}"
            ids = v.turn_ids
        else:
            passed, reason, ids = None, "The AI judge did not return a verdict for this check.", []
        results.append(CheckResult(check_id=c.id, description=c.description, kind=c.kind,
                                   stage=c.stage, weight=c.weight, passed=passed, reason=reason,
                                   turn_ids=ids))
    return results


def score(results: list[CheckResult]) -> float:
    """Weighted % of checks passed, ignoring checks that couldn't be evaluated."""
    counted = [r for r in results if r.passed is not None]
    total = sum(r.weight for r in counted)
    if not total:
        return 0.0
    return round(100 * sum(r.weight for r in counted if r.passed) / total, 1)
