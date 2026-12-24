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
| `calldoctor/align.py` | Estimates when each line was said, for transcripts without times |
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
  timing analysis only (no speech-to-text yet). A transcript without times
  (`1. Agent` with the words below, or `Agent: words`) works when its recording is
  uploaded too: the times are estimated by matching the two (`align.py`), also when
  both voices share one channel. Talking over the customer can't be measured then. Later, calls can come straight
  from storage into a campaign instead.
* **Call plan**: the campaign's plan and its `instruction.md`, editable.

Nothing waits for Claude while you browse: the analysis and the campaign refresh
run in a background job, and pages read what's stored.

## AI backend

Claude's steps (judge, fixes, insights, plan, issue grouping, lead talking
points) run through the **Claude Code plan** signed in on this computer
(`claude -p`, with tools, plugins and connectors switched off) when Claude Code
is installed. `CALLDOCTOR_AI=api` uses the Anthropic API instead; `off` turns AI
off (the tests use this).

## Leads (outreach)

**Find leads** collects businesses to call; **Lead DB** keeps them, with filters for
category, city, area, mobile number and website. Only businesses with a
phone number or email are kept. It opens on shops that have no
website of their own (none at all, or only a Facebook-type page).

* **Tamil Nadu shops without a website** (`openplaces.py`): pick categories and how
  many new shops to add for each. They come from [Overture Maps](https://overturemaps.org),
  a free business list that may be downloaded and used (credit is shown on the Lead DB
  page). The first search reads the list once (about 4 minutes, needs `duckdb`) and keeps
  the usable shops in `data/overture/` for 45 days. Kept: a Tamil Nadu address, a
  mobile number, no website on any entry with that number, not a big chain. Numbers
  aren't checked by calling, so some will be old.

* **Google Maps search** (Places API, New): type what (*saree shops*) and where
  (any town or area in India). *Quick* gets up to 60 businesses in at most 3
  requests; *Whole area* cuts the area's map into squares and searches each one,
  showing the request count before it runs. Each business is stored once (by
  Google's place ID) with phone, website, address, rating, review count, the
  latest reviews, hours and whether it's open. Re-running a search refreshes it.
* **Import a list**: CSV files (Justdial exports, your own sheets). Columns are
  recognised by their headers (Name, Phone/Mobile, Area/Locality, City, Pincode,
  Category, Website, Rating, Reviews/Votes). A row whose phone number is already
  a lead updates it instead of adding a copy, and when Google later finds the
  same shop the two become one lead, keeping the team's status and notes. There
  is no Justdial scraper: their terms forbid it.
* **Ranking** for the website offer: phone (+30), no website (+35) or only a
  social page (+25), reviews (+5/15/25), rating 4+ (+10); closed = 0. Each lead
  page says why.
* Filters, full-text search over names, areas and review text, CSV export, team
  status / "Do Not Disturb checked" / notes per lead, and **Write talking points**
  (Claude reads the reviews and writes an opening line for the call).
* **Street** in the Lead DB is read from the address (`streets.py`). Pick one or type part of it;
  the list follows the city and area. Leads whose address has no street don't have one.
* **Google Maps check** (needs the Google key): on a lead, or for the next 20 in a view. It finds
  the shop by name and address, then by phone number, and marks it *Address confirmed*, *Address
  differs*, *Not found* or *Closed*. The lead's page shows Google's address, rating and reviews
  until the dashboard closes: Google's terms don't allow saving them, so only the result and the
  place ID are kept. It uses 1 or 2 requests a shop, counted in `PLACES_MONTHLY_LIMIT`.
* **Without a key**: the **Google Maps** link on each lead opens the shop there (free); press
  *Right*, *Wrong* or *Not there* for what you saw. The page isn't read automatically, as Google's
  terms don't allow it.
* **Exists: 95% sure** is Overture Maps' own score that the shop exists, not a check of its address.
* **WhatsApp**: **Check photo** on a lead reads WhatsApp's public page for that number, signed
  out. A photo or business name means it's on WhatsApp, so the lead is marked **Yes**. Without
  one it's marked **Ask on call**, as many people have no photo or hide it. **Open** opens the
  chat (nothing is sent), and you can set the mark yourself. Filter the Lead DB by it. It's one
  lead per press on purpose: WhatsApp doesn't allow collecting details in bulk, and a business
  needs the person's permission before messaging them.
* Categories come from `GROUPS` in `leads.py`: words in the business type, then in the name.
* A call links to its lead when its `meta.json` has `"lead_id"` or the lead's
  phone number as `"phone"` or `"to"`.

### Other websites

The **Websites** page reads businesses from any site that allows it. Save a site
once (address + the steps you'd do by hand), then type what to search:

```
type Search = {what}
choose City = {place}
click Find
```

For a single page, paste its link into **Get leads from a web page** on Find
leads. *Show the browser while it works* opens a visible window.

It opens the site in the installed Edge or Chrome, does the steps, reads each
result page, follows *Next*, and can open each business's own page for hidden
phone numbers. Pages that label their businesses (schema.org) are read directly;
otherwise Claude reads the text, and names or numbers not on the page are
dropped. Leads are tagged with the site and matched by phone number, and a lead
page shows what each source said.

You say how many new **leads** you want and for how many **minutes** it may run;
whichever comes first ends it. A search that ended early (its limit, Stop, an error, the
dashboard closing) has a **Continue** button: it goes on from the page it was on and doesn't
open the same shops again. A shop page that won't open is skipped; three in a row stop the
search, as the site then probably doesn't want automated visits. Every page Claude reads uses your Claude Code plan.

**Remove duplicates** on the Lead DB joins leads with the same phone number (it also
runs after each Google search and when the dashboard starts). The same name with another
number is kept, as it may be another branch.

The **Queue** button at the top shows what's running and waiting, with **Stop** for one
job and **Stop all**. A stopped search keeps what it had already read.

It says it's automated, waits 2 s between pages (longer if `robots.txt` asks), and
stops at a block or CAPTCHA. `robots.txt` page rules are not enforced. Check a site's terms before saving it. No site is
refused by address. Google Maps has its own search on Find leads.

Settings in `.env` (git ignores it):

```
GOOGLE_PLACES_API_KEY=...      # Google Cloud: enable "Places API (New)", key restricted to it
PLACES_MONTHLY_LIMIT=1000      # searches stop at this many Google requests a month
LEADS_KEEP_DAYS=30             # Google's details are cleared after this (Google's terms); 0 keeps them
```

Before calling, check India's telemarketing rules (TRAI, the Do Not Disturb
register).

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
