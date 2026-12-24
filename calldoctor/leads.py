"""Leads: businesses found on Google Maps, stored, ranked and searchable.

Design note: one row per business, keyed by Google's place ID, so running a
search again updates a business instead of adding it twice. The team's own
fields (status, Do Not Disturb checked, notes) are never touched by Google
updates. Reviews sit in their own table; names, addresses and review text are
in a full-text index (SQLite FTS5) for the search box.

Ranking is for the website offer: an open business with a phone number, real
reviews and no website of its own comes first. `score` explains itself in
`score_why` so the team can see why a lead is on top.

Lists from elsewhere (Justdial exports, the team's own sheets) come in as CSV
files: rows are matched to existing leads by phone number (last 10 digits) so
nothing is added twice, and their IDs start with "csv:". Other websites
(scraper.py) work the same way, with "web:" IDs. When Google later finds the
same business, the row is merged into it, team fields kept.

`lead_sources` remembers every source that has the business and what that
source said about it, so a lead found in three places shows all three.

Google's terms limit how long Places data may be kept (place IDs may be kept
for good). So Google's details are cleared after LEADS_KEEP_DAYS (default 30;
0 keeps them) and only the name, type, area, place ID and the team's own
fields stay; re-running a search fills a business in again.
"""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from . import jobs, places, store, streets

STATUSES = {"new": "New", "to_call": "To call", "called": "Called", "interested": "Interested",
            "not_interested": "Not interested", "do_not_call": "Do not call"}
SOCIAL = ("facebook.com", "fb.com", "instagram.com", "wa.me", "whatsapp.com", "justdial.com", "indiamart.com",
          "linktr.ee", "business.site", "sulekha.com", "youtube.com", "x.com", "twitter.com", "g.page",
          "google.com", "goo.gl", "swiggy.com", "zomato.com")
