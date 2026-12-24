"""Dashboard: everything is per campaign (picked in the sidebar).

Pages: KPIs (home), Calls, Insights, Issues, Upload, Call plan (instruction.md
and the plan made from it), and one page per call.

Design note: server-rendered HTML (Jinja) with small scripts for the waveform
(wavesurfer.js) and job progress. No Node build step: run `calldoctor serve`
and open the browser. Uploaded calls are copied into data/uploads/<call_id>/
and analysed in a background job; after each one, the campaign's insights and
issues refresh in the background too (see jobs.py, insights.py). Pages only
read stored results, so they never wait for Claude.
"""
from __future__ import annotations

import time
import csv
import json
import re
import shutil
from pathlib import Path
from urllib.parse import urlencode, urlparse

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from . import campaigns, gmaps, insights, issues, jobs, leads, openplaces, places, scraper, store, whatsapp
from .checklist import Checklist, load_plan
from .ingest import AUDIO_NAMES, add_times, load_call, parse_text_transcript, parse_untimed
from .models import Call, Report

app = FastAPI(title="Call Doctor")
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
UPLOADS_DIR = Path(__file__).resolve().parent.parent / "data" / "uploads"
AUDIO_EXT = {".wav", ".mp3", ".flac", ".ogg"}
TRANSCRIPT_EXT = {".json", ".txt"}
COOKIE = "campaign"

CATEGORY_LABELS = issues.CATEGORY_LABELS
OPEN = insights.OPEN
templates.env.globals["campaign_list"] = campaigns.list_campaigns
templates.env.globals.update(METRICS=insights.METRICS, OUTCOMES=insights.OUTCOMES,
                             OUTCOME_LABELS=insights.OUTCOME_LABELS, CHANGE_TYPES=issues.CHANGE_TYPES)
templates.env.globals["jobs_pending"] = jobs.pending
templates.env.globals["open_issue_count"] = lambda c=None: sum(r["status"] in OPEN for r in store.list_issues(c))


def current(request: Request) -> str:
    """The campaign picked in the sidebar (a cookie), or the first one with a plan."""
    ids = [c.id for c in campaigns.list_campaigns() if c.has_plan]
    want = request.cookies.get(COOKIE)
    if want in ids:
        return want
    if not ids:
        raise HTTPException(500, "No campaign with a call plan in campaigns/. Add one on /campaigns/new.")
    return ids[0]


def _page(request: Request, name: str, active: str, status_code: int = 200, **ctx):
    ctx.setdefault("current_campaign", current(request))
    return templates.TemplateResponse(request, name, {"active": active, **ctx}, status_code=status_code)


def _load(call_id: str) -> tuple[Report, object]:
    row = store.get_call(call_id)
    if row is None:
        raise HTTPException(404, f"No analysed call '{call_id}'")
    report = Report.model_validate_json(Path(row["report_path"]).read_text(encoding="utf-8"))
    return report, row


def all_reports(campaign: str | None = None) -> list[Report]:
    out = []
    for row in store.list_calls(campaign):
        p = Path(row["report_path"])
        if p.exists():
            out.append(Report.model_validate_json(p.read_text(encoding="utf-8")))
    return out


@app.post("/campaign")
def switch_campaign(request: Request, campaign: str = Form(...)):
    if not (c := campaigns.get(campaign)) or not c.has_plan:
        raise HTTPException(404, f"No campaign '{campaign}' with a call plan")
    # back to the same section; a single call or issue belongs to the old campaign
    path = urlparse(request.headers.get("referer", "/")).path or "/"
    section = "/" + path.strip("/").split("/")[0] if path.strip("/") else "/"
    if section in ("/campaigns", "/campaign"):
        section = "/plan"
    resp = RedirectResponse(section, status_code=303)
    resp.set_cookie(COOKIE, campaign, max_age=60 * 60 * 24 * 365, samesite="lax")
    return resp


# ---------------------------------------------------------------- KPIs (home)

@app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
def home(request: Request):
    cid = current(request)
    plan = load_plan(cid)
    reps = all_reports(cid)
    insights.ensure(cid, reps, plan)
    k = insights.kpis(reps, plan)
    stored, fresh = insights.load(cid, reps, plan)
    # most widespread first, so the change that helps the most calls is on top
    cands = issues.find_candidates(reps, issues.names_for([plan]), set())
    changes = sorted(cands, key=lambda c: (-c.calls, issues.SEV_RANK[c.severity]))[:4]
    return _page(request, "home.html", "home", k=k, plan=plan, campaign=campaigns.get(cid),
                 changes=changes, tree=stored.tree, fresh=fresh,
                 note=stored.note, recent=reps[:5], jobs=jobs.active())


