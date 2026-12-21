"""Campaigns: one folder per kind of call, made from an instruction.md.

    campaigns/<id>/instruction.md   what the agent is told to do (written by the team)
    campaigns/<id>/plan.yaml        the call plan Call Doctor scores against

Design notes
------------
* instruction.md is the source; plan.yaml is derived from it. Change the
  instruction and the plan is marked out of date until you regenerate it (the
  plan stores a hash of the instruction it was made from).
* Claude turns the instruction into a plan: stages, what customers typically say
  in each, checks, and open questions worth discussing. Without Claude, a plain
  outline parser reads the "Call flow", "Objections" and "Rules" sections, so a
  campaign still works (with keyword matching instead of understanding).
* Everything in the dashboard is per campaign: calls, KPIs, insights, issues.
"""
from __future__ import annotations

import hashlib
import re
from typing import Literal, Optional

import yaml
from pydantic import BaseModel, Field

from .checklist import (CAMPAIGNS_DIR, CheckDef, Checklist, ReactionDef, RULES, StageDef,
                        load_plan, validate_plan)

PLAN_FILE, INSTRUCTION_FILE = "plan.yaml", "instruction.md"


class Campaign(BaseModel):
    id: str
    name: str
    goal: str = ""
    has_plan: bool = False
    stale: bool = False            # instruction.md changed since the plan was made
    source: str = ""               # how the plan was made: manual | ai | outline
    questions: list[str] = []


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:40] or "campaign"


def instruction_hash(text: str) -> str:
    return hashlib.sha1(text.replace("\r\n", "\n").strip().encode()).hexdigest()[:12]


def read_instruction(cid: str) -> str:
    p = CAMPAIGNS_DIR / cid / INSTRUCTION_FILE
    return p.read_text(encoding="utf-8") if p.exists() else ""


def get(cid: str) -> Optional[Campaign]:
    folder = CAMPAIGNS_DIR / cid
    if not folder.is_dir():
        return None
    text = read_instruction(cid)
    outline = parse_outline(text)
    c = Campaign(id=cid, name=outline.title or cid.replace("_", " ").title(), goal=outline.goal)
    if (folder / PLAN_FILE).exists():
        try:
            plan = load_plan(cid)
        except (ValueError, FileNotFoundError):
            return c
        c.has_plan, c.source, c.questions = True, plan.source, plan.questions
        c.name, c.goal = plan.name or c.name, plan.goal or c.goal
        c.stale = bool(text.strip()) and plan.instruction_hash != instruction_hash(text)
    return c


FORMAT_FILE = "INSTRUCTION_FORMAT.md"


def instruction_format() -> str:
    """The documented instruction.md format new campaigns start from."""
    p = CAMPAIGNS_DIR / FORMAT_FILE
    return p.read_text(encoding="utf-8") if p.exists() else ""


def list_campaigns() -> list[Campaign]:
    if not CAMPAIGNS_DIR.exists():
        return []
    return [c for p in sorted(CAMPAIGNS_DIR.iterdir()) if (c := get(p.name))]


def create(name: str, instruction: str, use_ai: bool = True) -> tuple[str, Optional[str]]:
    """New campaign folder from an instruction.md. Returns (id, warning)."""
    base = slug(name)
    cid, n = base, 2
    while (CAMPAIGNS_DIR / cid).exists():
        cid, n = f"{base}_{n}", n + 1
    (CAMPAIGNS_DIR / cid).mkdir(parents=True)
    save_instruction(cid, instruction if instruction.lstrip().startswith("#") else f"# {name}\n\n{instruction}")
    _, warning = generate_plan(cid, use_ai=use_ai)
    return cid, warning


def save_instruction(cid: str, text: str) -> None:
    (CAMPAIGNS_DIR / cid / INSTRUCTION_FILE).write_text(text.replace("\r\n", "\n"), encoding="utf-8")


# ---------------------------------------------------------------- reading instruction.md without AI

class OutlineStage(BaseModel):
    name: str
    goal: str
    keywords: list[str] = []


class OutlineItem(BaseModel):
    label: str
    response: str = ""
    keywords: list[str] = []


class Outline(BaseModel):
    title: str = ""
    goal: str = ""
    brand: str = ""
    stages: list[OutlineStage] = []
    objections: list[OutlineItem] = []
    rules: list[str] = []


_KW = re.compile(r"\(\s*keywords?\s*:\s*([^)]*)\)", re.I)


