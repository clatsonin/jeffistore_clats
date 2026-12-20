"""Ingest: turn whatever files we have for a call into one `Call`.

Accepted inputs, in a call folder:
  * call.json        - the standard format (see README), or
  * transcript.txt   - a simple text transcript, one turn per line:
                         [00:01.2 - 00:04.5] Agent: Vanakkam sir ...
                         [00:05.0 - 00:06.1] Customer: Haan sollunga
    plus optional meta.json  {"call_id": ..., "call_type": ...}
  * call.wav / call.mp3 next to either of the above is picked up as the audio.

  * audio only (stereo, agent on the left channel): turns are cut from where each
    side is speaking, with no text. That gives the timing analysis (slow replies,
    talking over the customer, silences) but no AI judging until speech-to-text
    arrives in a later version.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from .models import DEFAULT_CAMPAIGN, LEGACY_CAMPAIGNS, AudioRef, Call, Turn

AUDIO_NAMES = ("call.wav", "call.mp3", "call.flac", "call.ogg")
_LINE = re.compile(
    r"^\s*\[(?P<s>[\d:.]+)\s*-\s*(?P<e>[\d:.]+)\]\s*(?P<who>agent|customer|bot|ai|user|caller)\s*:\s*(?P<text>.+)$",
    re.IGNORECASE,
)
_WHO = {"agent": "agent", "bot": "agent", "ai": "agent",
        "customer": "customer", "user": "customer", "caller": "customer"}


def _seconds(stamp: str) -> float:
    """'83.5', '01:23.5' or '00:01:23.5' -> seconds."""
    total = 0.0
    for part in stamp.split(":"):
        total = total * 60 + float(part)
    return total


def parse_text_transcript(text: str) -> list[Turn]:
    turns: list[Turn] = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        m = _LINE.match(line)
        if not m:
            raise ValueError(f"transcript line {n} not understood: {line!r}")
        turns.append(Turn(
            id=f"t{len(turns) + 1}",
            speaker=_WHO[m["who"].lower()],
            start=_seconds(m["s"]),
            end=_seconds(m["e"]),
            text=m["text"].strip(),
        ))
    return turns


def turns_from_audio(path: Path, join_gap: float = 0.8) -> list[Turn]:
    """Untranscribed stereo call -> turns from each channel's speech, text left empty."""
    import soundfile as sf

    from .audio import speech_segments

    x, sr = sf.read(str(path), always_2d=True)
    if x.shape[1] < 2:
        raise ValueError(f"{path.name}: audio-only calls need stereo audio "
                         "(agent on one channel, customer on the other); upload a transcript too")
    spans = []
    for ch, who in ((0, "agent"), (1, "customer")):
        merged: list[list[float]] = []
        for s, e in speech_segments(x[:, ch], sr):
            if merged and s - merged[-1][1] < join_gap:
                merged[-1][1] = e
            else:
                merged.append([s, e])
        spans += [(s, e, who) for s, e in merged]
    spans.sort()
    return [Turn(id=f"t{i}", speaker=who, start=round(s, 2), end=round(e, 2), text="")
            for i, (s, e, who) in enumerate(spans, 1)]


def validate(call: Call) -> Call:
    """Catch broken input early, with a clear message, instead of deep in a later stage."""
    if not call.turns:
        raise ValueError(f"{call.call_id}: call has no turns")
    ids = [t.id for t in call.turns]
    if len(set(ids)) != len(ids):
        raise ValueError(f"{call.call_id}: duplicate turn ids")
    for t in call.turns:
        if t.end < t.start:
            raise ValueError(f"{call.call_id}: turn {t.id} ends before it starts")
    call.turns.sort(key=lambda t: t.start)
    return call


def _campaign(meta: dict) -> str:
    c = meta.get("campaign") or meta.get("call_type") or DEFAULT_CAMPAIGN
    return LEGACY_CAMPAIGNS.get(c, c)


def load_call(folder: str | Path) -> Call:
    folder = Path(folder)
    if (folder / "call.json").exists():
        call = Call.model_validate_json((folder / "call.json").read_text(encoding="utf-8"))
    elif (folder / "transcript.txt").exists():
        meta = {}
        if (folder / "meta.json").exists():
            meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        call = Call(
            call_id=meta.get("call_id", folder.name),
            campaign=_campaign(meta),
            turns=parse_text_transcript((folder / "transcript.txt").read_text(encoding="utf-8")),
        )
    elif audio := next((folder / n for n in AUDIO_NAMES if (folder / n).exists()), None):
        meta = {}
        if (folder / "meta.json").exists():
            meta = json.loads((folder / "meta.json").read_text(encoding="utf-8"))
        call = Call(call_id=meta.get("call_id", folder.name),
                    campaign=_campaign(meta),
                    audio=AudioRef(file=audio.name), turns=turns_from_audio(audio))
    else:
        raise FileNotFoundError(f"{folder}: no call.json, transcript.txt or call audio")

    if call.audio is None:
        for name in AUDIO_NAMES:
            if (folder / name).exists():
                call.audio = AudioRef(file=name)
                break
    return validate(call)
