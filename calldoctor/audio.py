"""Audio metrics: what the recording shows that the transcript can't.

Design notes
------------
* Code measures, the LLM judges. Delays, overlaps and silences are arithmetic
  on timestamps, which LLMs are bad at, so they're computed here exactly.
* Dual-channel audio makes this simple: each channel holds one speaker, so we
  only need "is there speech in this 20 ms frame?" per channel. That's an
  energy-based voice activity detector (VAD): a frame is speech when it's
  clearly louder than that channel's own noise floor. No ML needed. On noisy
  real lines this can be swapped for webrtcvad or Silero VAD.
* Transcript timestamps from the voice agent may be rough. When audio exists
  we snap each turn's start/end to the speech actually found on its channel.
* Without audio we fall back to the transcript timestamps (source="transcript"),
  and say so in the report.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np

from .models import AudioEvent, AudioMetrics, Call, Speaker, Turn, TurnAudio

# Thresholds (seconds). Shared with the test-call generator so tests and code agree.
SLOW_REPLY = 1.5       # agent takes longer than this to answer the customer
MIN_OVERLAP = 0.3      # agent starts at least this long before the customer finishes
LONG_SILENCE = 3.0     # nobody speaks for this long between turns

FRAME = 0.02           # 20 ms analysis frames
HANGOVER = 0.30        # pauses shorter than this inside speech are still speech
MIN_SPEECH = 0.06      # blips shorter than this are noise (a short "mm" is ~80 ms and counts)


# ---------------------------------------------------------------- voice activity

def frame_db(x: np.ndarray, sr: int) -> np.ndarray:
    n = int(sr * FRAME)
    k = len(x) // n
    rms = np.sqrt((x[: k * n].reshape(k, n) ** 2).mean(axis=1) + 1e-12)
    return 20 * np.log10(rms)


def speech_segments(x: np.ndarray, sr: int) -> list[tuple[float, float]]:
    """Return [(start, end), ...] in seconds where this channel has speech."""
    db = frame_db(x, sr)
    floor = np.percentile(db, 10)                 # the line's background noise
    peak = np.percentile(db, 99)
    threshold = max(floor + 12, peak - 40)        # well above noise, not too far below speech
    voiced = db > threshold

    segs, start = [], None
    for i, v in enumerate(voiced):
        if v and start is None:
            start = i
        elif not v and start is not None:
            segs.append([start * FRAME, i * FRAME])
            start = None
    if start is not None:
        segs.append([start * FRAME, len(voiced) * FRAME])

    merged: list[list[float]] = []                # bridge short pauses inside speech
    for s, e in segs:
        if merged and s - merged[-1][1] < HANGOVER:
            merged[-1][1] = e
        else:
            merged.append([s, e])
    return [(round(s, 3), round(e, 3)) for s, e in merged if e - s >= MIN_SPEECH]


def snap_turn(turn: Turn, segs: list[tuple[float, float]], slack: float = 0.4) -> tuple[float, float]:
    """Move a turn's edges onto the speech actually present on its channel."""
    hits = [(s, e) for s, e in segs if e > turn.start - slack and s < turn.end + slack]
    if not hits:
        return turn.start, turn.end
    return max(hits[0][0], turn.start - slack), min(hits[-1][1], turn.end + slack)


# ---------------------------------------------------------------- per-turn voice features

