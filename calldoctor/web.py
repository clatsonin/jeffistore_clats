"""Dashboard: home, calls, single-call view, upload, reactions tree, call plans.

Design note: server-rendered HTML (Jinja) with small scripts for the waveform
(wavesurfer.js) and job progress. No Node build step: run `calldoctor serve`
and open the browser. Uploaded calls are copied into data/uploads/<call_id>/
and analysed in a background job (see jobs.py).
"""
from __future__ import annotations

import json
import re
import shutil
from collections import Counter
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from . import issues, jobs, reactions, store
from .checklist import CHECKLIST_DIR, load_checklist
from .ingest import load_call, parse_text_transcript
from .llm import CALL_GOALS
from .models import Call, Report

app = FastAPI(title="Call Doctor")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
UPLOADS_DIR = Path(__file__).resolve().parent.parent / "data" / "uploads"
AUDIO_EXT = {".wav", ".mp3", ".flac", ".ogg"}
TRANSCRIPT_EXT = {".json", ".txt"}

CATEGORY_LABELS = issues.CATEGORY_LABELS
OPEN = ("open", "in_progress", "fix_shipped")
templates.env.globals["open_issue_count"] = lambda: sum(r["status"] in OPEN for r in store.list_issues())


def _page(request: Request, name: str, active: str, **ctx):
    return templates.TemplateResponse(request, name, {"active": active, **ctx})


def _load(call_id: str) -> tuple[Report, object]:
    row = store.get_call(call_id)
    if row is None:
        raise HTTPException(404, f"No analysed call '{call_id}'")
    report = Report.model_validate_json(Path(row["report_path"]).read_text(encoding="utf-8"))
    return report, row


def all_reports() -> list[Report]:
    out = []
    for row in store.list_calls():
        p = Path(row["report_path"])
        if p.exists():
            out.append(Report.model_validate_json(p.read_text(encoding="utf-8")))
    return out


def call_types() -> list[str]:
    return sorted(p.stem for p in CHECKLIST_DIR.glob("*.yaml"))


# ---------------------------------------------------------------- home + calls

@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
def home(request: Request):
    reps = all_reports()
    hour = datetime.now().hour
    greeting = "Good morning" if hour < 12 else ("Good afternoon" if hour < 17 else "Good evening")
    stage_issues = Counter(s.name for r in reps if r.plan for s in r.plan.stages
                           if s.status in ("problems", "missed"))
    flag_kinds = Counter(CATEGORY_LABELS.get(f.category, f.category) for r in reps for f in r.flags)
    attention = [r for r in reps if r.score < 50]
    views = _issue_views(reps)
    open_issues = sorted((v for v in views if v.status in OPEN),
                         key=lambda v: (v.verification != "back", issues.SEV_RANK[v.severity], -v.calls_affected))
    n_new = len(_candidates(reps, views))
    return _page(request, "home.html", "home", greeting=greeting, reports=reps[:6],
                 open_issues=open_issues, n_new=n_new,
                 n=len(reps), avg=(sum(r.score for r in reps) / len(reps)) if reps else None,
                 attention=attention, stage_issue=stage_issues.most_common(1),
                 flag_kind=flag_kinds.most_common(1), jobs=jobs.active())


@app.get("/calls", response_class=HTMLResponse)
def calls(request: Request, q: str = ""):
    rows = []
    needle = q.strip().lower()
    for r in all_reports():
        hit = None
        if needle:
            if needle in r.call_id.lower():
                hit = ""
            else:
                for t in r.turns:
                    tr = r.translations.get(t.id, "")
                    if needle in t.text.lower() or needle in tr.lower():
                        hit = f"{t.speaker}: {t.text}"
                        break
            if hit is None:
                continue
        rows.append({"r": r, "hit": hit})
    return _page(request, "calls.html", "calls", rows=rows, q=q, jobs=jobs.active())