WEBSITE_LABELS = {"none": "No website", "social": "Only a social or listing page", "own": "Has a website"}
# The team's shop categories. The first one whose words appear in the type (then in the name) wins.
GROUPS = {
    "Electronics & mobiles": "electronic mobile phone computer laptop appliance camera video_game telecom cctv",
    "Beauty & salons": "beauty salon parlour parlor hair barber spa_ skin_care nail cosmetic makeup massage tattoo bridal",
    "Clothing & textiles": "clothing textile fashion garment saree sari silk apparel boutique fabric tailor readymade lingerie sewing",
    "Jewellery": "jewelry jewellery jeweller jeweler watch_store",
    "Footwear & bags": "shoe footwear luggage leather bag_store",
    "Bakery & sweets": "bakery sweet dessert cake ice_cream candy chocolat confection",
    "Restaurants & cafes": "restaurant cafe coffee eatery tiffin biryani fast_food juice tea_ diner caterer",
    "Grocery & supermarkets": "grocery supermarket convenience fruit vegetable butcher meat fish_market dairy organic produce specialty_food provision maligai",
    "Medical & pharmacy": "pharmacy drugstore medical optician eyewear optical",
    "Furniture & home": "furniture mattress home_goods kitchen home_decor curtain interior lighting home_improvement carpet",
    "Hardware & building": "hardware building_supply paint plumbing tile electrical_supply timber lumber cement sanitary pipes",
    "Vehicles & spares": "automotive auto_ car_ motorcycle bike tire tyre spare_part vehicle two_wheeler",
    "Gifts, books & stationery": "gift book stationery toy florist flower art_supply print photo craft",
    "Fitness & sports": "gym fitness sport yoga",
}
CONTACT = "(phone != '' OR email != '')"        # only businesses we can reach count as leads
MOBILE = "substr(d10, 1, 1) IN ('6', '7', '8', '9')"
SORTS = {"score": "score DESC, reviews_count DESC", "reviews": "reviews_count DESC", "rating": "rating DESC, reviews_count DESC",
         "newest": "first_seen DESC", "name": "name COLLATE NOCASE", "sure": "sure DESC, score DESC"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS leads (
    id            TEXT PRIMARY KEY,          -- Google place ID, or csv:/web:<phone or name>
    source        TEXT NOT NULL DEFAULT 'google',  -- where it was first found: google | csv | a site's host name
    name          TEXT NOT NULL DEFAULT '',
    grp           TEXT NOT NULL DEFAULT '',  -- the team's category (GROUPS)
    d10           TEXT NOT NULL DEFAULT '',  -- the phone's last 10 digits; mobiles start with 6-9
    whatsapp      TEXT NOT NULL DEFAULT '',  -- yes | no | ask (no photo shows: ask on the call); '' = not checked
    street        TEXT NOT NULL DEFAULT '',  -- read from the address (streets.py)
    sure          INTEGER,                   -- 0-100: how sure Overture Maps is that the shop exists (openplaces.py)
    gmaps         TEXT NOT NULL DEFAULT '',  -- the Google Maps check: match | differs | missing | closed (gmaps.py)
    gmaps_id      TEXT NOT NULL DEFAULT '',  -- the place ID it matched, the one detail Google lets us keep
    gmaps_at      TEXT NOT NULL DEFAULT '',
    category      TEXT NOT NULL DEFAULT '',  -- Google's main type, e.g. "Clothing store"
    types         TEXT NOT NULL DEFAULT '[]',
    address       TEXT NOT NULL DEFAULT '',
    area          TEXT NOT NULL DEFAULT '',  -- neighbourhood, e.g. T. Nagar
    city          TEXT NOT NULL DEFAULT '',
    state         TEXT NOT NULL DEFAULT '',
    pincode       TEXT NOT NULL DEFAULT '',
    lat           REAL, lng REAL,
    phone         TEXT NOT NULL DEFAULT '',
    phone_intl    TEXT NOT NULL DEFAULT '',
    email         TEXT NOT NULL DEFAULT '',
    website       TEXT NOT NULL DEFAULT '',
    website_kind  TEXT NOT NULL DEFAULT 'none',   -- none | social | own
    maps_url      TEXT NOT NULL DEFAULT '',
    rating        REAL,
    reviews_count INTEGER NOT NULL DEFAULT 0,
    price_level   TEXT NOT NULL DEFAULT '',
    hours         TEXT NOT NULL DEFAULT '[]',
    business_status TEXT NOT NULL DEFAULT '',
    score         INTEGER NOT NULL DEFAULT 0,
    score_why     TEXT NOT NULL DEFAULT '[]',
    ai_summary    TEXT NOT NULL DEFAULT '',   -- Claude: what the reviews say
    ai_point      TEXT NOT NULL DEFAULT '',   -- Claude: an opening line for the call
    searched_as   TEXT NOT NULL DEFAULT '',   -- what the team searched for when it was found
    status        TEXT NOT NULL DEFAULT 'new',
    dnd_checked   INTEGER NOT NULL DEFAULT 0, -- someone checked the Do Not Disturb register
    notes         TEXT NOT NULL DEFAULT '',
    expired       INTEGER NOT NULL DEFAULT 0, -- Google details cleared after LEADS_KEEP_DAYS
    first_seen    TEXT NOT NULL,
    fetched_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lead_reviews (
    lead_id TEXT NOT NULL, idx INTEGER NOT NULL, author TEXT, author_uri TEXT, rating INTEGER,
    text TEXT, lang TEXT, when_text TEXT, published TEXT, PRIMARY KEY (lead_id, idx)
);
CREATE TABLE IF NOT EXISTS lead_sources (     -- every place a lead was found, with that source's own details
    lead_id TEXT NOT NULL, source TEXT NOT NULL, url TEXT NOT NULL DEFAULT '', label TEXT NOT NULL DEFAULT '',
    data TEXT NOT NULL DEFAULT '{}', seen_at TEXT NOT NULL, PRIMARY KEY (lead_id, source)
);
CREATE TABLE IF NOT EXISTS lead_searches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    what TEXT NOT NULL, place TEXT NOT NULL,
    mode TEXT NOT NULL,                       -- quick | area
    area_name TEXT NOT NULL DEFAULT '', viewport TEXT, cell_km REAL, cells INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,                     -- estimated | queued | running | done | stopped | failed
    requests INTEGER NOT NULL DEFAULT 0, found INTEGER NOT NULL DEFAULT 0, new INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, finished_at TEXT
);
CREATE TABLE IF NOT EXISTS lead_found (lead_id TEXT NOT NULL, search_id INTEGER NOT NULL, PRIMARY KEY (lead_id, search_id));
CREATE TABLE IF NOT EXISTS places_usage (month TEXT NOT NULL, sku TEXT NOT NULL, n INTEGER NOT NULL, PRIMARY KEY (month, sku));
CREATE VIRTUAL TABLE IF NOT EXISTS leads_fts USING fts5(lead_id UNINDEXED, name, category, place, reviews);
"""


def connect():
    con = store.connect()
    con.executescript(SCHEMA)
    if "email" not in {r[1] for r in con.execute("PRAGMA table_info(leads)")}:      # lists made before other websites
        con.execute("ALTER TABLE leads ADD COLUMN email TEXT NOT NULL DEFAULT ''")
        con.execute("INSERT OR IGNORE INTO lead_sources SELECT id, source, maps_url, searched_as, '{}', fetched_at FROM leads")
    if "street" not in {r[1] for r in con.execute("PRAGMA table_info(leads)")}:
        for col in ("street", "gmaps", "gmaps_id", "gmaps_at"):
            con.execute(f"ALTER TABLE leads ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")
        con.executemany("UPDATE leads SET street = ? WHERE id = ?",
                        [(streets.street_of(r["address"]), r["id"]) for r in con.execute("SELECT id, address FROM leads").fetchall()])
    if "sure" not in {r[1] for r in con.execute("PRAGMA table_info(leads)")}:
        con.execute("ALTER TABLE leads ADD COLUMN sure INTEGER")
    if "grp" not in {r[1] for r in con.execute("PRAGMA table_info(leads)")}:
        con.execute("ALTER TABLE leads ADD COLUMN grp TEXT NOT NULL DEFAULT ''")
        con.execute("ALTER TABLE leads ADD COLUMN d10 TEXT NOT NULL DEFAULT ''")
        for r in con.execute("SELECT id FROM leads").fetchall():
            _index(con, r["id"])
    if "whatsapp" not in {r[1] for r in con.execute("PRAGMA table_info(leads)")}:
        con.execute("ALTER TABLE leads ADD COLUMN whatsapp TEXT NOT NULL DEFAULT ''")
    return con


def group_of(category: str, name: str = "") -> str:
    """The team's category for a business type such as "Clothing store"; the name decides when the type doesn't say."""
    for text in (category, name):
        text = re.sub(r"[^a-z0-9]+", "_", (text or "").lower())
        for group, words in GROUPS.items():
            if any(("_" + text + "_").find("_" + w) >= 0 for w in words.split()):
                return group
    return "Other"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- from Google to a lead

def website_kind(url: str) -> str:
    if not url:
        return "none"
    host = (urlparse(url if "//" in url else "//" + url).hostname or "").lower()
    return "social" if any(host == d or host.endswith("." + d) for d in SOCIAL) else "own"


def parse_place(p: dict) -> tuple[dict, list[dict]]:
    """Google's place JSON -> lead fields and its reviews."""
    comp = {}
    for c in p.get("addressComponents", []):
        for t in c.get("types", []):
            comp.setdefault(t, c.get("longText", ""))
    types = p.get("types", [])
    category = (p.get("primaryTypeDisplayName") or {}).get("text") \
        or (p.get("primaryType") or (types[0] if types else "")).replace("_", " ").capitalize()
    loc = p.get("location") or {}
    website = p.get("websiteUri", "")
    lead = {
        "id": p["id"], "name": (p.get("displayName") or {}).get("text", ""), "category": category,
        "types": json.dumps(types), "address": p.get("formattedAddress", ""),
        "area": comp.get("sublocality_level_1") or comp.get("sublocality") or comp.get("neighborhood", ""),
        "city": comp.get("locality") or comp.get("administrative_area_level_3") or comp.get("administrative_area_level_2", ""),
        "state": comp.get("administrative_area_level_1", ""), "pincode": comp.get("postal_code", ""),
        "lat": loc.get("latitude"), "lng": loc.get("longitude"),
        "phone": p.get("nationalPhoneNumber", ""), "phone_intl": p.get("internationalPhoneNumber", ""),
        "website": website, "website_kind": website_kind(website), "maps_url": p.get("googleMapsUri", ""),
        "rating": p.get("rating"), "reviews_count": p.get("userRatingCount", 0) or 0,
        "price_level": (p.get("priceLevel") or "").replace("PRICE_LEVEL_", "").replace("_", " ").lower(),
        "hours": json.dumps((p.get("regularOpeningHours") or {}).get("weekdayDescriptions", [])),
        "business_status": p.get("businessStatus", ""),
    }
    lead["score"], why = score(lead)
    lead["score_why"] = json.dumps(why)
    reviews = [{"idx": i, "author": (r.get("authorAttribution") or {}).get("displayName", ""),
                "author_uri": (r.get("authorAttribution") or {}).get("uri", ""), "rating": r.get("rating"),
                "text": (r.get("originalText") or r.get("text") or {}).get("text", ""),
                "lang": (r.get("originalText") or r.get("text") or {}).get("languageCode", ""),
                "when_text": r.get("relativePublishTimeDescription", ""), "published": r.get("publishTime", "")}
               for i, r in enumerate(p.get("reviews", []))]
    return lead, reviews


def score(lead: dict) -> tuple[int, list[str]]:
    """0-100 for the website offer, with the reasons."""
    if lead.get("business_status") and lead["business_status"] != "OPERATIONAL":
        return 0, ["Closed on Google"]
    pts, why = 0, []
    if lead.get("phone"):
        pts += 30; why.append("+30 has a phone number")
    else:
        why.append("+0 no phone number on Google: can't be called")
    kind = lead.get("website_kind", "none")
    if kind == "none":
        pts += 35; why.append("+35 no website")
    elif kind == "social":
        pts += 25; why.append("+25 only a social or listing page, no website of its own")
    else:
        why.append("+0 already has a website")
    n = lead.get("reviews_count") or 0
    if n >= 50:
        pts += 25; why.append(f"+25 {n} reviews: a busy, real shop")
    elif n >= 10:
        pts += 15; why.append(f"+15 {n} reviews: an active shop")
    elif n >= 1:
        pts += 5; why.append(f"+5 {n} review{'s' if n > 1 else ''}")
    r = lead.get("rating")
    if r is not None and r >= 4:
        pts += 10; why.append(f"+10 rated {r}")
    elif r is not None and r < 3:
        pts -= 5; why.append(f"-5 rated {r}")
    return max(0, min(100, pts)), why


def upsert(con, place: dict, searched_as: str, search_id: int | None = None) -> bool:
    """Save or refresh one business from Google. Returns True if it's new."""
    lead, reviews = parse_place(place)
    now = _now()
    is_new = con.execute("SELECT 1 FROM leads WHERE id = ?", (lead["id"],)).fetchone() is None
    if is_new and not lead["phone"]:
        return False                         # can't be reached, so not a lead
    twin = _twin(con, lead["phone"]) if is_new else None
    cols = list(lead)
    con.execute(
        f"INSERT INTO leads ({','.join(cols)}, searched_as, first_seen, fetched_at, updated_at, expired) "
        f"VALUES ({','.join('?' * len(cols))}, ?, ?, ?, ?, 0) ON CONFLICT(id) DO UPDATE SET "
        + ", ".join(f"{c}=excluded.{c}" for c in cols if c != "id")
        + ", fetched_at=excluded.fetched_at, updated_at=excluded.updated_at, expired=0, "
          "searched_as=CASE WHEN leads.searched_as = '' THEN excluded.searched_as ELSE leads.searched_as END",
        [lead[c] for c in cols] + [searched_as, now, now, now])
    con.execute("DELETE FROM lead_reviews WHERE lead_id = ?", (lead["id"],))
    con.executemany("INSERT INTO lead_reviews VALUES (?,?,?,?,?,?,?,?,?)",
                    [(lead["id"], r["idx"], r["author"], r["author_uri"], r["rating"], r["text"], r["lang"],
                      r["when_text"], r["published"]) for r in reviews])
    _index(con, lead["id"])
    _saw(con, lead["id"], "google", lead["maps_url"], searched_as, {})
    if twin is not None:                 # the same shop came in from a list or website: keep one, with the team's fields
        con.execute("UPDATE leads SET status = ?, dnd_checked = ?, notes = ?, first_seen = ?, email = ?, whatsapp = ? WHERE id = ?",
                    (twin["status"], twin["dnd_checked"], twin["notes"], twin["first_seen"], twin["email"], twin["whatsapp"], lead["id"]))
        con.execute("UPDATE OR IGNORE lead_sources SET lead_id = ? WHERE lead_id = ?", (lead["id"], twin["id"]))
        con.execute("DELETE FROM lead_sources WHERE lead_id = ?", (twin["id"],))
        con.execute("DELETE FROM leads WHERE id = ?", (twin["id"],))
        con.execute("DELETE FROM leads_fts WHERE lead_id = ?", (twin["id"],))
        is_new = False
    if search_id is not None:
        con.execute("INSERT OR IGNORE INTO lead_found VALUES (?, ?)", (lead["id"], search_id))
    return is_new


def digits(phone: str) -> str:
    """Last 10 digits of an Indian number: the same for 044 2434 5678, +91 44 2434 5678 and 914424345678."""
    d = re.sub(r"\D", "", phone or "")
    return d[-10:] if len(d) >= 10 else d


def _saw(con, lead_id: str, source: str, url: str, label: str, data: dict) -> None:
    con.execute("INSERT INTO lead_sources VALUES (?,?,?,?,?,?) ON CONFLICT(lead_id, source) DO UPDATE SET "
                "url=excluded.url, label=excluded.label, data=excluded.data, seen_at=excluded.seen_at",
                (lead_id, source, url, label, json.dumps(data, ensure_ascii=False), _now()))


def sources(lead_id: str) -> list[dict]:
    with connect() as con:
        rows = con.execute("SELECT * FROM lead_sources WHERE lead_id = ? ORDER BY seen_at", (lead_id,)).fetchall()
    return [{**dict(r), "data": json.loads(r["data"])} for r in rows]


def _twin(con, phone: str):
    if not (d := digits(phone)) or len(d) < 10:
        return None
    for r in con.execute("SELECT * FROM leads WHERE source != 'google' AND phone != ''"):
        if digits(r["phone"]) == d:
            return r
    return None


def _index(con, lead_id: str) -> None:
    row = con.execute("SELECT name, category, area, city, address, pincode, phone FROM leads WHERE id = ?", (lead_id,)).fetchone()
    con.execute("UPDATE leads SET grp = ?, d10 = ?, street = ? WHERE id = ?",
                (group_of(row["category"], row["name"]), digits(row["phone"]), streets.street_of(row["address"]), lead_id))
    text = " ".join(r[0] or "" for r in con.execute("SELECT text FROM lead_reviews WHERE lead_id = ?", (lead_id,)))
    con.execute("DELETE FROM leads_fts WHERE lead_id = ?", (lead_id,))
    con.execute("INSERT INTO leads_fts VALUES (?,?,?,?,?)", (lead_id, row["name"], row["category"],
                " ".join([row["area"], row["city"], row["address"], row["pincode"]]), text))


# ---------------------------------------------------------------- Google usage

def month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def record_use(con, sku: str, n: int = 1) -> None:
    con.execute("INSERT INTO places_usage VALUES (?, ?, ?) ON CONFLICT(month, sku) DO UPDATE SET n = n + ?",
                (month(), sku, n, n))


def usage() -> dict:
    """Requests sent to Google this month, against the limit set in .env."""
    with connect() as con:
        by = {r["sku"]: r["n"] for r in con.execute("SELECT sku, n FROM places_usage WHERE month = ?", (month(),))}
    limit = int(places.setting("PLACES_MONTHLY_LIMIT", "1000") or 1000)
    used = sum(by.values())
    return {"used": used, "limit": limit, "left": max(0, limit - used), "search": by.get(places.SKU_SEARCH, 0),
            "locate": by.get(places.SKU_LOCATE, 0), "key": places.has_key()}


# ---------------------------------------------------------------- searches

def create_search(what: str, place: str, mode: str) -> int:
    """Quick: one search, queued. Area: find the area's map box first (1 request) for the estimate."""
    what, place = what.strip(), place.strip()
    if not what or not place:
        raise ValueError("Say what to look for and where.")
    fields = {"what": what, "place": place, "mode": mode, "status": "queued", "created_at": _now()}
    if mode == "area":
        if usage()["left"] < 1:
            raise ValueError("This month's Google request limit is used up (PLACES_MONTHLY_LIMIT in .env).")
        box = places.locate(place)
        with connect() as con:
            record_use(con, places.SKU_LOCATE)
        if box is None:
            raise ValueError(f"Google couldn't find “{place}”. Try adding the city, e.g. “Adyar, Chennai”.")
        cell_km, cells = places.plan_grid(box["viewport"])
        fields.update(status="estimated", area_name=box["address"] or box["name"], viewport=json.dumps(box["viewport"]),
                      cell_km=cell_km, cells=cells)
    with connect() as con:
        cur = con.execute(f"INSERT INTO lead_searches ({','.join(fields)}) VALUES ({','.join('?' * len(fields))})",
                          list(fields.values()))
        return cur.lastrowid


def get_search(search_id: int):
    with connect() as con:
        return con.execute("SELECT * FROM lead_searches WHERE id = ?", (search_id,)).fetchone()


def recent_searches(n: int = 8):
    with connect() as con:
        return con.execute("SELECT * FROM lead_searches WHERE status != 'cancelled' ORDER BY id DESC LIMIT ?", (n,)).fetchall()


def set_search(search_id: int, **f) -> None:
    with connect() as con:
        con.execute(f"UPDATE lead_searches SET {', '.join(k + ' = ?' for k in f)} WHERE id = ?", [*f.values(), search_id])


def run_search(search_id: int, log: Callable[[str], None] = print) -> None:
    """Run a quick search, or sweep an area square by square; squares that hit 60 results are split in four."""
    s = get_search(search_id)
    set_search(search_id, status="running", error="", requests=0, found=0, new=0)
    requests, found, new = 0, set(), 0
    if s["mode"] == "area":
        todo = [(s["what"], r, 0) for r in places.grid(json.loads(s["viewport"]), s["cell_km"])]
    else:
        todo = [(f"{s['what']} in {s['place']}", None, 0)]
    total = len(todo)
    status, error = "done", ""
    try:
        while todo:
            text, rect, depth = todo.pop(0)
            token, got = None, 0
            for _ in range(places.MAX_PAGES):
                if usage()["left"] < 1:
                    raise _Stop("Stopped: this month's Google request limit is used up. "
                                "Raise PLACES_MONTHLY_LIMIT in .env to go on.")
                jobs.check()
                page, token = places.search_page(text, rect, token)
                requests += 1
                got += len(page)
                with connect() as con:
                    record_use(con, places.SKU_SEARCH)
                    for p in page:
                        new += upsert(con, p, s["what"], search_id)
                        found.add(p["id"])
                if not token:
                    break
            if rect and token is None and got >= places.PAGE_SIZE * places.MAX_PAGES and depth < 2:
                todo += [(text, r, depth + 1) for r in places.split(rect)]    # more shops than Google shows
                total += 4
            elif rect and token and depth < 2:
                todo += [(text, r, depth + 1) for r in places.split(rect)]
                total += 4
            set_search(search_id, requests=requests, found=len(found), new=new)
            log(f"{s['what']} · square {total - len(todo)} of {total} · {len(found)} found, {new} new")
    except jobs.Stopped:
        set_search(search_id, status="stopped", error="You stopped it. What it had already found is kept.",
                   requests=requests, found=len(found), new=new, finished_at=_now())
        raise
    except _Stop as e:
        status, error = "stopped", str(e)
    except places.PlacesError as e:
        status, error = "failed", str(e)
    set_search(search_id, status=status, error=error, requests=requests, found=len(found), new=new, finished_at=_now())
    remove_duplicates()                      # Google can list one shop twice
    log(error or f"Done: {len(found)} businesses, {new} new, {requests} Google requests")
    if status == "failed":
        raise RuntimeError(error)


class _Stop(Exception):
    pass


def clear_stale() -> None:
    """Searches that were waiting or running when the dashboard last closed never finished."""
    with connect() as con:
        con.execute("UPDATE lead_searches SET status = 'stopped', error = 'The dashboard was closed before it finished.' "
                    "WHERE status IN ('queued', 'running')")


# ---------------------------------------------------------------- reading leads

def expire_old() -> int:
    """Clear Google's details from leads not refreshed for LEADS_KEEP_DAYS days. Returns how many."""
    days = int(places.setting("LEADS_KEEP_DAYS", "30") or 0)
    if days <= 0:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    with connect() as con:
        ids = [r[0] for r in con.execute("SELECT id FROM leads WHERE expired = 0 AND source = 'google' "
                                         "AND fetched_at < ?", (cutoff,))]
        for i in ids:
            con.execute("UPDATE leads SET address='', lat=NULL, lng=NULL, phone='', phone_intl='', website='', "
                        "website_kind='none', rating=NULL, reviews_count=0, price_level='', hours='[]', score=0, "
                        "score_why='[]', ai_summary='', ai_point='', expired=1 WHERE id = ?", (i,))
            con.execute("DELETE FROM lead_reviews WHERE lead_id = ?", (i,))
            for r in con.execute("SELECT data FROM lead_sources WHERE lead_id = ? AND source != 'google'", (i,)).fetchall():
                if data := json.loads(r["data"]):         # another source has it too: keep that source's details
                    _fill(con, i, data)
                    con.execute("UPDATE leads SET expired = 0, fetched_at = ? WHERE id = ?", (_now(), i))
            _index(con, i)
    return len(ids)


def _fts(q: str) -> str:
    words = re.findall(r"\w+", q, re.UNICODE)
    return " ".join(f'"{w}"*' for w in words)


def _where(f: dict) -> tuple[str, list]:
    sql, args = ["1=1"], []
    if not f.get("expired"):
        sql += ["expired = 0", CONTACT]
    if q := _fts(f.get("q", "")):
        sql.append("id IN (SELECT lead_id FROM leads_fts WHERE leads_fts MATCH ?)"); args.append(q)
    if f.get("source"):
        sql.append("id IN (SELECT lead_id FROM lead_sources WHERE source = ?)"); args.append(f["source"])
    for col in ("state", "city", "area", "grp", "category", "status"):
        if f.get(col):
            sql.append(f"{col} = ?"); args.append(f[col])
    if f.get("website_kind") == "no_own":
        sql.append("website_kind != 'own'")
    elif f.get("website_kind") not in (None, "", "any"):
        sql.append("website_kind = ?"); args.append(f["website_kind"])
    if f.get("phone") == "mobile":
        sql.append(f"length(d10) = 10 AND {MOBILE}")
    elif f.get("phone"):
        sql.append("phone != ''")
    if f.get("whatsapp") in ("yes", "no", "ask"):
        sql.append("whatsapp = ?"); args.append(f["whatsapp"])
    elif f.get("whatsapp") == "unchecked":
        sql.append(f"whatsapp = '' AND length(d10) = 10 AND {MOBILE}")
    if words := streets.spelled_out(f.get("street", "")):
        sql.append("instr(lower(street), ?)"); args.append(words.lower())
    if f.get("gmaps") == "unchecked":
        sql.append("gmaps = '' AND source != 'google'")
    elif f.get("gmaps"):
        sql.append("gmaps = ?"); args.append(f["gmaps"])
    if f.get("open", True):
        sql.append("business_status IN ('', 'OPERATIONAL')")
    if f.get("min_rating"):
        sql.append("rating >= ?"); args.append(float(f["min_rating"]))
    if f.get("min_reviews"):
        sql.append("reviews_count >= ?"); args.append(int(f["min_reviews"]))
    return " AND ".join(sql), args


def find(f: dict, limit: int = 50, offset: int = 0) -> tuple[list, int]:
    where, args = _where(f)
    order = SORTS.get(f.get("sort") or "score", SORTS["score"])
    with connect() as con:
        total = con.execute(f"SELECT COUNT(*) FROM leads WHERE {where}", args).fetchone()[0]
        rows = con.execute(f"SELECT * FROM leads WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
                           [*args, limit, offset]).fetchall()
    return rows, total


def facets(f: dict | None = None) -> dict:
    """Choices for the filters. Each number is what you'd get by picking it together with the other filters set."""
    f = f or {}

    def count(col, *leave_out, order="n DESC"):
        where, args = _where({k: v for k, v in f.items() if k not in (col, *leave_out)})
        return con.execute(f"SELECT {col}, COUNT(*) n FROM leads WHERE {where} AND {col} != '' GROUP BY {col} COLLATE NOCASE "
                           f"ORDER BY {order}, {col} LIMIT 1000", args).fetchall()

    with connect() as con:
        now = {r["grp"]: r["n"] for r in count("grp")}
        groups = [{"grp": r["grp"], "n": now.get(r["grp"], 0)} for r in con.execute(
            f"SELECT grp FROM leads WHERE expired = 0 AND {CONTACT} AND grp != '' GROUP BY grp ORDER BY grp = 'Other', COUNT(*) DESC, grp")]
        cities, areas, roads = count("city", "area", "street"), count("area", "street"), count("street")
        where, args = _where({k: v for k, v in f.items() if k != "source"})
        srcs = con.execute(f"SELECT source, COUNT(*) n FROM lead_sources WHERE lead_id IN (SELECT id FROM leads WHERE {where}) "
                           "GROUP BY source ORDER BY n DESC", args).fetchall()
        st = con.execute(f"SELECT COUNT(*) total, SUM(length(d10) = 10 AND {MOBILE}) mobile, SUM(phone != '') phone, SUM(website_kind != 'own') no_site, "
                         "SUM(phone != '' AND website_kind != 'own' AND business_status IN ('', 'OPERATIONAL') "
                         "AND status IN ('new', 'to_call')) ready, SUM(status NOT IN ('new', 'to_call')) contacted "
                         f"FROM leads WHERE expired = 0 AND {CONTACT}").fetchone()
        hidden = con.execute(f"SELECT COUNT(*) FROM leads WHERE expired = 0 AND NOT {CONTACT}").fetchone()[0]
        expired = con.execute("SELECT COUNT(*) FROM leads WHERE expired = 1").fetchone()[0]
    return {"streets": roads, "areas": areas, "groups": groups, "sources": srcs, "cities": cities, "stats": dict(st), "expired": expired, "hidden": hidden}


def get(lead_id: str):
    with connect() as con:
        lead = con.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
        revs = con.execute("SELECT * FROM lead_reviews WHERE lead_id = ? ORDER BY idx", (lead_id,)).fetchall()
        found = con.execute("SELECT s.* FROM lead_searches s JOIN lead_found f ON f.search_id = s.id "
                            "WHERE f.lead_id = ? ORDER BY s.id DESC", (lead_id,)).fetchall()
    return lead, revs, found


def save_gmaps(lead_id: str, result: str, place_id: str) -> None:
    with connect() as con:
        con.execute("UPDATE leads SET gmaps = ?, gmaps_id = ?, gmaps_at = ? WHERE id = ?", (result, place_id, _now(), lead_id))


def update(lead_id: str, status: str | None = None, dnd_checked: bool | None = None, notes: str | None = None,
           whatsapp: str | None = None) -> None:
    f = {}
    if whatsapp in ("yes", "no", "ask", ""):
        f["whatsapp"] = whatsapp
    if status in STATUSES:
        f["status"] = status
    if dnd_checked is not None:
        f["dnd_checked"] = int(dnd_checked)
    if notes is not None:
        f["notes"] = notes.strip()
    if f:
        f["updated_at"] = _now()
        with connect() as con:
            con.execute(f"UPDATE leads SET {', '.join(k + ' = ?' for k in f)} WHERE id = ?", [*f.values(), lead_id])


EXPORT_COLS = ["id", "source", "name", "phone_intl", "phone", "email", "grp", "category", "street", "area", "city", "state", "pincode", "address",
               "website", "website_kind", "rating", "reviews_count", "score", "status", "dnd_checked", "whatsapp", "gmaps", "sure",
               "ai_point", "maps_url"]


def export_csv(f: dict) -> str:
    rows, _ = find(f, limit=100_000)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([{"id": "lead_id", "grp": "category_group"}.get(c, c) for c in EXPORT_COLS])
    for r in rows:
        w.writerow([r[c] for c in EXPORT_COLS])
    return buf.getvalue()


# ---------------------------------------------------------------- CSV import (Justdial lists etc.)

# header words that mean each field, in Justdial exports and everyday sheets
CSV_HEADERS = {
    "name": ["business name", "company", "shop name", "store name", "name", "business", "title"],
    "phone": ["phone", "mobile", "contact", "number", "tel", "whatsapp"],
    "email": ["email", "e-mail", "mail"],
    "category": ["category", "type", "business type", "industry"],
    "address": ["address", "full address", "location"],
    "area": ["area", "locality", "neighbourhood", "neighborhood"],
    "city": ["city", "town", "district"],
    "state": ["state"],
    "pincode": ["pincode", "pin code", "pin", "postal code", "zip"],
    "website": ["website", "site", "url", "web"],
    "rating": ["rating", "stars"],
    "reviews_count": ["reviews", "review count", "votes", "ratings count"],
}


def _columns(header: list[str]) -> dict[str, int]:
    """Which CSV column holds which field: exact header names first, then headers containing the word."""
    low = [h.strip().lower() for h in header]
    cols: dict[str, int] = {}
    for exact in (True, False):
        for field, words in CSV_HEADERS.items():
            if field in cols:
                continue
            for w in words:
                hit = next((i for i, h in enumerate(low) if i not in cols.values()
                            and (h == w if exact else w in h)), None)
                if hit is not None:
                    cols[field] = hit
                    break
    return cols


def _num(s: str, kind=float):
    m = re.search(r"\d+(\.\d+)?", (s or "").replace(",", ""))
    return kind(float(m.group())) if m else None


def import_csv(text: str, filename: str) -> dict:
    """Add a CSV list of businesses. Rows matching a lead's phone number update it instead of adding a copy."""
    rows = list(csv.reader(io.StringIO(text.lstrip("\ufeff"))))
    if not rows:
        raise ValueError("The file is empty.")
    cols = _columns(rows[0])
    if "name" not in cols:
        raise ValueError("Couldn't find a name column. The first row should have headers like Name, Phone, Address, City.")
    count = {"added": 0, "merged": 0, "skipped": 0}
    with connect() as con:
        phones = phone_index(con)
        for row in rows[1:]:
            data = {f: row[i].strip() for f, i in cols.items() if i < len(row) and row[i].strip()}
            count[add_business(con, phones, data, "csv", filename)] += 1
    return {**count, "columns": sorted(cols)}


# ---------------------------------------------------------------- one business from a list or a website

ROW_FIELDS = ("category", "address", "area", "city", "state", "pincode", "phone", "email", "website")


def split_phones(text: str) -> list[str]:
    """"0452-2345601 / 98421 00001" -> both numbers, a mobile first (the one most likely to be answered)."""
    nums = [p.strip() for p in re.split(r"[/,;|]|\bor\b", text or "") if len(re.sub(r"\D", "", p)) >= 6]
    return sorted(nums, key=lambda p: not re.fullmatch(r"[6-9]\d{9}", digits(p)))


def phone_index(con) -> dict[str, str]:
    """10-digit phone number (a lead's second numbers too) -> lead id, for matching new rows to leads we have."""
    index = {}
    for r in con.execute("SELECT lead_id, data FROM lead_sources WHERE data LIKE '%other_phones%'"):
        for n in _numbers(json.loads(r["data"]).get("other_phones", "")):
            index.setdefault(n, r["lead_id"])
    return {**index, **{digits(r["phone"]): r["id"] for r in con.execute("SELECT id, phone FROM leads WHERE phone != ''")}}


def _numbers(text: str) -> list[str]:
    return [d for p in split_phones(text) if len(d := digits(p)) == 10]


def remove_duplicates() -> int:
    """Join leads that share a phone number into one. Returns how many extra ones were removed.
    The number has to match: the same name with another number may be another branch. The lead the team has worked on
    stays (then Google's, then the best scored), and gets the details, notes and sources of the others."""
    with connect() as con:
        second = {}
        for r in con.execute("SELECT lead_id, data FROM lead_sources WHERE data LIKE '%other_phones%'"):
            second.setdefault(r["lead_id"], []).extend(_numbers(json.loads(r["data"]).get("other_phones", "")))
        rows = con.execute("SELECT * FROM leads WHERE expired = 0 AND phone != '' ORDER BY status IN ('new', 'to_call'), "
                           "status = 'new', notes = '', source != 'google', score DESC, first_seen, id").fetchall()
        rank, owner, removed = {r["id"]: i for i, r in enumerate(rows)}, {}, 0
        for r in rows:
            nums = {n for n in [digits(r["phone"]), *second.get(r["id"], [])] if len(n) == 10}
            same = sorted({owner[n] for n in nums if n in owner}, key=rank.get)      # two, when r's numbers link them
            keep, extra = (same or [r["id"]])[0], same[1:] + ([r["id"]] if same else [])
            for i in extra:
                _join(con, keep, con.execute("SELECT * FROM leads WHERE id = ?", (i,)).fetchone())
                owner = {n: keep if o == i else o for n, o in owner.items()}
            removed += len(extra)
            owner.update(dict.fromkeys(nums, keep))
    return removed


def _join(con, keep: str, extra) -> None:
    _fill(con, keep, {**{f: extra[f] for f in ROW_FIELDS}, "rating": str(extra["rating"] or ""),
                      "reviews_count": str(extra["reviews_count"])})
    con.execute("UPDATE leads SET dnd_checked = MAX(dnd_checked, ?), notes = TRIM(notes || char(10) || ?, char(10)), "
                "first_seen = MIN(first_seen, ?), whatsapp = CASE WHEN whatsapp IN ('', 'ask') AND ? != '' THEN ? ELSE whatsapp END WHERE id = ?",
                (extra["dnd_checked"], extra["notes"], extra["first_seen"], extra["whatsapp"], extra["whatsapp"], keep))
    con.execute("UPDATE leads SET sure = COALESCE(sure, ?) WHERE id = ?", (extra["sure"], keep))
    con.execute("UPDATE leads SET gmaps = ?, gmaps_id = ?, gmaps_at = ? WHERE id = ? AND gmaps = ''",
                (extra["gmaps"], extra["gmaps_id"], extra["gmaps_at"], keep))
    if not con.execute("SELECT 1 FROM lead_reviews WHERE lead_id = ?", (keep,)).fetchone():
        con.execute("UPDATE lead_reviews SET lead_id = ? WHERE lead_id = ?", (keep, extra["id"]))
    for table in ("lead_sources", "lead_found"):
        con.execute(f"UPDATE OR IGNORE {table} SET lead_id = ? WHERE lead_id = ?", (keep, extra["id"]))
    for table in ("lead_sources", "lead_found", "lead_reviews", "leads_fts"):
        con.execute(f"DELETE FROM {table} WHERE lead_id = ?", (extra["id"],))
    con.execute("DELETE FROM leads WHERE id = ?", (extra["id"],))
    _index(con, keep)


def _fill(con, lead_id: str, data: dict) -> None:
    """Fill in only what the lead is missing, then rank it again."""
    lead = dict(con.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone())
    fill = {f: data[f] for f in ROW_FIELDS if data.get(f) and not lead[f]}
    if lead["rating"] is None and (rating := _num(data.get("rating", ""))) is not None:
        fill["rating"], fill["reviews_count"] = rating, _num(data.get("reviews_count", ""), int) or 0
    if not fill:
        return
    if "website" in fill:
        fill["website_kind"] = website_kind(fill["website"])
    fill["score"], why = score({**lead, **fill})
    fill["score_why"] = json.dumps(why)
    con.execute(f"UPDATE leads SET {', '.join(k + ' = ?' for k in fill)} WHERE id = ?", [*fill.values(), lead_id])
    _index(con, lead_id)


def add_business(con, phones: dict[str, str], data: dict, source: str, label: str, url: str = "") -> str:
    """Save one business found outside Google: "added", "merged" (already a lead) or "skipped"
    (no name, or a new business with no phone or email)."""
    name = data.get("name", "")
    if not name:
        return "skipped"
    if len(nums := split_phones(data.get("phone", ""))) > 1:
        data = {**data, "phone": nums[0], "other_phones": ", ".join(nums[1:])}
    d = digits(data.get("phone", ""))
    by_name = re.sub(r"\W+", "-", " ".join([name, data.get("area", ""), data.get("city", "")]).lower()).strip("-")
    slug = d if len(d) == 10 else by_name
    mine = _numbers(data.get("phone", "") + "," + data.get("other_phones", ""))
    existing = next((phones[n] for n in mine if n in phones), None)
    if existing is None:
        row = con.execute("SELECT id FROM leads WHERE id IN (?, ?)", (f"csv:{slug}", f"web:{slug}")).fetchone()
        if row is None:                      # seen before without its phone number
            row = con.execute("SELECT id FROM leads WHERE id IN (?, ?) AND phone = ''",
                              (f"csv:{by_name}", f"web:{by_name}")).fetchone()
        existing = row["id"] if row else None
    if existing:
        _fill(con, existing, data)
        if len(d) == 10:
            for n in mine:
                phones.setdefault(n, existing)
        before = con.execute("SELECT data FROM lead_sources WHERE lead_id = ? AND source = ?", (existing, source)).fetchone()
        old = json.loads(before["data"]) if before else {}
        main = digits(con.execute("SELECT phone FROM leads WHERE id = ?", (existing,)).fetchone()["phone"])
        every = ",".join(x.get(k, "") for x in (data, old) for k in ("phone", "other_phones"))
        if others := [n for n in dict.fromkeys(_numbers(every)) if n != main]:        # never forget a second number
            data = {**data, "other_phones": ", ".join(others)}
        _saw(con, existing, source, url, label, data)
        return "merged"
    if not data.get("phone") and not data.get("email"):
        return "skipped"
    lead = {"id": f"{'csv' if source == 'csv' else 'web'}:{slug}", "source": source, "name": name,
            **{f: data.get(f, "") for f in ROW_FIELDS}, "website_kind": website_kind(data.get("website", "")),
            "rating": _num(data.get("rating", "")), "reviews_count": _num(data.get("reviews_count", ""), int) or 0}
    lead["score"], why = score(lead)
    lead["score_why"] = json.dumps(why)
    now, c = _now(), list(lead)
    con.execute(f"INSERT INTO leads ({','.join(c)}, searched_as, first_seen, fetched_at, updated_at) "
                f"VALUES ({','.join('?' * len(c))}, ?, ?, ?, ?)", [lead[k] for k in c] + [label, now, now, now])
    _index(con, lead["id"])
    _saw(con, lead["id"], source, url, label, data)
    for n in mine:
        phones.setdefault(n, lead["id"])
    return "added"


# ---------------------------------------------------------------- Claude: talking points from reviews

class LeadNote(BaseModel):
    lead_id: str
    summary: str = Field(description="one line: what customers praise and complain about, only from the reviews given")
    talking_point: str = Field(description="one short, friendly opening line for the call that shows the agent knows "
                                           "the shop, in simple English (the team turns it into Tanglish); link it to "
                                           "a free website only where it fits naturally")


class LeadNotes(BaseModel):
    notes: list[LeadNote]


NOTES_SYSTEM = """\
You help Jeffi Stores' calling team prepare for calls to small businesses in \
India. Jeffi Stores offers each business a free website. For each business you \
get its name, type, area, Google rating and its latest Google reviews. Write a \
one-line summary of what customers say, and one opening line the agent can use. \
Use only what the reviews and details say; never invent facts. If there are no \
reviews, say so in the summary and base the line on the type of business."""


def write_notes(lead_ids: list[str], log: Callable[[str], None] = print) -> int:
    """Claude's summary and opening line for each lead, 8 leads per request. Returns how many were written."""
    from . import llm

    done = 0
    for i in range(0, len(lead_ids), 8):
        chunk, lines = lead_ids[i:i + 8], []
        for lid in chunk:
            lead, revs, _ = get(lid)
            if lead is None:
                continue
            lines.append(f"## lead_id {lid}\n{lead['name']} · {lead['category']} · {lead['area']}, {lead['city']} · "
                         f"rating {lead['rating']} from {lead['reviews_count']} reviews")
            lines += [f"- {r['rating']}★ {(r['text'] or '').strip()[:400]}" for r in revs if r["text"]] or ["- (no reviews)"]
        out = llm._cached_parse("leadnotes", NOTES_SYSTEM, "\n".join(lines), LeadNotes, effort="low")
        with connect() as con:
            for n in out.notes:
                if n.lead_id in chunk:
                    con.execute("UPDATE leads SET ai_summary = ?, ai_point = ? WHERE id = ?",
                                (n.summary, n.talking_point, n.lead_id))
                    done += 1
        log(f"Talking points: {done} of {len(lead_ids)} leads")
    return done


def needing_notes(f: dict, n: int = 20) -> list[str]:
    """The top-ranked leads in the current view that have no talking point yet."""
    where, args = _where(f)
    with connect() as con:
        return [r[0] for r in con.execute(
            f"SELECT id FROM leads WHERE {where} AND ai_point = '' ORDER BY score DESC, reviews_count DESC LIMIT ?",
            [*args, n])]
