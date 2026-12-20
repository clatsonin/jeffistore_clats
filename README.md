# Call Doctor

Finds exactly where and why a Jeffi Stores voice-agent call went wrong, so the
agent can be fixed before it talks to real customers. It only **reads** call
files; it never changes the agent.

```
call bundle (call.json + call.wav)
  → ingest → audio metrics (code) → Claude judge → checklist score
  → merged flags → Claude fix suggestions → report + dashboard
```

## Run it

```powershell
cd C:\Users\clats\call_doctor
.\.venv\Scripts\python -m calldoctor.cli analyze fixtures\calls\fc_bad fixtures\calls\fc_good fixtures\calls\fc_mixed
.\.venv\Scripts\python -m calldoctor.cli serve        # http://127.0.0.1:8000
.\.venv\Scripts\python -m pytest                       # tests (no API cost)
```

Claude access comes from `ant auth login` (or `ANTHROPIC_API_KEY`). If Claude
is unavailable, reports are still made with audio flags and rule checks, and
show a warning. Claude results are cached in `data/llm_cache/`, so re-running an
unchanged call is free.

## Folder layout

| Path | What |
|---|---|
| `calldoctor/models.py` | The data contract every stage shares |
| `calldoctor/ingest.py` | Loads a call folder (`call.json` or `transcript.txt`) |
| `calldoctor/audio.py` | Reply delays, interruptions, silences, talk ratio, pitch/loudness |
| `calldoctor/checklist.py` | Loads `checklists/<call_type>.yaml`, rule checks, score |
| `calldoctor/llm.py` | Claude judge + fix suggester (prompts live here) |
| `calldoctor/pipeline.py` | Runs all stages, writes `data/reports/<id>.json` |
| `calldoctor/web.py`, `templates/` | Dashboard |
| `checklists/first_call.yaml` | **Edit this** to change what a first call is judged on |
| `fixtures/scripts/*.yaml` | Test-call scripts with planted faults |
| `fixtures/generate.py` | Voices the scripts into stereo test calls (`fixtures/calls/`) |

## Call format (`call.json`)

```json
{
  "call_id": "fc_001", "call_type": "first_call", "language": "ta-en-romanized",
  "audio": {"file": "call.wav", "channels": {"agent": 0, "customer": 1}},
  "turns": [
    {"id": "t1", "speaker": "agent", "start": 0.4, "end": 4.1, "text": "Vanakkam sir, ..."},
    {"id": "t2", "speaker": "customer", "start": 4.9, "end": 6.0, "text": "Haan, sollunga"}
  ]
}
```

Or a plain `transcript.txt`, one turn per line:
`[00:01.2 - 00:04.5] Agent: Vanakkam sir ...` (plus optional `meta.json` with
`call_id` / `call_type`). Put `call.wav` beside it for audio metrics; stereo
with the agent on the left channel and the customer on the right is best.

## Dashboard pages

* **Home**: drop recordings/transcripts straight onto the box; quick links to calls
  that need attention, reactions and the call plan.
* **Calls**: every call with score, stage squares and Re-analyse. The top search
  bar (Ctrl+K) searches call names, transcripts and translations.
* **Upload**: recordings (WAV/MP3/FLAC/OGG, stereo) and transcripts (.txt/.json),
  several calls at once, paired by file name (`shop_42.wav` + `shop_42.txt`), or a
  pasted transcript. Pick the call type and which channel is the agent. Files are
  copied to `data/uploads/<call>/` and analysed in the background. A recording
  without a transcript gets timing analysis only (no speech-to-text yet).
* **Reactions**: a tree across all calls of a type: stage → how customers reacted
  (reaction types from the YAML) → the actual lines, the agent's reply, and a ▶
  link to that moment. Each stage gets a summary and "different ways people
  asked" (questions grouped by meaning, with a tip). Claude writes those when it
  can; otherwise they are keyword estimates and counts.
* **Issues**: problems with the agent, tracked from found to fixed. Call Doctor
  scans every call and lists problems it finds (skipped stages, talking over the
  customer in a stage, failed checks, reactions handled poorly); Track one, or
  "Group with AI" to have Claude merge them by root cause and write a fix and
  steps. Each issue has a board column, steps to tick off, and detection rules.
  Press **Fix shipped** when the change is live: calls analysed after that are
  checked, and the issue shows *Verified* after N clean calls or *Happening
  again* if the problem comes back. Open issues also show on Home.

## Call page tabs

* **Monitoring**: waveform, turn-by-turn transcript with flags (slow replies,
  talking over the customer, AI-judge findings), checklist and suggested fixes.
* **Call plan**: the stages a call should go through (Intro → Discovery →
  Product pitch → Pricing → Close, plus Objections when they come up), the
  order they actually happened in, a timeline with one row per stage, and a
  card per stage with its checks, flags and the customer's mood going in and
  out. Stages are defined in the checklist YAML. The AI judge splits the call
  into stages; without it, the stage keywords give an estimate.

## Changing things

* **The call plan:** edit `stages:` in the checklist YAML (goal, required,
  ordered, keywords); give each check a `stage:`.
* **Reaction types:** edit `reactions:` under a stage (id, label, fallback
  keywords). If "Other" grows on the Reactions page, add a type.

* **A check's wording or weight:** edit the YAML and bump `version`.
* **A new rule check:** add a function to `RULES` in `calldoctor/checklist.py`.
* **The judge's prompt:** edit `JUDGE_SYSTEM` in `calldoctor/llm.py` and bump
  `JUDGE_PROMPT_VERSION`, so old and new reports aren't mixed when measuring
  how often the judge agrees with a human.
* **Audio thresholds:** `SLOW_REPLY`, `MIN_OVERLAP`, `LONG_SILENCE` in
  `calldoctor/audio.py`. After changing them, re-run `fixtures/generate.py` and the tests.