@app.get("/calls/{call_id}", response_class=HTMLResponse)
def call_view(request: Request, call_id: str):
    report, row = _load(call_id)
    flags_by_turn: dict[str, list] = {}
    loose = []
    for f in report.flags:
        (flags_by_turn.setdefault(f.turn_id, []) if f.turn_id else loose).append(f)
    has_audio = report.audio.source == "audio"
    timeline = [{"id": f.id, "start": f.start, "end": max(f.end, f.start + 0.4),
                 "severity": f.severity, "label": CATEGORY_LABELS.get(f.category, f.category)}
                for f in report.flags]
    plan = report.plan
    stages = plan.stages if plan else []
    try:
        reaction_labels = reactions.all_labels(load_checklist(report.call_type))
    except FileNotFoundError:
        reaction_labels = {}
    reactions_by_stage: dict[str, list] = {}
    for cr in report.reactions:
        reactions_by_stage.setdefault(cr.stage_id, []).append(cr)
    duration = max(report.audio.duration, max((t.end for t in report.turns), default=1.0))
    return _page(request, "call.html", "calls",
        r=report, flags_by_turn=flags_by_turn, loose_flags=loose,
        turn_audio={t.turn_id: t for t in report.audio.turns},
        flag_index={f.id: f for f in report.flags}, labels=CATEGORY_LABELS,
        has_audio=has_audio, timeline=timeline,
        n_interruptions=sum(e.kind == "interruption" for e in report.audio.events),
        plan=plan, stage_names={s.stage_id: s.name for s in stages},
        stage_status={s.stage_id: s.status for s in stages},
        check_index={c.check_id: c for c in report.checks},
        # stages whose AI checks haven't run: shown as "No issues yet", not "Done well"
        stage_pending={s.stage_id: any(c.stage == s.stage_id and c.kind == "llm" and c.passed is None
                                       for c in report.checks) for s in stages},
        overall_checks=[c for c in report.checks if c.stage == "overall"],
        duration=duration,
        turn_stage={tid: s.stage_id for s in stages for tid in s.turn_ids},
        reactions_by_stage=reactions_by_stage, reaction_labels=reaction_labels,
        turn_text={t.id: t.text for t in report.turns},
    )


@app.post("/calls/{call_id}/reanalyze")
def reanalyze(call_id: str):
    row = store.get_call(call_id)
    if row is None:
        raise HTTPException(404, f"No analysed call '{call_id}'")
    jobs.submit(call_id, Path(row["folder"]))
    return RedirectResponse("/calls", status_code=303)


@app.get("/audio/{call_id}")
def audio_file(call_id: str):
    report, row = _load(call_id)
    folder = Path(row["folder"])
    for name in ("call.wav", "call.mp3", "call.flac", "call.ogg"):
        if (folder / name).exists():
            return FileResponse(folder / name)
    raise HTTPException(404, "No audio for this call")


@app.get("/api/jobs")
def api_jobs():
    return JSONResponse([{"id": j.id, "call_id": j.call_id, "status": j.status,
                          "last": j.log[-1] if j.log else "", "error": j.error}
                         for j in jobs.active()])


# ---------------------------------------------------------------- upload

def _slug(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "_", name).strip("_")[:60]
    return s or "call"


def _unique_id(base: str) -> str:
    cid, n = base, 2
    while store.get_call(cid) is not None or (UPLOADS_DIR / cid).exists():
        cid, n = f"{base}-{n}", n + 1
    return cid


def _save_audio(data: bytes, filename: str, folder: Path, agent_channel: str) -> None:
    """Store as call.wav with the agent on the left channel, whatever came in."""
    import soundfile as sf

    raw = folder / ("upload" + Path(filename).suffix.lower())
    raw.write_bytes(data)
    try:
        x, sr = sf.read(str(raw), always_2d=True)
    except Exception as e:
        raise ValueError(f"Couldn't read the audio '{filename}' ({e}). Use WAV, MP3, FLAC or OGG.")
    finally:
        raw.unlink(missing_ok=True)
    if agent_channel == "right" and x.shape[1] >= 2:
        x = x[:, [1, 0]]
    sf.write(str(folder / "call.wav"), x[:, :2], sr, subtype="PCM_16")