def _split_kw(text: str) -> tuple[str, list[str]]:
    m = _KW.search(text)
    kws = [k.strip().lower() for k in m.group(1).split(",") if k.strip()] if m else []
    return _KW.sub("", text).strip(" .;"), kws


def parse_outline(md: str) -> Outline:
    out, section = Outline(), ""
    for raw in md.splitlines():
        line = raw.strip()
        if line.startswith("# ") and not out.title:
            out.title = line[2:].strip()
        elif line.startswith("#"):
            section = line.lstrip("#").strip().lower()
        elif m := re.match(r"(goal|brand)\s*:\s*(.+)", line, re.I):
            setattr(out, m.group(1).lower(), m.group(2).strip())
        elif m := re.match(r"\d+[.)]\s+(?:\*\*)?([^*:]+?)(?:\*\*)?\s*(?::|\s[-–]\s)\s*(.+)", line):
            if "flow" in section or "stage" in section or not section:
                goal, kws = _split_kw(m.group(2))
                out.stages.append(OutlineStage(name=m.group(1).strip(), goal=goal, keywords=kws))
        elif m := re.match(r"[-*]\s+(.+)", line):
            text = m.group(1)
            if "objection" in section:
                label, _, resp = text.partition(":")
                resp, kws = _split_kw(resp)
                label, kws2 = _split_kw(label)
                out.objections.append(OutlineItem(label=label.strip("* "), response=resp, keywords=kws or kws2))
            elif "rule" in section:
                out.rules.append(text.strip())
    return out


DEFAULT_CLOSE_REACTIONS = [
    ReactionDef(id="agrees", label="Agrees", keywords=["ok", "sari", "pannunga", "seri"], outcome="positive"),
    ReactionDef(id="declines", label="Declines", keywords=["venaam", "vendaam", "no thanks"], outcome="negative"),
    ReactionDef(id="callback", label="Asks for a callback", keywords=["naalaikku", "aprom", "later", "koopdunga"],
                outcome="callback"),
    ReactionDef(id="non_committal", label="Non-committal", keywords=["paakalaam", "yosichu", "solren"],
                outcome="neutral"),
]


def _rule_checks(first_stage: str, intro_seconds: Optional[int], brand_words: list[str]) -> list[CheckDef]:
    checks = []
    if intro_seconds and brand_words:
        names = " / ".join(w.title() for w in brand_words)
        checks.append(CheckDef(id="intro_10s", kind="rule", weight=15, stage=first_stage,
                               description=f"Says who we are ({names}) in the first {intro_seconds} seconds",
                               params={"seconds": intro_seconds, "must_mention": brand_words}))
    checks += [
        CheckDef(id="reply_latency", kind="rule", weight=10, description="Replies quickly (90% of replies within 1.5 s)",
                 params={"max_p90_seconds": 1.5}),
        CheckDef(id="no_interruptions", kind="rule", weight=5, description="Never talks over the customer",
                 params={"max_interruptions": 0}),
        CheckDef(id="talk_balance", kind="rule", weight=5, description="Lets the customer talk (agent under 75% of talk time)",
                 params={"max_agent_ratio": 0.75}),
    ]
    return checks


_TIMING_RULE = re.compile(r"talk over|interrupt|reply within|replies within|respond within", re.I)
_INTRO_RULE = re.compile(r"first\s+(\d+)\s*s(?:ec(?:ond)?s?)?\b", re.I)


def _objection_outcome(label: str) -> Optional[str]:
    """If the call ends on this objection, how did it end? Read from the objection's wording."""
    low = label.lower()
    if any(w in low for w in ("busy", "later", "family", "another time", "callback", "call back", "think")):
        return "callback"
    if any(w in low for w in ("not interested", "no thanks", "refuse", "declin")):
        return "negative"
    return None


def _with_ai_dislike(stages: list[StageDef]) -> list[StageDef]:
    """Every campaign tracks customers who don't want to talk to an AI voice, in its any-time stage."""
    from .checklist import AI_DISLIKE_ID, AI_DISLIKE_KEYWORDS

    anytime = next((s for s in stages if not s.ordered), None)
    if anytime is None:
        anytime = StageDef(id="objections", name="Objections", required=False, ordered=False,
                           goal="Acknowledge the customer's concern and answer it, or offer a callback.", keywords=[])
        stages.append(anytime)
    if not any(x.id == AI_DISLIKE_ID for x in anytime.reactions):
        anytime.reactions.append(ReactionDef(id=AI_DISLIKE_ID, label="Doesn't want to talk to an AI",
                                             keywords=list(AI_DISLIKE_KEYWORDS), outcome="negative"))
    return stages


