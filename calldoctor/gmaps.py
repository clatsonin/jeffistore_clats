"""Check a lead against Google Maps: is it there, is the address the same, and what do its reviews say.

Uses the official Places API (places.py), 1 request a shop, or 2 when the first doesn't find it. Google's terms
let us keep a place's ID, but not save its address or reviews. So the database gets only the ID and our own
result; what Google said is kept in memory for the lead's page and is gone when the dashboard closes.
"""
from __future__ import annotations

import re
from datetime import datetime
from difflib import SequenceMatcher
from typing import Callable
from urllib.parse import urlencode

from . import jobs, leads, places, streets

RESULTS = {"match": "Address confirmed", "differs": "Address differs", "missing": "Not found", "closed": "Closed"}
KEEP = 300                      # shops whose Google details are held in memory
SEEN: dict[str, dict] = {}      # lead id -> what Google said


def link(lead) -> str:
    """Google Maps opened on this shop. Free: an ordinary link a person opens, not an API request."""
    ask = {"api": 1, "query": ", ".join(x for x in (lead["name"], lead["address"] or lead["city"]) if x)}
    if lead["gmaps_id"]:
        ask["query_place_id"] = lead["gmaps_id"]
    return "https://www.google.com/maps/search/?" + urlencode(ask)


def _squash(s: str) -> str:
    return re.sub(r"\W+", "", (s or "").lower())


def _pin(row) -> str:
    return row["pincode"] or (re.findall(r"\b[1-9]\d{5}\b", row["address"] or "") or [""])[-1]


def _pick(lead, found: list[dict]):
    """The result that is this shop: the same phone number, else the same name in the same street or pincode."""
    for p in found:
        if len(lead["d10"]) == 10 and leads.digits(p["phone_intl"] or p["phone"]) == lead["d10"]:
            return p, "the same phone number"
    for p in found:
        near = (_pin(p) and _pin(p) == _pin(lead)) or streets.same(lead["street"], streets.street_of(p["address"]))
        if near and SequenceMatcher(None, _squash(lead["name"]), _squash(p["name"])).ratio() >= 0.85:
            return p, "the same name nearby; the phone number is different or missing on Google"
    return None, ""


def compare(lead, p: dict) -> tuple[str, list[str]]:
    """match or differs, and what is different."""
    why = []
    mine, theirs = _pin(lead), _pin(p)
    if mine and theirs and mine != theirs:
        why.append(f"Pincode: yours is {mine}, Google has {theirs}.")
    street = streets.street_of(p["address"])
    same_street = streets.same(lead["street"], street)
    if lead["street"] and street and not same_street and _squash(lead["street"]) not in _squash(p["address"]):
        why.append(f"Street: yours is {lead['street']}, Google has {street}.")
    if not why and not same_street and not (mine and theirs):
        why.append("There wasn't enough in the two addresses to compare. Look at them yourself.")
    return ("differs" if why else "match"), why


def _ask(text: str) -> list[tuple[dict, list[dict], dict]]:
    if leads.usage()["left"] < 1:
        raise places.PlacesError("This month's Google request limit is used up (PLACES_MONTHLY_LIMIT in .env).")
    raw, _ = places.search_page(text)
    with leads.connect() as con:
        leads.record_use(con, places.SKU_SEARCH)
    return [(*leads.parse_place(p), p) for p in raw]


def check(lead_id: str) -> str:
    """Look the shop up on Google Maps and keep the result. Returns a key of RESULTS."""
    lead = leads.get(lead_id)[0]
    if lead is None:
        raise ValueError("No such lead")
    asks = [", ".join(x for x in (lead["name"], lead["address"] or lead["city"]) if x)]
    if len(lead["d10"]) == 10:
        asks.append(f"+91 {lead['d10'][:5]} {lead['d10'][5:]}")
    place, how = None, ""
    for text in asks:
        got = _ask(text)
        place, how = _pick(lead, [g[0] for g in got])
        if place:
            break
    seen = {"at": datetime.now().strftime("%d %b, %H:%M"), "why": []}
    if place is None:
        result = "missing"
    else:
        reviews, raw = next((r, p) for q, r, p in got if q is place)
        photos = [(r.get("authorAttribution") or {}).get("photoUri", "") for r in raw.get("reviews", [])]
        result, why = compare(lead, place)
        if place["business_status"].startswith("CLOSED"):
            result = "closed"
            why.insert(0, "Google says it's closed " + ("for good." if place["business_status"] == "CLOSED_PERMANENTLY" else "for now."))
        seen.update(place=place, how=how, why=why, reviews=[{**r, "photo": u} for r, u in zip(reviews, photos)])
    SEEN.pop(lead_id, None)
    SEEN[lead_id] = seen
    while len(SEEN) > KEEP:
        SEEN.pop(next(iter(SEEN)))
    leads.save_gmaps(lead_id, result, place["id"] if place else "")
    return result


def check_many(ids: list[str], log: Callable[[str], None] = print) -> dict:
    count = dict.fromkeys(RESULTS, 0)
    for n, lead_id in enumerate(ids, 1):
        jobs.check()
        count[check(lead_id)] += 1
        log(f"Google Maps: {n} of {len(ids)} · " + ", ".join(f"{v} {RESULTS[k].lower()}" for k, v in count.items() if v))
    return count
