"""Build test calls with known, planted faults.

For each script in fixtures/scripts/*.yaml this:
  1. voices every turn with a Microsoft Tamil neural voice (edge-tts),
     the agent and the customer with different voices;
  2. places each turn on its own channel (agent = left, customer = right)
     using the script's gaps, so a gap of 2.8 is a 2.8 s slow reply and a
     gap of -0.9 means the agent starts 0.9 s before the customer finishes;
  3. writes, into fixtures/calls/<call_id>/:
       call.wav    stereo, 8 kHz, like a dual-channel Twilio recording
       call.json   the transcript in the standard format (romanized Tanglish),
                   with exact start/end times
       truth.json  the audio events Call Doctor *should* find

Design note: because we place every turn ourselves, we know the right answer.
That makes these calls a test oracle for the audio metrics.

Run:  .venv\\Scripts\\python fixtures\\generate.py
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import sys
from pathlib import Path

import numpy as np
import soundfile as sf
import yaml

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT.parent))
from calldoctor.audio import LONG_SILENCE, MIN_OVERLAP, SLOW_REPLY  # noqa: E402

VOICES = {"agent": "ta-IN-PallaviNeural", "customer": "ta-IN-ValluvarNeural"}
SR = 8000                       # telephone sample rate
CACHE = ROOT / ".tts_cache"
CHANNEL = {"agent": 0, "customer": 1}


async def tts(text: str, voice: str) -> np.ndarray:
    """Tamil text -> mono float32 at 8 kHz, leading/trailing silence trimmed."""
    import edge_tts

    CACHE.mkdir(exist_ok=True)
    key = hashlib.sha1(f"{voice}|{text}".encode()).hexdigest()[:16]
    path = CACHE / f"{key}.mp3"
    if not path.exists():
        await edge_tts.Communicate(text, voice).save(str(path))
    audio, sr = sf.read(io.BytesIO(path.read_bytes()), dtype="float32")
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    audio = resample(audio, sr, SR)
    return trim(audio)


def resample(x: np.ndarray, sr_in: int, sr_out: int) -> np.ndarray:
    if sr_in == sr_out:
        return x
    # crude low-pass (moving average) before decimating, to limit aliasing
    k = max(1, round(sr_in / sr_out))
    if k > 1:
        x = np.convolve(x, np.ones(k) / k, mode="same")
    t_out = np.arange(int(len(x) * sr_out / sr_in)) / sr_out
    return np.interp(t_out, np.arange(len(x)) / sr_in, x).astype(np.float32)


def trim(x: np.ndarray, frame: int = 80) -> np.ndarray:
    """Cut the TTS engine's own padding so turn times match the speech exactly."""
    n = len(x) // frame
    rms = np.sqrt((x[: n * frame].reshape(n, frame) ** 2).mean(axis=1) + 1e-12)
    voiced = np.where(rms > rms.max() * 0.05)[0]
    if len(voiced) == 0:
        return x
    return x[voiced[0] * frame: (voiced[-1] + 1) * frame]


def expected_events(turns: list[dict]) -> list[dict]:
    """The events our audio stage should find, derived from the script's gaps."""
    events = []
    for i in range(1, len(turns)):
        prev, cur = turns[i - 1], turns[i]
        gap = cur["gap"]
        turn_id = f"t{i + 1}"
        if gap < 0 and -gap >= MIN_OVERLAP and cur["speaker"] == "agent":
            events.append({"kind": "interruption", "turn_id": turn_id, "value": -gap})
        elif gap >= LONG_SILENCE:
            events.append({"kind": "long_silence", "turn_id": turn_id, "value": gap})
        elif gap > SLOW_REPLY and cur["speaker"] == "agent" and prev["speaker"] == "customer":
            events.append({"kind": "slow_reply", "turn_id": turn_id, "value": gap})
    return events


async def build(script_path: Path) -> None:
    script = yaml.safe_load(script_path.read_text(encoding="utf-8"))
    clips = [await tts(t["tamil"], VOICES[t["speaker"]]) for t in script["turns"]]

    # lay the turns out on a timeline
    turns_out, cursor = [], float(script.get("lead_in", 0.5))
    for i, (t, clip) in enumerate(zip(script["turns"], clips)):
        start = cursor + (t["gap"] if i else 0.0)
        end = start + len(clip) / SR
        turns_out.append({"id": f"t{i + 1}", "speaker": t["speaker"],
                          "start": round(start, 3), "end": round(end, 3), "text": t["roman"]})
        cursor = end

    total = int((cursor + 1.0) * SR)
    stereo = np.zeros((total, 2), dtype=np.float32)
    for t, clip in zip(turns_out, clips):
        s = int(t["start"] * SR)
        stereo[s: s + len(clip), CHANNEL[t["speaker"]]] += clip * 0.8
    # a faint noise floor, like a real phone line, so silence detection is tested honestly
    rng = np.random.default_rng(7)
    stereo += rng.normal(0, 0.002, stereo.shape).astype(np.float32)
    stereo = np.clip(stereo, -1, 1)

    out = ROOT / "calls" / script["call_id"]
    out.mkdir(parents=True, exist_ok=True)
    sf.write(out / "call.wav", stereo, SR, subtype="PCM_16")
    call = {"call_id": script["call_id"], "call_type": script["call_type"],
            "language": "ta-en-romanized",
            "audio": {"file": "call.wav", "channels": CHANNEL},
            "turns": turns_out}
    (out / "call.json").write_text(json.dumps(call, ensure_ascii=False, indent=2), encoding="utf-8")
    truth = {"events": expected_events(script["turns"]),
             "turns": [{"id": t["id"], "start": t["start"], "end": t["end"]} for t in turns_out]}
    (out / "truth.json").write_text(json.dumps(truth, indent=2), encoding="utf-8")
    print(f"{script['call_id']}: {len(turns_out)} turns, {cursor:.1f}s, "
          f"{len(truth['events'])} planted audio events -> {out}")


async def main() -> None:
    for path in sorted((ROOT / "scripts").glob("*.yaml")):
        await build(path)


if __name__ == "__main__":
    asyncio.run(main())
