"""The data contract every stage of Call Doctor shares.

Design note: everything flows through these Pydantic models. Real calls, test
fixtures, speech-to-text output and (later) the customer simulator all get
converted into a `Call`. Every later stage only ever sees a `Call`, so it never
cares where the call came from.
"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator

Speaker = Literal["agent", "customer"]
Severity = Literal["low", "medium", "high"]

# Every call belongs to a campaign (a folder in campaigns/ with an instruction.md and
# the call plan made from it). Older files said "call_type": "first_call" instead.
DEFAULT_CAMPAIGN = "website_proposal"
LEGACY_CAMPAIGNS = {"first_call": DEFAULT_CAMPAIGN}


def _legacy_campaign(data):
    if isinstance(data, dict) and "campaign" not in data and "call_type" in data:
        data = dict(data)
        old = data.pop("call_type")
        data["campaign"] = LEGACY_CAMPAIGNS.get(old, old)
    return data


# ---------------------------------------------------------------- input

class Turn(BaseModel):
    id: str                      # "t1", "t2", ... stable id other stages point at
    speaker: Speaker
    start: float                 # seconds from call start
    end: float
    text: str                    # as transcribed (romanized Tanglish for now)


class AudioRef(BaseModel):
    file: str                    # path relative to the call folder
    channels: dict[Speaker, int] = {"agent": 0, "customer": 1}


class Call(BaseModel):
    call_id: str
    campaign: str = DEFAULT_CAMPAIGN
    language: str = "ta-en-romanized"
    audio: Optional[AudioRef] = None
    timing_note: str = ""        # set when the transcript had no times and they were worked out from the recording
    turns: list[Turn]

    _legacy = model_validator(mode="before")(_legacy_campaign)


# ---------------------------------------------------------------- audio metrics

class AudioEvent(BaseModel):
    """Something the audio shows that a transcript can't."""
    kind: Literal["slow_reply", "interruption", "long_silence"]
    start: float
    end: float
    turn_id: Optional[str] = None   # the turn the event belongs to, if any
    value: float                    # seconds (delay, overlap length, silence length)
    detail: str


class TurnAudio(BaseModel):
    turn_id: str
    response_delay: Optional[float] = None  # gap before this turn when the speaker changes
    pitch_hz: Optional[float] = None         # median voiced pitch
    energy_db: Optional[float] = None        # mean loudness
    speech_rate: Optional[float] = None      # words per second (from transcript words / speech time)


class AudioMetrics(BaseModel):
    # "transcript" = timestamps only, less precise; "estimated" = matched to a one-channel recording (align.py)
    source: Literal["audio", "transcript", "estimated"]
    duration: float
    talk_time: dict[Speaker, float]
    talk_ratio_agent: float                  # agent talk / total talk
    response_delays: list[float]             # agent reply delays, seconds
    median_agent_delay: Optional[float]
    p90_agent_delay: Optional[float]
    events: list[AudioEvent]
    turns: list[TurnAudio]


# ---------------------------------------------------------------- LLM judge output
# These models double as the JSON schema Claude must answer in (structured outputs).

class JudgeFlag(BaseModel):
    turn_id: str = Field(description="id of the turn the problem is in, e.g. 't5'")
    category: Literal[
        "stiff_or_formal", "rude", "too_long", "ignored_customer",
        "pitched_too_early", "price_too_early", "unclear_ask",
        "sentiment_drop", "factual_or_promise_risk", "other",
    ]
    severity: Severity
    quote: str = Field(description="exact words copied from that turn's text")
    translation: str = Field(description="English translation of the quote")
    explanation: str = Field(description="why this is a problem, one or two sentences")


class TurnReading(BaseModel):
    turn_id: str
    translation: str = Field(description="natural English translation of the whole turn")
    sentiment: int = Field(description="customer turns only: -2 very negative .. +2 very positive; agent turns: 0")


class CheckVerdict(BaseModel):
    check_id: str
    applicable: bool = Field(default=True, description="false if the situation never came up (e.g. no objection raised)")
    passed: bool
    turn_ids: list[str] = Field(description="turns that are the evidence for this verdict")
    reason: str


class StageReading(BaseModel):
    stage_id: str = Field(description="one of the stage ids listed in the call plan")
    turn_ids: list[str] = Field(description="every turn that belongs to this stage, customer turns included; a stage may come up more than once")
    quality: Literal["good", "ok", "poor"]
    note: str = Field(description="one sentence: what happened in this stage and what was good or bad")


