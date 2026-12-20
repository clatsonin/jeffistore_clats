"""Claude calls: the turn-by-turn judge and the fix suggester.

Design notes
------------
* The judge reads the WHOLE call in one request but answers per turn. Problems
  like "ignored what the customer said" only make sense with the earlier turns
  in view, so judging turns one at a time would miss them.
* Structured outputs: we hand the SDK a Pydantic model and the API guarantees
  the reply matches its JSON schema. No regex-parsing of free text.
* We don't trust the judge's evidence blindly: every flag must point at a real
  turn and quote words that are actually in it (see `check_evidence`).
* Timing is measured by code, not judged. The audio facts go into the prompt
  as context, and the judge is told not to re-flag them.
* Results are cached on disk by a hash of everything that went into the
  request, so re-opening or re-running an unchanged call costs nothing.
* Prompts carry a version string; it's saved with each report so judge/human
  agreement numbers are never mixed across prompt versions.

Authentication: the client picks up `ant auth login` automatically
(or ANTHROPIC_API_KEY if you set one).
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from statistics import median

import anthropic

from .checklist import Checklist
from .models import AudioMetrics, Call, CheckResult, Flag, JudgeOutput, SuggestOutput

MODEL = "claude-opus-5-5"
JUDGE_PROMPT_VERSION = "judge-v3"   # v2: call-plan stages, not-applicable checks; v3: customer reactions
SUGGEST_PROMPT_VERSION = "suggest-v1"
CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "llm_cache"

CALL_GOALS = {
    "first_call": "Introduce Jeffi Stores and offer to build a free website for their shop. "
                  "Goal: a clear yes or no.",
    "follow_up": "The website is ready and a review link was sent on WhatsApp. Take change "
                 "requests live. Goal: they're happy and agree to a free trial.",
    "conversion": "Move them to a paid plan, and later to listing their products on Jeffi Stores.",
}

JUDGE_SYSTEM = """\
You review phone calls made by an AI voice agent for Jeffi Stores (jeffistores.in), \
an e-commerce platform. The agent calls small shop owners in Chennai. Calls are in \
Tamil, and shop owners mix in English words (Tanglish).

Your job is to find exactly where and why the call went wrong, so the team can fix \
the agent before it talks to real customers. Be specific and fair: flag real \
problems a shop owner would notice, not nitpicks, and don't flag a turn that was fine.