def plan_from_outline(cid: str, o: Outline) -> Checklist:
    if not o.stages:
        raise ValueError("instruction.md has no numbered 'Call flow' list, so stages can't be read from it. "
                         "Add one like '1. **Intro**: Greet and say who is calling (keywords: vanakkam, ...)'.")
    stages = [StageDef(id=slug(s.name)[:20], name=s.name, goal=s.goal, keywords=s.keywords) for s in o.stages]
    stages[-1].reactions = [r.model_copy() for r in DEFAULT_CLOSE_REACTIONS]
    if o.objections:
        stages.append(StageDef(
            id="objections", name="Objections", required=False, ordered=False,
            goal="Acknowledge the customer's concern and answer it, or offer a callback.",
            keywords=sorted({k for x in o.objections for k in x.keywords}),
            reactions=[ReactionDef(id=slug(x.label)[:24], label=x.label, keywords=x.keywords,
                                   outcome=_objection_outcome(x.label)) for x in o.objections]))
    intro = next((int(m.group(1)) for r in o.rules if (m := _INTRO_RULE.search(r))), None)
    brand = [w.lower() for w in o.brand.split()[:1]]
    checks = _rule_checks(stages[0].id, intro, brand)
    for s, src in zip(stages, o.stages):
        checks.append(CheckDef(id=f"{s.id}_done", kind="llm", weight=10, stage=s.id,
                               description=f"{s.name}: {src.goal[:90]}", guidance=src.goal))
    if o.objections:
        checks.append(CheckDef(
            id="handles_objections", kind="llm", weight=10, stage="objections",
            description="Handles objections the way the instruction says",
            guidance="If the customer raises a concern, pass if the agent responds as instructed: "
                     + "; ".join(f"{x.label} -> {x.response}" for x in o.objections)
                     + ". Mark not applicable if no concern was raised."))
    for r in o.rules:
        if _TIMING_RULE.search(r) or (intro and _INTRO_RULE.search(r)):
            continue                                  # measured from the audio / the intro rule
        checks.append(CheckDef(id="_".join(slug(r).split("_")[:4]), kind="llm", weight=10, description=r.rstrip("."), guidance=r))
    return Checklist(version=1, campaign=cid, name=o.title, goal=o.goal, source="outline",
                     stages=_with_ai_dislike(stages), checks=_dedupe(checks))


def _dedupe(checks: list[CheckDef]) -> list[CheckDef]:
    seen, out = set(), []
    for c in checks:
        cid, n = c.id, 2
        while cid in seen:
            cid, n = f"{c.id}_{n}", n + 1
        seen.add(cid)
        out.append(c.model_copy(update={"id": cid}))
    return out


# ---------------------------------------------------------------- Claude: instruction.md -> plan

class DraftReaction(BaseModel):
    id: str = Field(description="snake_case id, e.g. 'asks_cost'")
    label: str = Field(description="short label, e.g. 'Asks what it costs'")
    keywords: list[str] = Field(description="romanized Tamil/Tanglish words a customer would say, for keyword fallback")
    outcome: Optional[Literal["positive", "callback", "negative", "neutral"]] = Field(
        default=None, description="for reactions that can END the call: positive = accepted the offer, callback = asked to be called at another time, negative = declined, neutral = undecided")


class DraftStage(BaseModel):
    id: str = Field(description="short snake_case id")
    name: str
    goal: str = Field(description="what the agent must achieve in this stage, one sentence")
    required: bool = Field(description="false if the stage only happens when relevant (e.g. objections)")
    ordered: bool = Field(description="false if it can happen anywhere in the call")
    keywords: list[str] = Field(description="romanized words that show this stage is happening")
    reactions: list[DraftReaction] = Field(description="3-6 typical ways the customer responds in this stage")


class DraftCheck(BaseModel):
    id: str = Field(description="short snake_case id")
    stage: str = Field(description="a stage id, or 'overall'")
    description: str = Field(description="what a good call does, as a short pass/fail statement")
    guidance: str = Field(description="how to judge pass/fail from a transcript, 1-3 sentences")
    weight: int = Field(description="importance 5-25")


