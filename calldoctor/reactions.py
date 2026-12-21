"""How customers react: per call, and as a tree across many calls.

Design notes
------------
* Per call: every CUSTOMER turn gets a reaction type from its stage's list in
  the checklist YAML (e.g. Pricing -> "asks what it costs"), whether it was a
  question, the question in plain English, and whether the agent's next turn
  handled it well. The AI judge does this by meaning; keywords are the fallback.
* Across calls: group by stage -> reaction -> the actual lines customers said.
  That's the tree. Counting how many CALLS (not lines) show each reaction stops
  one chatty customer from skewing the picture.
* Stage summaries and "different ways people ask the same question" need
  language understanding, so Claude writes them (one cached request over all
  calls). Without it we fall back to counts and grouping by reaction type.
"""
from __future__ import annotations

import hashlib
import json
from typing import Optional

from pydantic import BaseModel, Field

from .checklist import Checklist
from .models import (Call, CustomerReaction, Flag, JudgeOutput, Report, StagePlan)

QUESTION_WORDS = ("enna", "evlo", "eppadi", "epdi", "yaaru", "edhukku", "enga", "eppo", "aaguma")


# ---------------------------------------------------------------- per call

def classify(call: Call, cl: Checklist, plan: Optional[StagePlan], judge: JudgeOutput,
             flags: list[Flag]) -> list[CustomerReaction]:
    if plan is None:
        return []
    stage_of = {tid: s.stage_id for s in plan.stages for tid in s.turn_ids}
    stage_defs = {s.id: s for s in cl.stages}
    known = {r.id for s in cl.stages for r in s.reactions}
    next_agent = _next_agent_turns(call)
    flagged = {f.turn_id for f in flags if f.evidence_ok and f.turn_id}

    by_turn = {r.turn_id: r for r in judge.reactions}
    out = []
    for t in call.turns:
        if t.speaker != "customer" or t.id not in stage_of:
            continue
        stage_id = stage_of[t.id]
        j = by_turn.get(t.id)
        if j is not None:
            out.append(CustomerReaction(
                turn_id=t.id, stage_id=stage_id,
                reaction_id=j.reaction_id if j.reaction_id in known else "other",
                is_question=j.is_question, question_en=j.question_en,
                agent_handled=j.agent_handled, source="llm"))
            continue
        text = t.text.lower()
        reaction = _match(text, stage_defs[stage_id].reactions) \
            or _match(text, [r for s in cl.stages for r in s.reactions]) or "other"
        is_q = "?" in t.text or any(w in text.split() for w in QUESTION_WORDS)
        nxt = next_agent.get(t.id)
        handled = "poorly" if nxt in flagged else "unknown"   # keywords can't tell "well"
        out.append(CustomerReaction(
            turn_id=t.id, stage_id=stage_id, reaction_id=reaction, is_question=is_q,
            question_en=None, agent_handled=handled, source="keywords"))
    return out


def _match(text: str, options) -> str | None:
    """Reaction whose keywords appear most in the text (own stage first, then any)."""
    scores = [(sum(k in text for k in r.keywords), -i, r.id) for i, r in enumerate(options)]
    best = max(scores, default=(0, 0, None))
    return best[2] if best[0] else None


def all_labels(cl: Checklist) -> dict[str, str]:
    out = {"other": "Other"}
    for s in cl.stages:
        for r in s.reactions:
            out.setdefault(r.id, r.label)
    return out


def _next_agent_turns(call: Call) -> dict[str, str]:
    out = {}
    for i, t in enumerate(call.turns):
        if t.speaker == "customer":
            nxt = next((u for u in call.turns[i + 1:] if u.speaker == "agent"), None)
            if nxt:
                out[t.id] = nxt.id
    return out


# ---------------------------------------------------------------- across calls: the tree

class Utterance(BaseModel):
    call_id: str
    turn_id: str
    start: float
    text: str
    translation: Optional[str]
    question_en: Optional[str]
    is_question: bool
    agent_handled: str
    agent_reply: Optional[str]        # what the agent said next (romanized)


class ReactionNode(BaseModel):
    id: str
    label: str
    calls: int                        # how many calls had this reaction
    share: float                      # calls / calls that reached the stage
    handled_poorly: int
    items: list[Utterance]


class QuestionGroup(BaseModel):
    question: str = Field(description="the underlying question in plain English, e.g. 'Is it really free?'")
    variants: list[str] = Field(description="the different ways customers actually asked it, copied from the lines given (romanized)")
    calls: int = Field(description="how many different calls asked it")
    tip: str = Field(description="one line: how the agent should answer this question")


class StageNode(BaseModel):
    stage_id: str
    name: str
    calls_reached: int
    calls_total: int
    summary: str
    reactions: list[ReactionNode]
    questions: list[QuestionGroup]


class ReactionTree(BaseModel):
    campaign: str
    calls: int
    source: str                       # "llm" if Claude wrote the summaries, else "keywords"
    stages: list[StageNode]
    warning: Optional[str] = None


class _StageInsight(BaseModel):
    stage_id: str
    summary: str = Field(description="two sentences: how customers typically react in this stage and what that means for the agent")
    questions: list[QuestionGroup]


class _InsightOutput(BaseModel):
    stages: list[_StageInsight]


