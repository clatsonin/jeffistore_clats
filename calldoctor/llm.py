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

Where the AI runs (CALLDOCTOR_AI):
* "claude-code" (the default when Claude Code is installed): each request runs
  `claude -p` in print mode, so it uses the Claude Code plan you're signed in
  with, not API credits. Tools, plugins, connectors and settings are all
  switched off for these runs, so each request carries only our prompt
  (about a thousand tokens of overhead instead of hundreds of thousands).
* "off": no AI at all (the tests use this; everything falls back to keywords).
* "api": the Anthropic API, authenticated by `ant auth login` or
  ANTHROPIC_API_KEY. Needs API credits on that account.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from statistics import median

from . import jobs
from .checklist import Checklist
from .models import AudioMetrics, Call, CheckResult, Flag, JudgeOutput, SuggestOutput

MODEL = "claude-opus-5-5"
JUDGE_PROMPT_VERSION = "judge-v5"   # v2: call-plan stages, not-applicable checks; v3: customer reactions; v4: campaign goal from the plan
SUGGEST_PROMPT_VERSION = "suggest-v1"
CACHE_DIR = Path(__file__).resolve().parent.parent / "data" / "llm_cache"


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
turn handled it well or poorly. If the customer shows they dislike talking to an AI \
voice (asks whether it's a machine, a robot or a recording, says the voice sounds \
robotic, or wants a real person), use the reaction id "dislikes_ai", whatever the stage.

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

_client = None


def client():
    """The API client. The library is thousands of files and slow to load, so only when an API key is really used."""
    global _client
    if _client is None:
        import anthropic
        _client = anthropic.Anthropic()
    return _client


class AIUnavailable(RuntimeError):
    """The AI couldn't answer (not signed in, usage limit reached, timed out ...)."""


def errors() -> tuple:
    """What to catch around a Claude call. The library's own errors only exist once client() has loaded it."""
    lib = sys.modules.get("anthropic")
    return (AIUnavailable, lib.APIError) if lib else (AIUnavailable,)


def claude_code_exe() -> str | None:
    """The Claude Code executable. On Windows the npm 'claude' is a script wrapper, so use the real exe."""
    npm = Path(os.environ.get("APPDATA", "")) / "npm" / "node_modules" / "@anthropic-ai" / "claude-code" / "bin" / "claude.exe"
    if npm.exists():
        return str(npm)
    return shutil.which("claude.exe") or shutil.which("claude")


def backend() -> str:
    want = os.environ.get("CALLDOCTOR_AI", "").strip().lower()
    if want in ("api", "claude-code", "off"):
        return want
    return "claude-code" if claude_code_exe() else "api"


def _via_claude_code(kind: str, system: str, user: str, schema, effort: str):
    exe = claude_code_exe()
    if not exe:
        raise AIUnavailable("Claude Code isn't installed on this machine")
    # A clean environment: no settings, plugins, connectors, skills or tools, just our prompt.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDECODE", "CLAUDE_CODE"))}
    with tempfile.TemporaryDirectory() as tmp:
        sys_file = Path(tmp) / "system.txt"
        sys_file.write_text(system, encoding="utf-8")
        p = subprocess.Popen(
            [exe, "-p", "--output-format", "json", "--json-schema", json.dumps(schema.model_json_schema()),
             "--system-prompt-file", str(sys_file), "--model", "opus", "--effort", effort,
             "--tools", "", "--no-session-persistence", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
             "--disable-slash-commands", "--setting-sources", ""],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", env=env, cwd=tmp)
        try:
            with p, jobs.waiting_for(p):            # the dashboard's Stop button can end it
                try:
                    stdout, stderr = p.communicate(user, timeout=900)
                except BaseException:               # too long, or Ctrl+C: don't leave it running
                    p.kill()
                    raise
        except subprocess.TimeoutExpired:
            raise AIUnavailable(f"{kind}: Claude Code took longer than 15 minutes")
    try:
        out = json.loads(stdout)
    except ValueError:
        raise AIUnavailable(f"{kind}: Claude Code failed: {(stderr or stdout).strip()[:300]}")
    if out.get("is_error") or out.get("structured_output") is None:
        raise AIUnavailable(f"{kind}: Claude Code: {str(out.get('result') or out.get('subtype'))[:300]}")
    return schema.model_validate(out["structured_output"])


def _cached_parse(kind: str, system: str, user: str, schema, effort: str):
    """Call Claude with structured output, caching the result by request hash."""
    key = hashlib.sha256(json.dumps([MODEL, kind, system, user, effort]).encode()).hexdigest()[:20]
    path = CACHE_DIR / f"{kind}-{key}.json"
    if path.exists():
        return schema.model_validate_json(path.read_text(encoding="utf-8"))

    if backend() == "off":
        raise AIUnavailable("AI is switched off (CALLDOCTOR_AI=off)")
    if backend() == "claude-code":
        out = _via_claude_code(kind, system, user, schema, effort)
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(out.model_dump_json(indent=2), encoding="utf-8")
        return out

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


def why_unavailable(e: Exception) -> str:
    """A short, plain reason Claude couldn't be used, for notes on the pages."""
    msg = str(getattr(e, "message", e))
    if "credit balance" in msg:
        return "the Anthropic account has no API credits"
    if "limit" in msg.lower() and backend() == "claude-code":
        return "the Claude Code plan's usage limit was reached; it resets later"
    return msg if len(msg) < 160 else msg[:157] + "..."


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
        f"Campaign: {checklist.name or call.campaign}. Goal of this call: {checklist.goal}\n"
        f"Duration {audio.duration:.0f}s; agent talk share {audio.talk_ratio_agent:.0%}.\n\n"
        f"CALL PLAN (stages in the intended order)\n{plan or '(none)'}\n\n"
        f"TRANSCRIPT\n{render_transcript(call, audio)}\n\n"
        f"CHECKLIST ITEMS TO JUDGE (give a verdict for each id)\n{checks}"
    )
    return _cached_parse("judge", JUDGE_SYSTEM, user, JudgeOutput, effort="high")


def suggest(call: Call, flags: list[Flag], checks: list[CheckResult],
            agent_prompt: str | None = None, goal: str = "") -> SuggestOutput:
    if not flags and all(c.passed is not False for c in checks):
        return SuggestOutput(suggestions=[])
    flag_lines = "\n".join(
        f"- {f.id} [{f.severity}] {f.category} at {f.turn_id or '-'}: {f.explanation}"
        + (f' Quote: "{f.quote}" ({f.translation})' if f.quote else "")
        for f in flags)
    failed = "\n".join(f"- {c.check_id}: {c.description} - {c.reason}" for c in checks if c.passed is False)
    transcript = "\n".join(f"[{t.id}] {t.speaker.upper()}: {t.text}" for t in call.turns)
    user = (
        f"Campaign: {call.campaign}. Goal: {goal}\n\n"
        f"TRANSCRIPT\n{transcript}\n\nFLAGS\n{flag_lines or '(none)'}\n\n"
        f"FAILED CHECKS\n{failed or '(none)'}\n\n"
        + (f"THE AGENT'S CURRENT PROMPT/SCRIPT (quote the exact lines to change)\n{agent_prompt}\n"
           if agent_prompt else
           "The agent's prompt is not available yet; describe changes in terms of what the agent says and does.\n")
    )
    return _cached_parse("suggest", SUGGEST_SYSTEM, user, SuggestOutput, effort="medium")
