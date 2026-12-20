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

## Campaigns

A campaign is one kind of call: the free-website offer, a follow-up, a paid-plan
upgrade. Each is a folder in `campaigns/`:

| File | What |
|---|---|
| `instruction.md` | What the agent is told to do (the team writes this) |
| `plan.yaml` | The call plan made from it: stages, checks, customer reaction types |

Pick the campaign at the top of the sidebar; every page (KPIs, calls, insights,
issues, upload) shows that campaign. To add one, use **+ New** and give it an
`instruction.md`: Claude turns it into a plan and lists open questions worth
discussing. Without Claude, the numbered **Call flow**, the **Objections** list
and the **Rules** list are read directly (see `campaigns/website_proposal/instruction.md`
for the format). Edit the instruction on the **Call plan** page; the plan is marked
out of date until you regenerate it. Older files that say `"call_type": "first_call"`
belong to `website_proposal`.

## Folder layout

| Path | What |
|---|---|
| `calldoctor/models.py` | The data contract every stage shares |
| `calldoctor/ingest.py` | Loads a call folder (`call.json`, `transcript.txt` or audio only) |
| `calldoctor/audio.py` | Reply delays, interruptions, silences, talk ratio, pitch/loudness |
| `calldoctor/campaigns.py` | Campaigns: instruction.md -> plan.yaml (Claude, or the outline reader) |
| `calldoctor/checklist.py` | Loads a campaign's plan, rule checks, score |
| `calldoctor/llm.py` | Claude judge + fix suggester (prompts live here) |
| `calldoctor/pipeline.py` | Runs all stages, writes `data/reports/<id>.json` |
| `calldoctor/insights.py` | KPIs, and the background refresh: reaction summaries + automatic issues |
| `calldoctor/jobs.py` | Background worker: analyse a call, then refresh its campaign |
| `calldoctor/issues.py` | Detection rules, problems found, fix verification |
| `calldoctor/web.py`, `templates/` | Dashboard |
| `fixtures/scripts/*.yaml` | Test-call scripts with planted faults |
| `fixtures/generate.py` | Voices the scripts into stereo test calls (`fixtures/calls/`) |

## Call format (`call.json`)

```json
{
  "call_id": "fc_001", "campaign": "website_proposal", "language": "ta-en-romanized",
  "audio": {"file": "call.wav", "channels": {"agent": 0, "customer": 1}},
  "turns": [
    {"id": "t1", "speaker": "agent", "start": 0.4, "end": 4.1, "text": "Vanakkam sir, ..."},
    {"id": "t2", "speaker": "customer", "start": 4.9, "end": 6.0, "text": "Haan, sollunga"}
  ]
}
```

Or a plain `transcript.txt`, one turn per line:
`[00:01.2 - 00:04.5] Agent: Vanakkam sir ...` (plus optional `meta.json` with
`call_id` / `campaign`). Put `call.wav` beside it for audio metrics; stereo
with the agent on the left channel and the customer on the right is best.

## Dashboard pages

* **KPIs** (home): calls analysed, average score, how often the call reached its
  goal, how often the agent talked over the customer, reply speed, open issues;
  charts for where calls go wrong per stage, how calls ended, score per call and
  the biggest problems; what to fix next.
* **Calls**: every call with its outcome, score and stage squares; Re-analyse. The
  top search bar (Ctrl+K) searches call names, transcripts and translations.
* **Insights**: per stage, how customers reacted (share of calls), the questions
  they asked grouped by meaning with a tip for answering, and a summary. What
  customers actually said stays folded away until you open it.
* **Issues**: problems with the agent, tracked from found to fixed. After every
  analysed call, Call Doctor turns new problems into issues **on its own**: Claude
  groups them by root cause and writes a fix and steps; without Claude they are
  grouped by stage. Deleting an issue keeps it from being created again. Press
  **Fix shipped** when the change is live: calls analysed after that are checked,
  and the issue shows *Verified* after N clean calls or *Happening again* if the
  problem comes back.
* **Upload**: recordings (WAV/MP3/FLAC/OGG, stereo) and transcripts (.txt/.json),
  several at once, paired by file name, or a pasted transcript, into the selected
  campaign. Analysed in the background. A recording without a transcript gets
  timing analysis only (no speech-to-text yet). Later, calls can come straight
  from storage into a campaign instead.
* **Call plan**: the campaign's plan and its `instruction.md`, editable.

Nothing waits for Claude while you browse: the analysis and the campaign refresh
run in a background job, and pages read what's stored.

## Call page

Opens on the **Overview**: outcome, the stages (done well / problems / skipped),
the few key moments that matter with a ▶ to hear each and the suggested fix,
failed checks. The **Call plan** tab has the stage-by-stage detail; the
**Transcript** tab has the full turn-by-turn text, only when you want it.

## Changing things

* **The call plan:** edit the campaign's `instruction.md` and regenerate, or edit
  `plan.yaml` directly (stages, checks, reaction types with keywords; mark
  closing reactions with `outcome: positive | negative | neutral` for the KPIs).

* **A check's wording or weight:** edit the YAML and bump `version`.
* **A new rule check:** add a function to `RULES` in `calldoctor/checklist.py`.
* **The judge's prompt:** edit `JUDGE_SYSTEM` in `calldoctor/llm.py` and bump
  `JUDGE_PROMPT_VERSION`, so old and new reports aren't mixed when measuring
  how often the judge agrees with a human.
* **Audio thresholds:** `SLOW_REPLY`, `MIN_OVERLAP`, `LONG_SILENCE` in
  `calldoctor/audio.py`. After changing them, re-run `fixtures/generate.py` and the tests.