def pitch_hz(x: np.ndarray, sr: int) -> float | None:
    """Median pitch of voiced 40 ms frames, by autocorrelation (75-400 Hz)."""
    n = int(sr * 0.04)
    lo, hi = int(sr / 400), int(sr / 75)
    if len(x) < n:
        return None
    peak_rms = np.sqrt((x ** 2).mean()) + 1e-9
    values = []
    for i in range(0, len(x) - n, n // 2):
        f = x[i: i + n] - x[i: i + n].mean()
        if np.sqrt((f ** 2).mean()) < peak_rms * 0.5:   # skip quiet/unvoiced frames
            continue
        ac = np.correlate(f, f, mode="full")[n - 1:]
        if ac[0] <= 0:
            continue
        lag = lo + int(np.argmax(ac[lo:hi]))
        if ac[lag] / ac[0] > 0.3:                       # clearly periodic = voiced
            values.append(sr / lag)
    return round(float(np.median(values)), 1) if values else None


def turn_features(x: np.ndarray, sr: int, start: float, end: float, words: int) -> dict:
    seg = x[int(start * sr): int(end * sr)]
    if len(seg) < sr * 0.1:
        return {}
    db = frame_db(seg, sr)
    loud = db[db > db.max() - 30]
    dur = end - start
    return {
        "pitch_hz": pitch_hz(seg, sr),
        "energy_db": round(float(loud.mean()), 1) if len(loud) else None,
        "speech_rate": round(words / dur, 2) if dur > 0 else None,
    }


# ---------------------------------------------------------------- main entry

def analyze(call: Call, folder: str | Path) -> AudioMetrics:
    channels: dict[Speaker, np.ndarray] = {}
    sr = 0
    if call.audio is not None:
        import soundfile as sf

        data, sr = sf.read(str(Path(folder) / call.audio.file), dtype="float32", always_2d=True)
        if data.shape[1] >= 2:
            for who, idx in call.audio.channels.items():
                channels[who] = data[:, idx]
        # Mono recordings would need speaker diarization; until then we use
        # transcript timestamps and skip per-channel features.

    # 1. turn times: snapped to real speech when we have per-speaker channels
    times: dict[str, tuple[float, float]] = {}
    segs: dict[Speaker, list[tuple[float, float]]] = {}
    if channels:
        segs = {who: speech_segments(x, sr) for who, x in channels.items()}
        for t in call.turns:
            times[t.id] = snap_turn(t, segs[t.speaker])
    else:
        times = {t.id: (t.start, t.end) for t in call.turns}

    # 2. gaps between consecutive turns -> delays, interruptions, silences
    events: list[AudioEvent] = []
    turn_audio: dict[str, TurnAudio] = {t.id: TurnAudio(turn_id=t.id) for t in call.turns}
    agent_delays: list[float] = []
    for prev, cur in zip(call.turns, call.turns[1:]):
        p_end = times[prev.id][1]
        c_start = times[cur.id][0]
        gap = round(c_start - p_end, 2)
        switch = prev.speaker != cur.speaker

        if switch and gap >= 0:
            turn_audio[cur.id].response_delay = gap
            if cur.speaker == "agent":
                agent_delays.append(gap)

        if switch and cur.speaker == "agent" and -gap >= MIN_OVERLAP:
            events.append(AudioEvent(
                kind="interruption", start=c_start, end=p_end, turn_id=cur.id, value=-gap,
                detail=f"Agent started talking {-gap:.1f}s before the customer finished."))
        elif gap >= LONG_SILENCE:
            events.append(AudioEvent(
                kind="long_silence", start=p_end, end=c_start, turn_id=cur.id, value=gap,
                detail=f"{gap:.1f}s of silence before {cur.speaker} spoke."))
        elif switch and cur.speaker == "agent" and gap > SLOW_REPLY:
            events.append(AudioEvent(
                kind="slow_reply", start=p_end, end=c_start, turn_id=cur.id, value=gap,
                detail=f"Agent took {gap:.1f}s to reply."))

    # 3. per-turn voice features (only possible with audio)
    if channels:
        for t in call.turns:
            s, e = times[t.id]
            feats = turn_features(channels[t.speaker], sr, s, e, len(t.text.split()))
            for k, v in feats.items():
                setattr(turn_audio[t.id], k, v)

    # 4. talk time and ratio
    if channels:
        talk = {who: round(sum(e - s for s, e in segs[who]), 2) for who in ("agent", "customer")}
        duration = round(max(len(x) for x in channels.values()) / sr, 2)
    else:
        talk = {who: round(sum(t.end - t.start for t in call.turns if t.speaker == who), 2)
                for who in ("agent", "customer")}
        duration = round(max(t.end for t in call.turns), 2)
    total = (talk["agent"] + talk["customer"]) or 1.0

    return AudioMetrics(
        source="audio" if channels else "estimated" if call.timing_note else "transcript",
        duration=duration,
        talk_time=talk,
        talk_ratio_agent=round(talk["agent"] / total, 3),
        response_delays=agent_delays,
        median_agent_delay=round(float(np.median(agent_delays)), 2) if agent_delays else None,
        p90_agent_delay=round(float(np.percentile(agent_delays, 90)), 2) if agent_delays else None,
        events=events,
        turns=list(turn_audio.values()),
    )