class ReactionReading(BaseModel):
    turn_id: str = Field(description="a CUSTOMER turn id")
    reaction_id: str = Field(description="one of the reaction ids listed for the stage this turn is in, or 'other'")
    is_question: bool
    question_en: Optional[str] = Field(default=None, description="if a question: the question in plain English, e.g. 'Is it really free?'")
    agent_handled: Literal["well", "poorly"] = Field(description="did the agent's next turn respond to this well?")


class JudgeOutput(BaseModel):
    turns: list[TurnReading]
    stages: list[StageReading] = []
    reactions: list[ReactionReading] = []
    flags: list[JudgeFlag]
    checks: list[CheckVerdict]
    summary: str = Field(description="two or three sentences: how the call went and the biggest problem")


class Suggestion(BaseModel):
    flag_ids: list[str] = Field(description="ids of the flags this fix addresses, e.g. ['f2', 'f5']")
    target: Literal["opening_line", "script_line", "system_prompt", "flow", "voice_settings"]
    change: str = Field(description="the concrete change, e.g. 'Change the opening line to: ...'")
    example_tanglish: Optional[str] = Field(default=None, description="example wording in romanized Tanglish, if relevant")
    rationale: str


class SuggestOutput(BaseModel):
    suggestions: list[Suggestion]


# ---------------------------------------------------------------- final report

class Flag(BaseModel):
    """A judge flag or audio event, merged into one list for the dashboard."""
    id: str                       # "f1", "f2", ...
    source: Literal["llm", "audio"]
    turn_id: Optional[str]
    start: float
    end: float
    category: str
    severity: Severity
    quote: Optional[str] = None
    translation: Optional[str] = None
    explanation: str
    evidence_ok: bool = True      # False if the judge's quote isn't really in that turn


class CheckResult(BaseModel):
    check_id: str
    description: str
    kind: Literal["rule", "llm"]
    stage: str = "overall"
    weight: float
    passed: Optional[bool]        # None = could not be evaluated
    reason: str
    turn_ids: list[str] = []


class StageSpan(BaseModel):
    start: float
    end: float
    turn_ids: list[str]


class StageResult(BaseModel):
    """What happened in one stage of the call plan."""
    stage_id: str
    name: str
    goal: str
    required: bool
    status: Literal["good", "problems", "missed", "not_needed"]
    status_reasons: list[str]          # why it got that status, in plain words
    spans: list[StageSpan]             # where in the call it happened (may be more than once)
    turn_ids: list[str]
    duration: float                    # seconds spent in this stage
    agent_share: Optional[float]       # agent's share of talk inside the stage
    out_of_order: Optional[str] = None # e.g. "came before Discovery"
    check_ids: list[str]
    flag_ids: list[str]
    mood_in: Optional[int] = None      # customer sentiment at the first customer turn of the stage
    mood_out: Optional[int] = None     # ... and at the last
    quality: Optional[str] = None      # the AI judge's rating, when available
    note: Optional[str] = None         # the AI judge's one-line summary, when available


class StagePlan(BaseModel):
    source: Literal["llm", "keywords"]   # who split the call into stages
    expected: list[str]                  # stage ids in the planned order
    actual: list[str]                    # stage ids in the order they happened (runs collapsed)
    stages: list[StageResult]


class CustomerReaction(BaseModel):
    """How the customer reacted in one turn, for the cross-call Reactions tree."""
    turn_id: str
    stage_id: str
    reaction_id: str                   # from the stage's list in the YAML, or "other"
    is_question: bool
    question_en: Optional[str] = None
    agent_handled: Literal["well", "poorly", "unknown"]
    source: Literal["llm", "keywords"]


class Report(BaseModel):
    call_id: str
    campaign: str = DEFAULT_CAMPAIGN
    score: float                  # 0..100, weighted by checklist
    summary: str
    checks: list[CheckResult]
    flags: list[Flag]
    suggestions: list[Suggestion]
    turns: list[Turn]
    translations: dict[str, str]  # turn_id -> English
    sentiment: dict[str, int]     # customer turn_id -> -2..+2
    audio: AudioMetrics
    plan: Optional[StagePlan] = None
    reactions: list[CustomerReaction] = []
    versions: dict[str, str]      # checklist / prompt / model versions that produced this
    timing_note: str = ""         # how the times were worked out, when the transcript had none
    warnings: list[str] = []      # e.g. "LLM judge unavailable: ..." (report is partial)
    created_at: str

    _legacy = model_validator(mode="before")(_legacy_campaign)