def build_tree(reports: list[Report], cl: Checklist, summarize: bool = True) -> ReactionTree:
    reports = [r for r in reports if r.campaign == cl.campaign]
    labels = all_labels(cl)
    stages: list[StageNode] = []
    for s in cl.stages:
        reached = [r for r in reports if r.plan and any(
            st.stage_id == s.id and st.turn_ids for st in r.plan.stages)]
        groups: dict[str, list[Utterance]] = {}
        for rep in reports:
            turns = {t.id: t for t in rep.turns}
            nxt = _next_agent_turns(_as_call(rep))
            for cr in rep.reactions:
                if cr.stage_id != s.id:
                    continue
                t = turns[cr.turn_id]
                groups.setdefault(cr.reaction_id, []).append(Utterance(
                    call_id=rep.call_id, turn_id=t.id, start=t.start, text=t.text,
                    translation=rep.translations.get(t.id), question_en=cr.question_en,
                    is_question=cr.is_question, agent_handled=cr.agent_handled,
                    agent_reply=turns[nxt[t.id]].text if t.id in nxt else None))
        nodes = []
        for rid, items in groups.items():
            n_calls = len({u.call_id for u in items})
            nodes.append(ReactionNode(
                id=rid, label=labels.get(rid, rid), calls=n_calls,
                share=round(n_calls / len(reached), 2) if reached else 0.0,
                handled_poorly=sum(u.agent_handled == "poorly" for u in items), items=items))
        nodes.sort(key=lambda n: (-n.calls, n.label))
        stages.append(StageNode(
            stage_id=s.id, name=s.name, calls_reached=len(reached), calls_total=len(reports),
            summary=_fallback_summary(s.name, len(reached), len(reports), nodes),
            reactions=nodes, questions=_fallback_questions(nodes)))

    tree = ReactionTree(campaign=cl.campaign, calls=len(reports), source="keywords", stages=stages)
    if summarize and reports:
        _add_llm_insights(tree, cl)
    return tree


def _as_call(rep: Report) -> Call:
    return Call(call_id=rep.call_id, campaign=rep.campaign, turns=rep.turns)


def _fallback_summary(name: str, reached: int, total: int, nodes: list[ReactionNode]) -> str:
    if not reached:
        return f"No call reached {name} yet."
    s = f"{reached} of {total} calls reached {name}."
    if nodes:
        top = nodes[0]
        s += f" Most common reaction: {top.label.lower()} ({top.calls} call{'s' if top.calls > 1 else ''})."
    poorly = sum(n.handled_poorly for n in nodes)
    if poorly:
        s += f" The agent handled {poorly} reaction{'s' if poorly > 1 else ''} poorly."
    return s


def _fallback_questions(nodes: list[ReactionNode]) -> list[QuestionGroup]:
    """Without Claude: questions grouped by reaction type, raw lines as variants."""
    groups = []
    for n in nodes:
        qs = [u for u in n.items if u.is_question]
        if qs:
            groups.append(QuestionGroup(
                question=n.label, variants=sorted({u.text for u in qs}),
                calls=len({u.call_id for u in qs}), tip=""))
    return groups


INSIGHT_SYSTEM = """\
You analyse how small shop owners in Chennai react to calls from an AI voice \
agent for Jeffi Stores (an e-commerce platform). The campaign goal is given \
first. Calls are in Tamil/Tanglish, written in English letters.

You get, for each stage of the call, what customers said, grouped by reaction \
type, with English translations where available. For each stage:
- summary: two sentences on how customers typically react and what it means for \
the agent.
- questions: group the questions customers asked by their underlying meaning \
(e.g. "Is it really free?"). For each group list the different ways it was asked, \
copying the customer's words exactly, count how many different calls asked it, \
and give a one-line tip for how the agent should answer. Leave the list empty if \
nobody asked a question in that stage."""


def _add_llm_insights(tree: ReactionTree, cl: Checklist) -> None:
    import anthropic

    from . import llm

    lines = [f"Campaign goal: {cl.goal}"]
    for st in tree.stages:
        if not st.reactions:
            continue
        lines.append(f"\nSTAGE {st.stage_id} ({st.name}): reached in {st.calls_reached} of {st.calls_total} calls")
        for n in st.reactions:
            lines.append(f"  reaction '{n.label}' in {n.calls} call(s):")
            for u in n.items:
                tr = f" = {u.translation}" if u.translation else ""
                lines.append(f"    [{u.call_id}] {'Q ' if u.is_question else ''}{u.text}{tr}")
    if len(lines) == 1:
        return
    try:
        out = llm._cached_parse("insights", INSIGHT_SYSTEM, "\n".join(lines), _InsightOutput, effort="medium")
    except (anthropic.APIError, llm.AIUnavailable) as e:
        tree.warning = f"Summaries are basic counts because Claude is unavailable ({llm.why_unavailable(e)})."
        return
    by_id = {s.stage_id: s for s in out.stages}
    for st in tree.stages:
        if st.stage_id in by_id:
            st.summary = by_id[st.stage_id].summary
            st.questions = by_id[st.stage_id].questions
    tree.source = "llm"


def fingerprint(reports: list[Report]) -> str:
    """Changes whenever any report changes; handy for caching the tree page."""
    raw = json.dumps(sorted((r.call_id, r.created_at) for r in reports))
    return hashlib.sha1(raw.encode()).hexdigest()[:12]