class PlanDraft(BaseModel):
    name: str
    goal: str = Field(description="the call goal in one or two sentences")
    stages: list[DraftStage]
    checks: list[DraftCheck] = Field(description="judgement checks only; timing (reply speed, interruptions, talk share) is measured separately")
    intro_seconds: Optional[int] = Field(default=None, description="if the agent must say who it is within N seconds")
    brand_words: list[str] = Field(description="lowercase words the agent must say early, e.g. ['jeffi']")
    questions: list[str] = Field(description="up to 5 open questions or gaps in the instruction worth discussing with the team")


PLAN_SYSTEM = """\
You turn a campaign instruction for an AI voice agent into a call plan that a QA \
tool uses to score real calls. The agent calls small shop owners in Chennai in \
Tamil/Tanglish (Tamil written in English letters, mixed with English).

Make:
- stages in the intended order, each with its goal, keywords and the typical ways \
customers respond (reactions). Put objections that can come up anywhere into one \
stage with required=false and ordered=false. Mark the reactions of the last stage \
with an outcome (positive = accepted, callback = call me another time, negative = declined, \
neutral = undecided). Also mark "busy / call later" objections as callback.
- checks a reviewer can judge from a transcript, one per thing the instruction \
asks for. Don't add checks for reply speed, interruptions or talk share.
- questions: gaps, contradictions or risky points in the instruction worth \
discussing before trusting the scores.
Use only what the instruction says or clearly implies."""


def _plan_from_draft(cid: str, d: PlanDraft) -> Checklist:
    stages = [StageDef(id=slug(s.id)[:20], name=s.name, goal=s.goal, required=s.required, ordered=s.ordered,
                       keywords=[k.lower() for k in s.keywords],
                       reactions=[ReactionDef(id=slug(r.id)[:24], label=r.label, keywords=[k.lower() for k in r.keywords],
                                              outcome=r.outcome) for r in s.reactions])
              for s in d.stages]
    ids = {s.id for s in stages}
    checks = _rule_checks(stages[0].id, d.intro_seconds, [w.lower() for w in d.brand_words])
    checks += [CheckDef(id=slug(c.id)[:30], kind="llm", weight=max(1, min(c.weight, 30)),
                        stage=slug(c.stage) if slug(c.stage) in ids else "overall",
                        description=c.description, guidance=c.guidance)
               for c in d.checks if slug(c.id) not in RULES]
    return Checklist(version=1, campaign=cid, name=d.name, goal=d.goal, source="ai",
                     questions=d.questions, stages=_with_ai_dislike(stages), checks=_dedupe(checks))


def generate_plan(cid: str, use_ai: bool = True) -> tuple[Checklist, Optional[str]]:
    """Make plan.yaml from instruction.md. Claude first; the outline reader if Claude is unavailable."""
    import anthropic

    from . import llm

    text = read_instruction(cid)
    if not text.strip():
        raise ValueError("instruction.md is empty.")
    warning = None
    plan = None
    if use_ai:
        try:
            plan = _plan_from_draft(cid, llm._cached_parse("plan", PLAN_SYSTEM, text, PlanDraft, effort="high"))
        except (anthropic.APIError, RuntimeError) as e:
            warning = (f"Claude is unavailable ({llm.why_unavailable(e)}), so the plan was read from "
                       "the outline of instruction.md (numbered call flow, objections, rules).")
    if plan is None:
        plan = plan_from_outline(cid, parse_outline(text))
    path = CAMPAIGNS_DIR / cid / PLAN_FILE
    try:
        plan.version = load_plan(cid).version + 1
    except (FileNotFoundError, ValueError):
        pass
    plan.instruction_hash = instruction_hash(text)
    write_plan(plan)
    return load_plan(cid), warning


def write_plan(plan: Checklist) -> None:
    data = plan.model_dump(exclude={"fingerprint"}, exclude_defaults=False)
    for s in data["stages"]:
        for r in s["reactions"]:
            if r["outcome"] is None:
                del r["outcome"]
    raw = ("# Call plan, made from instruction.md (see the Call plan page). Edit freely;\n"
           "# bump version when you change a stage or check.\n"
           + yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=110))
    validate_plan(Checklist.model_validate(yaml.safe_load(raw)), raw)   # never write a plan that won't load
    (CAMPAIGNS_DIR / plan.campaign / PLAN_FILE).write_text(raw, encoding="utf-8")