# ---------------------------------------------------------------- leads (outreach)

NO_GOOGLE_KEY = ("The Google Maps check needs a Google key: add GOOGLE_PLACES_API_KEY=... to the .env file in the "
                 "call_doctor folder. Until then, use “Open in Google Maps” on a lead's page.")
LEAD_FILTERS = ("q", "state", "city", "area", "street", "gmaps", "grp", "category", "website_kind", "source", "phone", "whatsapp", "min_rating", "min_reviews",
                "status", "sort", "expired")
PER_PAGE = 50


def _lead_filters(params) -> tuple[dict, str]:
    from urllib.parse import urlencode
    f = {k: params.get(k, "").strip() for k in LEAD_FILTERS if params.get(k, "").strip()}
    return f, urlencode(f)


def _queue_search(search_id: int) -> None:
    s = leads.get_search(search_id)
    leads.set_search(search_id, status="queued")
    jobs.submit_task(f"Leads: {s['what']} in {s['area_name'] or s['place']}",
                     lambda log: leads.run_search(search_id, log), link="/leads?sort=newest",
                     on_stop=lambda: leads.set_search(search_id, status="stopped", error="Stopped before it started."))


@app.get("/leads/db", response_class=HTMLResponse)
def leads_db_page(request: Request, page: int = 1, msg: str = "", err: str = ""):
    """Every lead, with filters. Shops without a website of their own unless another choice is made."""
    leads.expire_old()
    f, _ = _lead_filters(request.query_params)
    f.setdefault("website_kind", "no_own")
    rows, total = leads.find(f, limit=PER_PAGE, offset=(max(page, 1) - 1) * PER_PAGE)
    return _page(request, "leads_db.html", "leads_db", rows=rows, total=total, page=max(page, 1),
                 pages=max(1, -(-total // PER_PAGE)), f=f, qs=urlencode(f), facets=leads.facets(f), GMAPS=gmaps.RESULTS, gm_link=gmaps.link,
                 group_qs=urlencode({k: v for k, v in f.items() if k != "grp"}), msg=msg, err=err,
                 STATUSES=leads.STATUSES, WEBSITE_LABELS=leads.WEBSITE_LABELS)


@app.post("/leads/open")
def leads_open(grp: list[str] = Form([]), per: int = Form(100), city: str = Form("")):
    """Add shops with a mobile number and no website from the open business list (openplaces.py)."""
    if not (picked := [g for g in grp if g in openplaces.CATEGORIES]):
        return RedirectResponse(f"/leads?err={_q('Pick at least one category.')}", status_code=303)
    per = max(1, min(per, openplaces.MAX_PER_GROUP))
    jobs.submit_task(f"Tamil Nadu shops: {len(picked)} categor{'y' if len(picked) == 1 else 'ies'}",
                     lambda log: openplaces.collect(picked, per, log, city), link="/leads/db?sort=newest&phone=mobile")
    return RedirectResponse("/leads?msg=collecting", status_code=303)


@app.get("/leads", response_class=HTMLResponse)
def leads_page(request: Request, estimate: int = 0, msg: str = "", err: str = ""):
    if _lead_filters(request.query_params)[1]:              # a link to a filtered list: that's the Lead DB
        ask = dict(request.query_params)
        return RedirectResponse("/leads/db?" + urlencode({"website_kind": "any", **ask}), status_code=303)
    expired_now = leads.expire_old()
    est = leads.get_search(estimate) if estimate else None
    return _page(request, "leads.html", "leads", facets=leads.facets({"phone": "mobile", "website_kind": "no_own"}), open_groups=openplaces.CATEGORIES,
                 searches=leads.recent_searches(), links=[r for r in scraper.recent_runs(20) if not r["saved"]][:5], usage=leads.usage(), est=est if est and est["status"] == "estimated" else None,
                 msg=msg, err=err, expired_now=expired_now, jobs=jobs.active(),
                 STATUSES=leads.STATUSES, WEBSITE_LABELS=leads.WEBSITE_LABELS)


@app.post("/leads/search")
def leads_search(what: str = Form(...), place: str = Form(...), mode: str = Form("quick")):
    try:
        sid = leads.create_search(what, place, "area" if mode == "area" else "quick")
    except (ValueError, places.PlacesError) as e:
        return RedirectResponse(f"/leads?err={_q(str(e))}#find", status_code=303)
    if mode == "area":
        return RedirectResponse(f"/leads?estimate={sid}#find", status_code=303)
    _queue_search(sid)
    return RedirectResponse("/leads?msg=searching", status_code=303)


def _submit_run(run_id: int, label: str, url: str, show: bool) -> None:
    from urllib.parse import urlencode
    jobs.submit_task(label, lambda log: scraper.run_site(run_id, log, show=show),
                     link="/leads?" + urlencode({"source": scraper.host_of(url), "sort": "newest"}),
                     on_stop=lambda: scraper._set(run_id, status="stopped", error="Stopped before it started."))


@app.post("/leads/link")
def leads_link(url: str = Form(...), max_leads: int = Form(50), max_minutes: int = Form(10), details: str = Form(None), show: str = Form(None)):
    try:
        run_id = scraper.add_link(url, details is not None, max_leads, max_minutes)
    except ValueError as e:
        return RedirectResponse(f"/leads?err={_q(str(e))}", status_code=303)
    site = scraper.get_site(scraper.get_run(run_id)["site_id"])
    _submit_run(run_id, f"Reading {site['name']}", site["url"], show is not None)
    return RedirectResponse("/leads?msg=reading", status_code=303)


@app.post("/leads/searches/{search_id}/run")
def leads_search_run(search_id: int):
    if leads.get_search(search_id) is None:
        raise HTTPException(404, "No such search")
    _queue_search(search_id)
    return RedirectResponse("/leads?msg=searching", status_code=303)


@app.post("/leads/searches/{search_id}/cancel")
def leads_search_cancel(search_id: int):
    leads.set_search(search_id, status="cancelled")
    return RedirectResponse("/leads", status_code=303)


@app.post("/leads/import")
async def leads_import(file: UploadFile = File(...)):
    raw = await file.read()
    for enc in ("utf-8-sig", "cp1252", "latin-1"):     # latin-1 always decodes
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    try:
        out = leads.import_csv(text, file.filename or "upload.csv")
    except (ValueError, csv.Error) as e:
        return RedirectResponse(f"/leads?err={_q(str(e))}#import", status_code=303)
    msg = (f"Imported {file.filename}: {out['added']} new, {out['merged']} already in the list"
           + (f", {out['skipped']} skipped: no name, or no phone or email" if out["skipped"] else ""))
    return RedirectResponse(f"/leads/db?msg={_q(msg)}&sort=newest&website_kind=any", status_code=303)


@app.post("/leads/notes")
def leads_notes(qs: str = Form("")):
    from urllib.parse import parse_qsl
    f, _ = _lead_filters(dict(parse_qsl(qs)))
    ids = leads.needing_notes(f, 20)
    if not ids:
        return RedirectResponse(f"/leads/db?{qs}&msg={_q('Every lead in this view already has a talking point.')}", status_code=303)
    jobs.submit_task(f"Talking points for {len(ids)} leads", lambda log: leads.write_notes(ids, log), link=f"/leads/db?{qs}")
    return RedirectResponse(f"/leads/db?{qs}", status_code=303)


@app.post("/leads/duplicates")
def leads_duplicates():
    n = leads.remove_duplicates()
    msg = (f"Removed {n} duplicate{'s' if n != 1 else ''}. Their details were added to the lead that stays." if n
           else "No duplicates: every phone number is on one lead only.")
    return RedirectResponse(f"/leads/db?msg={_q(msg)}", status_code=303)


@app.post("/leads/gmaps")
def leads_gmaps(qs: str = Form("")):
    """Check the next 20 leads of this view on Google Maps."""
    from urllib.parse import parse_qsl
    f, _ = _lead_filters(dict(parse_qsl(qs)))
    ids = [r["id"] for r in leads.find({**f, "gmaps": "unchecked"}, limit=20)[0]]
    if not places.has_key():
        return RedirectResponse(f"/leads/db?{qs}&err={_q(NO_GOOGLE_KEY)}", status_code=303)
    if not ids:
        return RedirectResponse(f"/leads/db?{qs}&msg={_q('Every lead in this view was already checked on Google Maps.')}", status_code=303)
    jobs.submit_task(f"Google Maps check: {len(ids)} leads", lambda log: gmaps.check_many(ids, log), link=f"/leads/db?{qs}")
    return RedirectResponse(f"/leads/db?{qs}&msg={_q(f'Checking {len(ids)} leads on Google Maps. See Queue for progress, then reload this page.')}",
                            status_code=303)


@app.get("/leads/export.csv")
def leads_export(request: Request):
    f, _ = _lead_filters(request.query_params)
    return Response(leads.export_csv(f), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="leads.csv"'})


def _calls_for_lead(lead) -> list:
    """Analysed calls whose meta.json names this lead (lead_id) or its phone number (phone / to)."""
    want = leads.digits(lead["phone"])
    out = []
    for row in store.list_calls():
        meta_path = Path(row["folder"]) / "meta.json"
        if not meta_path.exists():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        phone = leads.digits(str(meta.get("phone") or meta.get("to") or ""))
        if meta.get("lead_id") == lead["id"] or (len(want) == 10 and phone == want):
            out.append(row)
    return out


@app.get("/leads/{lead_id}", response_class=HTMLResponse)
def lead_page(request: Request, lead_id: str, saved: int = 0, err: str = ""):
    lead, reviews, found = leads.get(lead_id)
    if lead is None:
        raise HTTPException(404, f"No lead '{lead_id}'")
    return _page(request, "lead.html", "leads_db", lead=lead, reviews=reviews, found=found,
                 err=err, gm=gmaps.SEEN.get(lead_id), gm_link=gmaps.link(lead), GMAPS=gmaps.RESULTS,
                 why=json.loads(lead["score_why"]), sources=leads.sources(lead_id), hours=json.loads(lead["hours"]), calls=_calls_for_lead(lead),
                 STATUSES=leads.STATUSES, WEBSITE_LABELS=leads.WEBSITE_LABELS, saved=saved)


@app.post("/leads/{lead_id}/whatsapp")
def lead_whatsapp(request: Request, lead_id: str, on: str = Form("")):
    """What the person saw or was told: yes, no, ask (on the call), or "" to clear it."""
    if on not in ("yes", "no", "ask", ""):
        raise HTTPException(400, "yes, no, ask or empty")
    leads.update(lead_id, whatsapp=on)
    return _back(request)


@app.post("/leads/{lead_id}/whatsapp/check")
def lead_whatsapp_check(lead_id: str):
    """Look for a WhatsApp photo on this one number: found marks yes, not found marks ask (a yes or no stays)."""
    lead = leads.get(lead_id)[0]
    if lead is None:
        raise HTTPException(404, "No such lead")
    on = lead["whatsapp"]
    try:
        shows, name = whatsapp.check(lead["d10"])
    except ValueError as e:
        return {"on": on, "said": str(e)}
    if shows:
        on, said = "yes", f"On WhatsApp as “{name}”. Is that this shop?" if name else "On WhatsApp: a photo shows."
    elif on in ("yes", "no"):
        said = "No photo shows. Your mark was kept."
    else:
        on, said = "ask", "No photo shows. Ask them on the call."
    leads.update(lead_id, whatsapp=on)
    return {"on": on, "said": said}


@app.post("/leads/{lead_id}/gmaps/mark")
def lead_gmaps_mark(request: Request, lead_id: str, on: str = Form("")):
    """What the person saw on Google Maps: match, differs, missing, or "" to clear it."""
    if on not in ("match", "differs", "missing", ""):
        raise HTTPException(400, "match, differs, missing or empty")
    lead = leads.get(lead_id)[0]
    if lead is None:
        raise HTTPException(404, "No such lead")
    leads.save_gmaps(lead_id, on, lead["gmaps_id"])
    return _back(request)


@app.post("/leads/{lead_id}/gmaps")
def lead_gmaps(lead_id: str):
    """Look this shop up on Google Maps: address, rating and reviews."""
    if leads.get(lead_id)[0] is None:
        raise HTTPException(404, "No such lead")
    try:
        if not places.has_key():
            raise places.PlacesError(NO_GOOGLE_KEY)
        gmaps.check(lead_id)
    except places.PlacesError as e:
        return RedirectResponse(f"/leads/{lead_id}?err={_q(str(e))}#gmaps", status_code=303)
    return RedirectResponse(f"/leads/{lead_id}#gmaps", status_code=303)


@app.post("/leads/{lead_id}/update")
def lead_update(lead_id: str, status: str = Form(None), dnd_checked: str = Form(None), notes: str = Form(None)):
    leads.update(lead_id, status=status, dnd_checked=dnd_checked is not None, notes=notes)
    return RedirectResponse(f"/leads/{lead_id}?saved=1", status_code=303)


# ---------------------------------------------------------------- other websites (scraper)

@app.get("/sites", response_class=HTMLResponse)
def sites_page(request: Request, edit: int = 0, msg: str = "", err: str = ""):
    return _page(request, "sites.html", "sites", sites=scraper.list_sites(), runs=scraper.recent_runs(),
                 site=scraper.get_site(edit) if edit else None, msg=msg, err=err, jobs=jobs.active())


@app.post("/sites")
def site_save(name: str = Form(""), url: str = Form(...), steps: str = Form(""), next_text: str = Form(""),
              details: str = Form(None), terms_ok: str = Form(None), site_id: int = Form(0)):
    back = f"&edit={site_id}" if site_id else ""
    if terms_ok is None:
        return RedirectResponse(f"/sites?err={_q('Check the site’s terms first, then tick the box.')}{back}", status_code=303)
    try:
        scraper.save_site(name, url, steps, next_text, details is not None, site_id or None)
    except ValueError as e:
        return RedirectResponse(f"/sites?err={_q(str(e))}{back}", status_code=303)
    return RedirectResponse("/sites?msg=Saved", status_code=303)


@app.post("/sites/{site_id}/run")
def site_run(site_id: int, what: str = Form(""), place: str = Form(""), max_leads: int = Form(50), max_minutes: int = Form(10),
             show: str = Form(None)):
    site = scraper.get_site(site_id)
    if site is None:
        raise HTTPException(404, "No such site")
    try:
        run_id = scraper.create_run(site_id, what, place, max_leads, max_minutes)
    except ValueError as e:
        return RedirectResponse(f"/sites?err={_q(str(e))}", status_code=303)
    _submit_run(run_id, f"{site['name']}: {' in '.join(x for x in (what, place) if x) or 'all'}", site["url"], show is not None)
    return RedirectResponse("/sites", status_code=303)


@app.post("/sites/runs/{run_id}/continue")
def site_run_continue(run_id: int):
    """Go on from the page where a search ended (stopped, failed, or at its limit)."""
    old = scraper.get_run(run_id)
    if old is None:
        raise HTTPException(404, "No such search")
    site = scraper.get_site(old["site_id"])
    page = "/sites" if site["saved"] else "/leads"
    try:
        new = scraper.continue_run(run_id)
    except ValueError as e:
        return RedirectResponse(f"{page}?err={_q(str(e))}", status_code=303)
    _submit_run(new, f"{site['name']}: continuing from page {old['at_page'] + 1}", site["url"], True)
    return RedirectResponse("/sites" if site["saved"] else "/leads?msg=reading", status_code=303)


@app.post("/sites/{site_id}/delete")
def site_delete(site_id: int):
    scraper.delete_site(site_id)
    return RedirectResponse("/sites?msg=Removed", status_code=303)


# ---------------------------------------------------------------- calls

@app.get("/calls", response_class=HTMLResponse)
def calls(request: Request, q: str = ""):
    rows = []
    needle = q.strip().lower()
    cid = current(request)
    plan = load_plan(cid)
    for r in all_reports(cid):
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
        rows.append({"r": r, "hit": hit, "outcome": insights.outcome_of(r, plan)})
    return _page(request, "calls.html", "calls", rows=rows, q=q, jobs=jobs.active())


@app.get("/calls/{call_id}", response_class=HTMLResponse)
def call_view(request: Request, call_id: str):
    report, row = _load(call_id)
    flags_by_turn: dict[str, list] = {}
    loose = []
    for f in report.flags:
        (flags_by_turn.setdefault(f.turn_id, []) if f.turn_id else loose).append(f)
    has_audio = report.audio.source == "audio"           # a channel per speaker
    can_play = has_audio or _audio_path(row) is not None
    timeline = [{"id": f.id, "start": f.start, "end": max(f.end, f.start + 0.4),
                 "severity": f.severity, "label": CATEGORY_LABELS.get(f.category, f.category)}
                for f in report.flags]
    plan = report.plan
    stages = plan.stages if plan else []
    try:
        cplan = load_plan(report.campaign)
        reaction_labels = {"other": "Other", **{r.id: r.label for s in cplan.stages for r in s.reactions}}
        outcome = insights.outcome_of(report, cplan)
    except FileNotFoundError:
        reaction_labels, outcome = {}, "none"
    reactions_by_stage: dict[str, list] = {}
    for cr in report.reactions:
        reactions_by_stage.setdefault(cr.stage_id, []).append(cr)
    duration = max(report.audio.duration, max((t.end for t in report.turns), default=1.0))
    # the few moments that matter most, for the overview (worst first, then in call order)
    key_moments = sorted((f for f in report.flags if f.evidence_ok),
                         key=lambda f: (issues.SEV_RANK[f.severity], f.start))[:5]
    key_moments.sort(key=lambda f: f.start)
    fixes_for = {fid: s for s in report.suggestions for fid in s.flag_ids}
    return _page(request, "call.html", "calls", current_campaign=report.campaign,
        r=report, flags_by_turn=flags_by_turn, loose_flags=loose,
        turn_audio={t.turn_id: t for t in report.audio.turns},
        flag_index={f.id: f for f in report.flags}, labels=CATEGORY_LABELS,
        has_audio=has_audio, can_play=can_play, timeline=timeline,
        n_interruptions=sum(e.kind == "interruption" for e in report.audio.events),
        plan=plan, stage_names={s.stage_id: s.name for s in stages},
        stage_status={s.stage_id: s.status for s in stages},
        check_index={c.check_id: c for c in report.checks},
        # stages whose AI checks haven't run: shown as "No issues yet", not "Done well"
        stage_pending={s.stage_id: any(c.stage == s.stage_id and c.kind == "llm" and c.passed is None
                                       for c in report.checks) for s in stages},
        overall_checks=[c for c in report.checks if c.stage == "overall"],
        failed_checks=[c for c in report.checks if c.passed is False],
        duration=duration,
        turn_stage={tid: s.stage_id for s in stages for tid in s.turn_ids},
        reactions_by_stage=reactions_by_stage, reaction_labels=reaction_labels,
        turn_text={t.id: t.text for t in report.turns},
        key_moments=key_moments, fixes_for=fixes_for, outcome=outcome,
    )


@app.post("/calls/{call_id}/reanalyze")
def reanalyze(call_id: str):
    row = store.get_call(call_id)
    if row is None:
        raise HTTPException(404, f"No analysed call '{call_id}'")
    jobs.submit(call_id, Path(row["folder"]))
    return RedirectResponse("/calls", status_code=303)


def _audio_path(row) -> Path | None:
    return next((p for n in AUDIO_NAMES if (p := Path(row["folder"]) / n).exists()), None)


@app.get("/audio/{call_id}")
def audio_file(call_id: str):
    path = _audio_path(_load(call_id)[1])
    if path is None:
        raise HTTPException(404, "No audio for this call")
    return FileResponse(path)


@app.get("/api/jobs")
def api_jobs():
    return JSONResponse([{"id": j.id, "call_id": j.call_id, "kind": j.kind, "status": j.status,
                          "last": j.log[-1] if j.log else "", "error": j.error, "link": j.link, "stopping": j.stopping}
                         for j in jobs.active()])


@app.get("/queue", response_class=HTMLResponse)
def queue_page(request: Request):
    return _page(request, "queue.html", "queue", now=time.time(), **jobs.overview())


def _back(request: Request) -> RedirectResponse:
    """To the page the button was on (its path only, never another website)."""
    ref = urlparse(request.headers.get("referer", ""))
    path = "/" + ref.path.lstrip("/\\") if ref.path else "/queue"
    return RedirectResponse(path + (f"?{ref.query}" if ref.query else ""), status_code=303)


@app.post("/jobs/stop")
def stop_all_jobs(request: Request):
    jobs.stop_all()
    return _back(request)


@app.post("/jobs/{job_id}/stop")
def stop_job(request: Request, job_id: str):
    if job_id not in jobs.JOBS:
        raise HTTPException(404, "No such job")
    jobs.stop(job_id)
    return _back(request)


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


def _save_transcript(text: str, filename: str, folder: Path, call_id: str, campaign: str) -> str:
    """Returns a note when the times had to be worked out from the recording."""
    if filename.lower().endswith(".json"):
        try:
            data = json.loads(text)
        except json.JSONDecodeError as e:
            raise ValueError(f"'{filename}' is not valid JSON: {e}")
        data.pop("call_type", None)
        data.update(call_id=call_id, campaign=campaign)
        data.pop("audio", None)                     # the uploaded audio is call.wav next to it
        Call.model_validate(data)
        (folder / "call.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        note, lines = "", parse_untimed(text)
        if lines:
            if not (folder / "call.wav").exists():
                raise ValueError("this transcript has no times. Add the recording too and the times are worked out from it.")
            text, note = add_times(lines, folder / "call.wav")
        parse_text_transcript(text)                 # raises with the bad line number
        (folder / "transcript.txt").write_text(text, encoding="utf-8")
        return note
    return ""


def _campaign_choices():
    return [c for c in campaigns.list_campaigns() if c.has_plan]


@app.get("/upload", response_class=HTMLResponse)
def upload_form(request: Request):
    return _page(request, "upload.html", "upload", choices=_campaign_choices(), error=None,
                 form={"campaign": current(request)})


@app.post("/upload", response_class=HTMLResponse)
async def upload(request: Request,
                 files: list[UploadFile] = File(default=[]),
                 pasted: str = Form(""), campaign: str = Form(""),
                 agent_channel: str = Form("left"), call_id: str = Form("")):
    campaign = campaign or current(request)
    form = {"pasted": pasted, "campaign": campaign, "agent_channel": agent_channel, "call_id": call_id}

    def fail(msg: str):
        return _page(request, "upload.html", "upload", status_code=400,
                     choices=_campaign_choices(), error=msg, form=form)

    # One drop zone takes everything; sort by extension.
    files = [f for f in files if f.filename]
    audio = [f for f in files if Path(f.filename).suffix.lower() in AUDIO_EXT]
    transcript = [f for f in files if Path(f.filename).suffix.lower() in TRANSCRIPT_EXT]
    if campaign not in {c.id for c in _campaign_choices()}:
        return fail(f"Unknown campaign '{campaign}'.")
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
        note = ""
        try:
            if "audio" in g:
                _save_audio(await g["audio"].read(), g["audio"].filename, folder, agent_channel)
            if "transcript" in g:
                text = (await g["transcript"].read()).decode("utf-8-sig")
                note = _save_transcript(text, g["transcript"].filename, folder, cid, campaign)
            elif "pasted" in g:
                note = _save_transcript(g["pasted"], "pasted.txt", folder, cid, campaign)
            (folder / "meta.json").write_text(json.dumps({"call_id": cid, "campaign": campaign, "timing_note": note}), encoding="utf-8")
            load_call(folder)                       # fail now, with a clear message, not in the job
        except (ValueError, UnicodeDecodeError) as e:
            shutil.rmtree(folder, ignore_errors=True)
            return fail(f"{stem}: {e}")
        jobs.submit(cid, folder)
    resp = RedirectResponse("/calls", status_code=303)
    resp.set_cookie(COOKIE, campaign, max_age=60 * 60 * 24 * 365, samesite="lax")
    return resp


# ---------------------------------------------------------------- insights

@app.get("/insights", response_class=HTMLResponse)
def insights_page(request: Request):
    cid = current(request)
    plan = load_plan(cid)
    reps = all_reports(cid)
    insights.ensure(cid, reps, plan)
    stored, fresh = insights.load(cid, reps, plan)
    return _page(request, "insights.html", "insights", tree=stored.tree, fresh=fresh, stored=stored,
                 k=insights.kpis(reps, plan), plan=plan, jobs=jobs.active())


@app.get("/reactions")
def old_reactions():
    return RedirectResponse("/insights", status_code=301)


# ---------------------------------------------------------------- call plan + campaigns

@app.get("/plan", response_class=HTMLResponse)
def plan_page(request: Request, msg: str = ""):
    cid = current(request)
    return _page(request, "plan.html", "plan", plan=load_plan(cid), campaign=campaigns.get(cid),
                 instruction=campaigns.read_instruction(cid), msg=msg,
                 folder=str(campaigns.CAMPAIGNS_DIR / cid))


@app.post("/plan/instruction")
def plan_instruction(request: Request, text: str = Form(...), action: str = Form("save")):
    cid = current(request)
    campaigns.save_instruction(cid, text)
    if action == "regenerate":
        return _regenerate(cid)
    return RedirectResponse("/plan?msg=saved", status_code=303)


@app.post("/plan/regenerate")
def plan_regenerate(request: Request):
    return _regenerate(current(request))


def _regenerate(cid: str):
    try:
        plan, warning = campaigns.generate_plan(cid)
    except ValueError as e:
        return RedirectResponse(f"/plan?msg={_q(str(e))}", status_code=303)
    return RedirectResponse(f"/plan?msg={'outline' if warning else 'ai'}", status_code=303)


def _q(s: str) -> str:
    from urllib.parse import quote
    return quote(s[:300])


@app.get("/checklists")
def old_checklists():
    return RedirectResponse("/plan", status_code=301)


@app.get("/campaigns/format.md")
def campaign_format():
    return Response(campaigns.instruction_format(), media_type="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="instruction.md"'})


@app.get("/campaigns/new", response_class=HTMLResponse)
def campaign_form(request: Request):
    return _page(request, "campaign_new.html", "plan", error=None, form={}, template=campaigns.instruction_format())


@app.post("/campaigns", response_class=HTMLResponse)
async def campaign_create(request: Request, name: str = Form(""), text: str = Form(""),
                          file: UploadFile | None = File(default=None)):
    if file is not None and file.filename:
        text = (await file.read()).decode("utf-8-sig")
        name = name or Path(file.filename).stem.replace("_", " ")
    if not name.strip() or not text.strip():
        return _page(request, "campaign_new.html", "plan", template=campaigns.instruction_format(), status_code=400, form={"name": name, "text": text},
                     error="Give the campaign a name and its instruction.md (paste it or choose the file).")
    try:
        cid, warning = campaigns.create(name.strip(), text)
    except ValueError as e:
        return _page(request, "campaign_new.html", "plan", template=campaigns.instruction_format(), status_code=400, form={"name": name, "text": text},
                     error=str(e))
    resp = RedirectResponse(f"/plan?msg={'outline' if warning else 'ai'}", status_code=303)
    resp.set_cookie(COOKIE, cid, max_age=60 * 60 * 24 * 365, samesite="lax")
    return resp


# ---------------------------------------------------------------- issues

def _names(plan: Checklist) -> dict:
    return issues.names_for([plan])


def _issue_views(reps: list[Report], campaign: str) -> list[issues.IssueView]:
    seen = store.first_seen()
    return [issues.view(row, reps, seen) for row in store.list_issues(campaign)]


def _candidates(reps, views, plan: Checklist) -> list[issues.Candidate]:
    # incl. won't-fix and deleted ones: don't propose them again
    tracked = {s for v in views for s in v.signatures} | store.dismissed(plan.campaign)
    return issues.find_candidates(reps, _names(plan), tracked)


@app.get("/issues", response_class=HTMLResponse)
def issues_page(request: Request):
    cid = current(request)
    plan = load_plan(cid)
    reps = all_reports(cid)
    insights.ensure(cid, reps, plan)
    views = _issue_views(reps, cid)
    cands = _candidates(reps, views, plan)
    names = _names(plan)
    columns = [(k, issues.STATUSES[k], [v for v in views if v.status == k])
               for k in ("open", "in_progress", "fix_shipped", "done")]
    stored, fresh = insights.load(cid, reps, plan)
    return _page(request, "issues.html", "issues", columns=columns, candidates=cands,
                 wont_fix=[v for v in views if v.status == "wont_fix"], note=stored.note if fresh else None,
                 refreshing=not fresh, stage_names=names["stages"], jobs=jobs.active(),
                 known_sigs=sorted({c.signature for c in cands} | {s for v in views for s in v.signatures}),
                 describe=lambda sig: issues.describe(sig, names))


@app.post("/issues", response_class=HTMLResponse)
def issue_create(request: Request, title: str = Form(...), description: str = Form(""), severity: str = Form("medium"),
                 stage: str = Form(""), signature: str = Form(""), fix: str = Form("")):
    iid = store.create_issue(campaign=current(request), title=title.strip(), description=description.strip(),
                             severity=severity if severity in issues.SEV_RANK else "medium",
                             stage=stage or None, signatures=json.dumps([signature] if signature else []),
                             fix=fix.strip(), source="manual")
    return RedirectResponse(f"/issues/{iid}", status_code=303)


def _track(c: issues.Candidate, campaign: str) -> int:
    pct = round(100 * c.calls / c.total) if c.total else 0
    desc = f"Found automatically in {c.calls} of {c.total} calls ({pct}%)."
    if c.examples and c.examples[0].note:
        desc += f" Example: {c.examples[0].note}"
    return store.create_issue(campaign=campaign, title=c.title, description=desc, severity=c.severity,
                              stage=c.stage, signatures=json.dumps([c.signature]), fix=c.fix, source="auto")


@app.post("/issues/track")
def issue_track(request: Request, signature: str = Form(...)):
    cid = current(request)
    plan = load_plan(cid)
    reps = all_reports(cid)
    c = next((c for c in _candidates(reps, _issue_views(reps, cid), plan) if c.signature == signature), None)
    if c is None:
        raise HTTPException(404, "That problem is already tracked or no longer found")
    return RedirectResponse(f"/issues/{_track(c, cid)}", status_code=303)


@app.post("/issues/track-all")
def issue_track_all(request: Request):
    cid = current(request)
    plan = load_plan(cid)
    reps = all_reports(cid)
    for c in _candidates(reps, _issue_views(reps, cid), plan):
        _track(c, cid)
    return RedirectResponse("/issues", status_code=303)


def _get_issue(issue_id: int):
    row = store.get_issue(issue_id)
    if row is None:
        raise HTTPException(404, f"No issue #{issue_id}")
    return row


@app.get("/issues/{issue_id}", response_class=HTMLResponse)
def issue_detail(request: Request, issue_id: int):
    row = _get_issue(issue_id)
    plan = load_plan(row["campaign"])
    reps = all_reports(row["campaign"])
    v = issues.view(row, reps, store.first_seen())
    names = _names(plan)
    cands = _candidates(reps, _issue_views(reps, row["campaign"]), plan)
    by_call: dict[str, list] = {}
    for e in v.evidence:
        by_call.setdefault(e.call_id, []).append(e)
    return _page(request, "issue.html", "issues", current_campaign=row["campaign"],
                 i=v, by_call=by_call, statuses=issues.STATUSES,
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
    row = _get_issue(issue_id)
    store.dismiss(row["campaign"], json.loads(row["signatures"]))   # so it isn't auto-created again
    store.delete_issue(issue_id)
    return RedirectResponse("/issues", status_code=303)
