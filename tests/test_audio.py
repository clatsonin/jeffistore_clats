"""Audio metrics must find exactly the faults planted in the test calls."""
import json
from pathlib import Path

import pytest

from calldoctor import audio
from calldoctor.ingest import load_call
from calldoctor.models import Call

CALLS = Path(__file__).resolve().parent.parent / "fixtures" / "calls"
IDS = sorted(p.name for p in CALLS.iterdir() if (p / "truth.json").exists())


@pytest.mark.parametrize("call_id", IDS)
def test_finds_planted_events(call_id):
    folder = CALLS / call_id
    truth = json.loads((folder / "truth.json").read_text())
    m = audio.analyze(load_call(folder), folder)

    assert m.source == "audio"
    found = sorted((e.kind, e.turn_id) for e in m.events)
    expected = sorted((e["kind"], e["turn_id"]) for e in truth["events"])
    assert found == expected

    by_turn = {(e.kind, e.turn_id): e.value for e in m.events}
    for e in truth["events"]:
        assert by_turn[(e["kind"], e["turn_id"])] == pytest.approx(e["value"], abs=0.15)


@pytest.mark.parametrize("call_id", IDS)
def test_voice_features_present(call_id):
    folder = CALLS / call_id
    m = audio.analyze(load_call(folder), folder)
    assert 0 < m.talk_ratio_agent < 1
    assert all(t.energy_db is not None for t in m.turns)
    pitched = [t.pitch_hz for t in m.turns if t.pitch_hz]
    assert len(pitched) >= len(m.turns) - 1
    assert all(60 < p < 420 for p in pitched)


def test_transcript_only_fallback():
    call = Call.model_validate({
        "call_id": "x", "turns": [
            {"id": "t1", "speaker": "agent", "start": 0, "end": 3, "text": "Vanakkam"},
            {"id": "t2", "speaker": "customer", "start": 3.5, "end": 5, "text": "Sollunga"},
            {"id": "t3", "speaker": "agent", "start": 7.0, "end": 9, "text": "Sari"},
            {"id": "t4", "speaker": "customer", "start": 8.5, "end": 9.5, "text": "Haan"},
            {"id": "t5", "speaker": "agent", "start": 9.0, "end": 10, "text": "Ok"},
            {"id": "t6", "speaker": "customer", "start": 14, "end": 15, "text": "Mm"},
        ]})
    m = audio.analyze(call, ".")
    assert m.source == "transcript"
    assert sorted((e.kind, e.turn_id) for e in m.events) == [
        ("interruption", "t5"), ("long_silence", "t6"), ("slow_reply", "t3")]