About the transcript:
- Tamil is written in English letters (romanized). Spelling is not standardised \
("sollunga" / "solunga"), so never treat spelling as an error.
- Each line is "[turn id] SPEAKER start-end: text".
- Audio facts (reply delays, interruptions, silences, the customer's pitch and \
loudness) were measured by code and are given under each turn. Do not create \
flags just for timing; those are reported separately. Do use them as evidence, \
e.g. an interruption that ignores what the customer was saying.

What to look for in each turn:
- stiff_or_formal: written/formal Tamil (centamil), announcer phrasing, unnatural \
for a friendly local caller.
- rude: dismissive, pushy or disrespectful.
- too_long: a monologue the customer would tune out of on a phone call.
- ignored_customer: doesn't respond to what the customer just said (a question, \
"I'm busy", an objection).
- pitched_too_early / price_too_early: as described by the checklist.
- unclear_ask: the customer can't tell what is being asked of them.
- sentiment_drop: put this on the AGENT turn that caused the customer to become \
less positive.
- factual_or_promise_risk: promises or claims the business might not keep.

For every flag, `quote` must be copied exactly from that turn's text (a short \
phrase is enough) and `translation` must be its English meaning.

Also give, for every turn, a natural English translation, and for customer turns \
a sentiment score from -2 (very negative) to +2 (very positive); agent turns get 0.

The call should follow a plan of stages (listed with the call). Split the call \
into those stages: for each stage that happened, list every turn in it (customer \
turns included), rate how well the agent did it, and add a one-sentence note. A \
stage can come up more than once; leave out stages that never happened.

For every CUSTOMER turn, record how they reacted: pick the reaction id from the \
list given for the stage that turn is in (or "other"), say whether it is a \
question and, if so, the question in plain English, and whether the agent's next \
turn handled it well or poorly.

Finally, give a verdict for each checklist item listed, citing the turn ids that \
are your evidence. If a check's situation never came up (for example the \
customer raised no objection), set applicable to false."""

SUGGEST_SYSTEM = """\
You turn call-review findings into concrete fixes for an AI voice agent run by \
Jeffi Stores. The agent calls small shop owners in Chennai in Tamil/Tanglish.

Rules for good suggestions:
- Each suggestion must be something the team can paste or do: "Change the \
opening line to: ...", "Add to the system prompt: ...", "After the customer says \
they're busy, ask for a callback time instead of continuing".
- Give example wording in natural, colloquial romanized Tanglish as a friendly \
Chennai caller would speak it (not formal written Tamil).
- Merge findings that share one root cause into one suggestion, and order \
suggestions by impact, biggest first.
- Fix the agent's script, prompt, flow or voice settings only. Nothing about the \
customer.
- Say which flag ids each suggestion addresses."""


# ---------------------------------------------------------------- helpers

_client: anthropic.Anthropic | None = None


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic()
    return _client


def _cached_parse(kind: str, system: str, user: str, schema, effort: str):
    """Call Claude with structured output, caching the result by request hash."""
    key = hashlib.sha256(json.dumps([MODEL, kind, system, user, effort]).encode()).hexdigest()[:20]
    path = CACHE_DIR / f"{kind}-{key}.json"
    if path.exists():
        return schema.model_validate_json(path.read_text(encoding="utf-8"))

    resp = client().beta.messages.parse(
        model=MODEL,
        max_tokens=16000,
        system=system,
        messages=[{"role": "user", "content": user}],
        output_config={"effort": effort},
        output_format=schema,
        # If Claude Opus 5.5 declines, the API re-runs the request on a fallback model.
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
    )
    if resp.stop_reason == "refusal":
        raise RuntimeError(f"{kind}: the model declined this request ({resp.stop_details})")
    if resp.stop_reason == "max_tokens":
        raise RuntimeError(f"{kind}: reply was cut off at max_tokens")
    out = resp.parsed_output
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_text(out.model_dump_json(indent=2), encoding="utf-8")
    return out


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s']", " ", s.lower())).strip()


def check_evidence(quote: str, turn_text: str) -> bool:
    """Is the judge's quote really in the turn? Tolerates punctuation/case/spacing."""
    q, t = _norm(quote), _norm(turn_text)
    if not q:
        return False
    if q in t:
        return True
    words = q.split()           # allow minor slips: 80% of the quoted words present in order-free form
    return sum(w in t.split() for w in words) / len(words) >= 0.8


def render_transcript(call: Call, audio: AudioMetrics) -> str:
    ta = {t.turn_id: t for t in audio.turns}
    ev: dict[str, list[str]] = {}
    for e in audio.events:
        if e.turn_id:
            ev.setdefault(e.turn_id, []).append(e.detail)
    cust = [ta[t.id] for t in call.turns
            if t.speaker == "customer" and ta[t.id].pitch_hz and ta[t.id].energy_db is not None]
    base_pitch = median(x.pitch_hz for x in cust) if cust else None
    base_energy = median(x.energy_db for x in cust) if cust else None

    lines = []
    for t in call.turns:
        lines.append(f"[{t.id}] {t.speaker.upper()} {t.start:.1f}-{t.end:.1f}s: {t.text}")
        notes = list(ev.get(t.id, []))
        a = ta[t.id]
        if a.response_delay is not None and not ev.get(t.id):
            notes.append(f"reply delay {a.response_delay:.1f}s")
        if t.speaker == "customer" and base_pitch and a.pitch_hz and a.energy_db is not None:
            notes.append(f"customer voice: pitch {a.pitch_hz - base_pitch:+.0f} Hz, "
                         f"loudness {a.energy_db - base_energy:+.1f} dB vs their usual")
        if notes:
            lines.append("    audio: " + "; ".join(notes))
    return "\n".join(lines)


# ---------------------------------------------------------------- the two stages

def judge(call: Call, audio: AudioMetrics, checklist: Checklist) -> JudgeOutput:
    checks = "\n".join(f"- {c.id}: {c.description}. {c.guidance.strip()}" for c in checklist.llm_checks)
    plan = "\n".join(
        f"{i}. {s.id} ({s.name}){'' if s.required else ' [only if relevant]'}"
        f"{'' if s.ordered else ' [can happen anywhere]'}: {s.goal}"
        + ("\n   customer reactions: " + ", ".join(f"{r.id} ({r.label})" for r in s.reactions)
           if s.reactions else "")
        for i, s in enumerate(checklist.stages, 1))
    user = (
        f"Call type: {call.call_type}. Goal of this call: {CALL_GOALS[call.call_type]}\n"
        f"Duration {audio.duration:.0f}s; agent talk share {audio.talk_ratio_agent:.0%}.\n\n"
        f"CALL PLAN (stages in the intended order)\n{plan or '(none)'}\n\n"
        f"TRANSCRIPT\n{render_transcript(call, audio)}\n\n"
        f"CHECKLIST ITEMS TO JUDGE (give a verdict for each id)\n{checks}"
    )
    return _cached_parse("judge", JUDGE_SYSTEM, user, JudgeOutput, effort="high")


def suggest(call: Call, flags: list[Flag], checks: list[CheckResult],
            agent_prompt: str | None = None) -> SuggestOutput:
    if not flags and all(c.passed is not False for c in checks):
        return SuggestOutput(suggestions=[])
    flag_lines = "\n".join(
        f"- {f.id} [{f.severity}] {f.category} at {f.turn_id or '-'}: {f.explanation}"
        + (f' Quote: "{f.quote}" ({f.translation})' if f.quote else "")
        for f in flags)
    failed = "\n".join(f"- {c.check_id}: {c.description} - {c.reason}" for c in checks if c.passed is False)
    transcript = "\n".join(f"[{t.id}] {t.speaker.upper()}: {t.text}" for t in call.turns)
    user = (
        f"Call type: {call.call_type}. Goal: {CALL_GOALS[call.call_type]}\n\n"
        f"TRANSCRIPT\n{transcript}\n\nFLAGS\n{flag_lines or '(none)'}\n\n"
        f"FAILED CHECKS\n{failed or '(none)'}\n\n"
        + (f"THE AGENT'S CURRENT PROMPT/SCRIPT (quote the exact lines to change)\n{agent_prompt}\n"
           if agent_prompt else
           "The agent's prompt is not available yet; describe changes in terms of what the agent says and does.\n")
    )
    return _cached_parse("suggest", SUGGEST_SYSTEM, user, SuggestOutput, effort="medium")