def _save_transcript(text: str, filename: str, folder: Path, call_id: str, call_type: str) -> None:
    if filename.lower().endswith(".json"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ValueError(f"'{filename}' is not valid JSON: {e}")
        data.update(call_id=call_id, call_type=call_type)
        data.pop("audio", None)                     # the uploaded audio is call.wav next to it
        Call.model_validate(data)
        (folder / "call.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        parse_text_transcript(text)                 # raises with the bad line number
        (folder / "transcript.txt").write_text(text, encoding="utf-8")


@app.get("/upload", response_class=HTMLResponse)
def upload_form(request: Request):
    return _page(request, "upload.html", "upload", call_types=call_types(), error=None, form={})


@app.post("/upload", response_class=HTMLResponse)
async def upload(request: Request,
                 files: list[UploadFile] = File(default=[]),
                 pasted: str = Form(""), call_type: str = Form("first_call"),
                 agent_channel: str = Form("left"), call_id: str = Form("")):
    form = {"pasted": pasted, "call_type": call_type, "agent_channel": agent_channel, "call_id": call_id}

    def fail(msg: str):
        return templates.TemplateResponse(request, "upload.html", {
            "active": "upload", "call_types": call_types(), "error": msg, "form": form}, status_code=400)

    # One drop zone takes everything; sort by extension.
    files = [f for f in files if f.filename]
    audio = [f for f in files if Path(f.filename).suffix.lower() in AUDIO_EXT]
    transcript = [f for f in files if Path(f.filename).suffix.lower() in TRANSCRIPT_EXT]
    if call_type not in call_types():
        return fail(f"Unknown call type '{call_type}'.")
    for f in files:
        if f not in audio and f not in transcript:
            return fail(f"'{f.filename}': use WAV, MP3, FLAC or OGG for recordings, "
                        ".txt or .json for transcripts.")

    # Pair files into calls by name: shop_42.wav + shop_42.txt -> one call "shop_42".
    groups: dict[str, dict] = {}
    for f in audio:
        if "audio" in groups.setdefault(Path(f.filename).stem, {}):
            return fail(f"Two recordings are named '{Path(f.filename).stem}'.")
        groups[Path(f.filename).stem]["audio"] = f
    for f in transcript:
        if "transcript" in groups.setdefault(Path(f.filename).stem, {}):
            return fail(f"Two transcripts are named '{Path(f.filename).stem}'.")
        groups[Path(f.filename).stem]["transcript"] = f
    if len(audio) == 1 and len(transcript) == 1 and len(groups) == 2:
        groups = {Path(audio[0].filename).stem: {"audio": audio[0], "transcript": transcript[0]}}
    if pasted.strip():
        if len(groups) > 1:
            return fail("A pasted transcript works with one call at a time. Upload transcript files instead.")
        if transcript:
            return fail("Choose either a transcript file or a pasted transcript, not both.")
        key = next(iter(groups), "pasted")
        groups.setdefault(key, {})["pasted"] = pasted
    if not groups:
        return fail("Add a recording, a transcript, or both.")
    if call_id.strip() and len(groups) > 1:
        return fail("A call id can only be set when uploading one call.")

    for stem, g in groups.items():
        cid = _unique_id(_slug(call_id.strip() or stem))
        folder = UPLOADS_DIR / cid
        folder.mkdir(parents=True)
        try:
            if "audio" in g:
                _save_audio(await g["audio"].read(), g["audio"].filename, folder, agent_channel)
            if "transcript" in g:
                text = (await g["transcript"].read()).decode("utf-8-sig")
                _save_transcript(text, g["transcript"].filename, folder, cid, call_type)
            elif "pasted" in g:
                _save_transcript(g["pasted"], "pasted.txt", folder, cid, call_type)
            (folder / "meta.json").write_text(json.dumps({"call_id": cid, "call_type": call_type}), encoding="utf-8")
            load_call(folder)                       # fail now, with a clear message, not in the job
        except (ValueError, UnicodeDecodeError) as e:
            shutil.rmtree(folder, ignore_errors=True)
            return fail(f"{stem}: {e}")
        jobs.submit(cid, folder)
    return RedirectResponse("/calls", status_code=303)


# ---------------------------------------------------------------- reactions + call plans

_tree_cache: dict[tuple, reactions.ReactionTree] = {}


@app.get("/reactions", response_class=HTMLResponse)
def reactions_page(request: Request, type: str = "first_call"):
    if type not in call_types():
        raise HTTPException(404, f"Unknown call type '{type}'")
    cl = load_checklist(type)
    reps = [r for r in all_reports() if r.call_type == type]
    key = (type, cl.fingerprint, reactions.fingerprint(reps))
    if key not in _tree_cache:                      # Claude's summaries are reused until a call changes
        _tree_cache[key] = reactions.build_tree(reps, cl)
    return _page(request, "reactions.html", "reactions", tree=_tree_cache[key],
                 call_types=call_types(), current=type, goal=CALL_GOALS.get(type, ""))


@app.get("/checklists", response_class=HTMLResponse)
def checklists(request: Request):
    lists = [load_checklist(t) for t in call_types()]
    return _page(request, "checklists.html", "checklists", lists=lists,
                 folder=str(CHECKLIST_DIR), goals=CALL_GOALS)


# ---------------------------------------------------------------- issues

def _names() -> dict:
    return issues.names_for([load_checklist(t) for t in call_types()])


def _issue_views(reps: list[Report]) -> list[issues.IssueView]:
    seen = store.first_seen()
    return [issues.view(row, reps, seen) for row in store.list_issues()]


def _candidates(reps, views) -> list[issues.Candidate]:
    tracked = {s for v in views for s in v.signatures}   # incl. won't-fix: don't propose it again
    return issues.find_candidates(reps, _names(), tracked)


def _issues_page(request: Request, ai: issues.AIIssues | None = None, ai_error: str | None = None):
    reps = all_reports()
    views = _issue_views(reps)
    cands = _candidates(reps, views)
    names = _names()
    columns = [(k, issues.STATUSES[k], [v for v in views if v.status == k])
               for k in ("open", "in_progress", "fix_shipped", "done")]
    return _page(request, "issues.html", "issues", columns=columns, candidates=cands,
                 wont_fix=[v for v in views if v.status == "wont_fix"],
                 ai=ai, ai_error=ai_error, stage_names=names["stages"],
                 known_sigs=sorted({c.signature for c in cands} | {s for v in views for s in v.signatures}),
                 describe=lambda sig: issues.describe(sig, names))


@app.get("/issues", response_class=HTMLResponse)
def issues_page(request: Request):
    return _issues_page(request)


@app.post("/issues", response_class=HTMLResponse)
def issue_create(title: str = Form(...), description: str = Form(""), severity: str = Form("medium"),
                 stage: str = Form(""), signature: str = Form(""), fix: str = Form("")):
    iid = store.create_issue(title=title.strip(), description=description.strip(),
                             severity=severity if severity in issues.SEV_RANK else "medium",
                             stage=stage or None, signatures=json.dumps([signature] if signature else []),
                             fix=fix.strip(), source="manual")
    return RedirectResponse(f"/issues/{iid}", status_code=303)


def _track(c: issues.Candidate) -> int:
    pct = round(100 * c.calls / c.total) if c.total else 0
    desc = f"Found automatically in {c.calls} of {c.total} calls ({pct}%)."
    if c.examples and c.examples[0].note:
        desc += f" Example: {c.examples[0].note}"
    return store.create_issue(title=c.title, description=desc, severity=c.severity, stage=c.stage,
                              signatures=json.dumps([c.signature]), fix=c.fix, source="auto")


@app.post("/issues/track")
def issue_track(signature: str = Form(...)):
    reps = all_reports()
    c = next((c for c in _candidates(reps, _issue_views(reps)) if c.signature == signature), None)
    if c is None:
        raise HTTPException(404, "That problem is already tracked or no longer found")
    return RedirectResponse(f"/issues/{_track(c)}", status_code=303)


@app.post("/issues/track-all")
def issue_track_all():
    reps = all_reports()
    for c in _candidates(reps, _issue_views(reps)):
        _track(c)
    return RedirectResponse("/issues", status_code=303)


@app.post("/issues/ai", response_class=HTMLResponse)
def issue_ai(request: Request, type: str = Form("first_call")):
    import anthropic

    reps = all_reports()
    cands = _candidates(reps, _issue_views(reps))
    if not cands:
        return _issues_page(request, ai_error="Nothing new to group: every problem found is already tracked.")
    try:
        return _issues_page(request, ai=issues.ai_group(cands, CALL_GOALS.get(type, "")))
    except (anthropic.APIError, RuntimeError) as e:
        return _issues_page(request, ai_error=f"Claude is unavailable, so problems stay ungrouped: "
                                              f"{getattr(e, 'message', e)}")


@app.post("/issues/ai/accept")
def issue_ai_accept(payload: str = Form(...)):
    i = issues.AIIssue.model_validate_json(payload)
    iid = store.create_issue(title=i.title, description=i.description, severity=i.severity,
                             stage=i.stage, signatures=json.dumps(i.signatures), fix=i.fix, source="ai",
                             tasks=json.dumps([{"text": t, "done": False} for t in i.tasks]))
    return RedirectResponse(f"/issues/{iid}", status_code=303)


def _get_issue(issue_id: int):
    row = store.get_issue(issue_id)
    if row is None:
        raise HTTPException(404, f"No issue #{issue_id}")
    return row


@app.get("/issues/{issue_id}", response_class=HTMLResponse)
def issue_detail(request: Request, issue_id: int):
    row = _get_issue(issue_id)
    reps = all_reports()
    v = issues.view(row, reps, store.first_seen())
    names = _names()
    cands = _candidates(reps, _issue_views(reps))
    by_call: dict[str, list] = {}
    for e in v.evidence:
        by_call.setdefault(e.call_id, []).append(e)
    return _page(request, "issue.html", "issues", i=v, by_call=by_call, statuses=issues.STATUSES,
                 stage_names=names["stages"], describe=lambda sig: issues.describe(sig, names),
                 addable=[c.signature for c in cands])


@app.post("/issues/{issue_id}/update")
def issue_update(issue_id: int, status: str = Form(None), severity: str = Form(None),
                 title: str = Form(None), description: str = Form(None), fix: str = Form(None),
                 stage: str = Form(None), verify_calls: int = Form(None)):
    row = _get_issue(issue_id)
    f = {k: v for k, v in dict(title=title, description=description, fix=fix,
                               verify_calls=verify_calls).items() if v is not None}
    if stage is not None:
        f["stage"] = stage or None
    if severity in issues.SEV_RANK:
        f["severity"] = severity
    if status in issues.STATUSES and status != row["status"]:
        f["status"] = status
        if status == "fix_shipped":
            f["shipped_at"] = store._now()         # only calls analysed after this count as proof
        elif status in ("open", "in_progress"):
            f["shipped_at"] = None                 # back to work: the next ship starts a new check
    store.update_issue(issue_id, **f)
    return RedirectResponse(f"/issues/{issue_id}", status_code=303)


@app.post("/issues/{issue_id}/tasks")
def issue_tasks(issue_id: int, action: str = Form(...), text: str = Form(""), index: int = Form(-1)):
    tasks = json.loads(_get_issue(issue_id)["tasks"])
    if action == "add" and text.strip():
        tasks.append({"text": text.strip(), "done": False})
    elif action == "toggle" and 0 <= index < len(tasks):
        tasks[index]["done"] = not tasks[index]["done"]
    elif action == "remove" and 0 <= index < len(tasks):
        tasks.pop(index)
    store.update_issue(issue_id, tasks=json.dumps(tasks))
    return RedirectResponse(f"/issues/{issue_id}#steps", status_code=303)


@app.post("/issues/{issue_id}/signatures")
def issue_signatures(issue_id: int, action: str = Form(...), signature: str = Form(...)):
    sigs = json.loads(_get_issue(issue_id)["signatures"])
    if action == "add" and signature and signature not in sigs:
        sigs.append(signature)
    elif action == "remove" and signature in sigs:
        sigs.remove(signature)
    store.update_issue(issue_id, signatures=json.dumps(sigs))
    return RedirectResponse(f"/issues/{issue_id}#detect", status_code=303)


@app.post("/issues/{issue_id}/delete")
def issue_delete(issue_id: int):
    _get_issue(issue_id)
    store.delete_issue(issue_id)
    return RedirectResponse("/issues", status_code=303)