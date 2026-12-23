"""Leads: Google Places search (faked: no real requests), ranking, CSV import, expiry and the pages."""
import json
import time

import pytest
from fastapi.testclient import TestClient

from calldoctor import jobs, leads, llm, places, store, web


def place(i, phone="044 2434 56{:02d}", website="", reviews=80, rating=4.4, review_text="Lovely silk sarees, parking is hard"):
    p = {"id": f"P{i}", "displayName": {"text": f"Shop {i}"}, "primaryTypeDisplayName": {"text": "Clothing store"},
         "types": ["clothing_store", "store"], "formattedAddress": f"{i} Usman Rd, T. Nagar, Chennai 600017",
         "addressComponents": [{"longText": "T. Nagar", "types": ["sublocality_level_1", "sublocality"]},
                               {"longText": "Chennai", "types": ["locality"]},
                               {"longText": "Tamil Nadu", "types": ["administrative_area_level_1"]},
                               {"longText": "600017", "types": ["postal_code"]}],
         "location": {"latitude": 13.04, "longitude": 80.23}, "googleMapsUri": f"https://maps.google.com/?cid={i}",
         "rating": rating, "userRatingCount": reviews, "businessStatus": "OPERATIONAL",
         "regularOpeningHours": {"weekdayDescriptions": ["Monday: 10 AM – 9 PM"]},
         "reviews": [{"rating": 5, "originalText": {"text": review_text, "languageCode": "en"},
                      "authorAttribution": {"displayName": "Priya", "uri": "https://maps.google.com/u/1"},
                      "relativePublishTimeDescription": "a month ago"}]}
    if phone:
        p["nationalPhoneNumber"] = phone.format(i)
        p["internationalPhoneNumber"] = "+91 " + phone.format(i)[1:]
    if website:
        p["websiteUri"] = website
    return p


class FakeGoogle:
    """Answers like Places Text Search: 2 pages for a quick search, one page per map square."""
    def __init__(self):
        self.calls = []

    def __call__(self, body, fields):
        self.calls.append(body)
        if fields == places.LOCATE_FIELDS:
            return {"places": [{"id": "AREA", "displayName": {"text": "T. Nagar"}, "formattedAddress": "T. Nagar, Chennai",
                                "viewport": {"low": {"latitude": 13.02, "longitude": 80.22},
                                             "high": {"latitude": 13.056, "longitude": 80.256}}}]}
        if "locationRestriction" in body:
            n = len([c for c in self.calls if "locationRestriction" in c])
            return {"places": [place(100 + n), place(1)]}         # P1 shows up in every square
        if body.get("pageToken"):
            return {"places": [place(i) for i in range(20, 25)]}
        return {"places": [place(i) for i in range(1, 21)], "nextPageToken": "next"}


@pytest.fixture
def google(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "db.sqlite")
    monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "test-key")
    fake = FakeGoogle()
    monkeypatch.setattr(places, "_post", fake)
    return fake


def _wait_jobs(timeout=30):
    end = time.time() + timeout
    while any(j.status in ("queued", "running") for j in jobs.JOBS.values()):
        assert time.time() < end, "jobs did not finish"
        time.sleep(0.1)


def test_score_ranks_the_website_offer():
    best, _ = leads.parse_place(place(1))
    assert best["score"] == 100 and best["website_kind"] == "none" and best["area"] == "T. Nagar"
    assert best["city"] == "Chennai" and best["pincode"] == "600017" and best["phone"].startswith("044")
    social, _ = leads.parse_place(place(2, website="https://www.instagram.com/shop2"))
    own, _ = leads.parse_place(place(3, website="https://shop3.in"))
    nophone, _ = leads.parse_place(place(4, phone=""))
    assert social["website_kind"] == "social" and own["website_kind"] == "own"
    assert best["score"] > social["score"] > own["score"] and nophone["score"] < best["score"]
    closed = place(5); closed["businessStatus"] = "CLOSED_PERMANENTLY"
    assert leads.parse_place(closed)[0]["score"] == 0


def test_quick_search_stores_once_and_counts_requests(google):
    sid = leads.create_search("saree shops", "T. Nagar, Chennai", "quick")
    leads.run_search(sid, log=lambda *_: None)
    s = leads.get_search(sid)
    assert (s["status"], s["requests"], s["found"], s["new"]) == ("done", 2, 24, 24)
    assert google.calls[0]["textQuery"] == "saree shops in T. Nagar, Chennai" and google.calls[1]["pageToken"] == "next"
    leads.run_search(sid, log=lambda *_: None)                    # again: refreshed, not duplicated
    assert leads.get_search(sid)["new"] == 0 and leads.find({})[1] == 24
    assert leads.usage()["used"] == 4
    lead, revs, found = leads.get("P1")
    assert revs[0]["author"] == "Priya" and found[0]["id"] == sid
    assert [r["id"] for r in leads.find({"q": "silk"})[0]][:1] and leads.find({"q": "nothing-like-this"})[1] == 0


def test_area_sweep_covers_every_square(google):
    sid = leads.create_search("saree shops", "T. Nagar, Chennai", "area")
    s = leads.get_search(sid)
    assert s["status"] == "estimated" and s["cells"] == 4 and s["area_name"] == "T. Nagar, Chennai"
    leads.run_search(sid, log=lambda *_: None)
    s = leads.get_search(sid)
    assert s["status"] == "done" and s["requests"] == 4 and s["found"] == 5      # 4 square shops + P1 once
    assert all(c["textQuery"] == "saree shops" for c in google.calls[1:])
    assert leads.usage()["locate"] == 1 and leads.usage()["search"] == 4


def test_monthly_limit_stops_a_search(google, monkeypatch):
    monkeypatch.setenv("PLACES_MONTHLY_LIMIT", "1")
    sid = leads.create_search("bakeries", "Madurai", "quick")
    leads.run_search(sid, log=lambda *_: None)
    s = leads.get_search(sid)
    assert s["status"] == "stopped" and s["requests"] == 1 and "PLACES_MONTHLY_LIMIT" in s["error"]


def test_no_key_says_how_to_add_one(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "db.sqlite")
    monkeypatch.undo()                                # the real _post, but still no key and no .env
    monkeypatch.setattr(places, "ROOT", tmp_path)
    monkeypatch.delenv("GOOGLE_PLACES_API_KEY", raising=False)
    with pytest.raises(places.PlacesError, match="GOOGLE_PLACES_API_KEY"):
        places.search_page("bakeries in Salem")
    (tmp_path / ".env").write_text("GOOGLE_PLACES_API_KEY='abc'\n", encoding="utf-8")
    assert places.has_key()


def test_csv_import_merges_duplicates(google):
    leads.run_search(leads.create_search("saree shops", "T. Nagar", "quick"), log=lambda *_: None)
    text = ("Business Name,Contact Number,Locality,City,Category,Rating,Votes\n"
            "Shop 1 (JD),+91 44 2434 5601,T. Nagar,Chennai,Sarees,4.2,31\n"      # same phone as P1
            "Ganesh Sweets,98400 12345,Mylapore,Chennai,Sweet shop,4.6,120\n"
            ",,,,,,\n")
    out = leads.import_csv(text, "justdial_tnagar.csv")
    assert out == {"added": 1, "merged": 1, "skipped": 1, "columns": out["columns"]}
    assert {"name", "phone", "area", "city", "category", "rating", "reviews_count"} <= set(out["columns"])
    g = leads.get("csv:9840012345")[0]
    assert g["source"] == "csv" and g["reviews_count"] == 120 and g["website_kind"] == "none" and g["score"] > 0
    leads.update("csv:9840012345", status="interested", notes="Owner: Ganesh")
    # later Google finds the same shop: one lead, with the team's status and notes
    with leads.connect() as con:
        leads.upsert(con, place(77, phone="098400 12345"), "sweet shops")
    assert leads.get("csv:9840012345")[0] is None
    p77 = leads.get("P77")[0]
    assert p77["status"] == "interested" and p77["notes"] == "Owner: Ganesh"
    with pytest.raises(ValueError, match="name column"):
        leads.import_csv("Phone,City\n123,Chennai\n", "x.csv")


def test_two_numbers_in_one_cell(google):
    leads.import_csv("Name,Phone\nSelvam Stores,0452-2345601 / 98421 00001\n", "a.csv")
    leads.import_csv("Name,Mobile\nSelvam,+91 98421 00001\n", "b.csv")
    lead = leads.get("csv:9842100001")[0]
    assert lead["phone"] == "98421 00001" and leads.find({})[1] == 1


def test_details_from_another_source_survive_expiry(google):
    leads.import_csv("Name,Phone,City\nShop 1,044 2434 5601,Chennai\n", "a.csv")
    leads.run_search(leads.create_search("saree shops", "T. Nagar", "quick"), log=lambda *_: None)
    assert {s["source"] for s in leads.sources("P1")} == {"csv", "google"}
    with leads.connect() as con:
        con.execute("UPDATE leads SET fetched_at = '2020-01-01T00:00:00+00:00' WHERE id = 'P1'")
    leads.expire_old()
    lead, revs, _ = leads.get("P1")
    assert lead["phone"] == "044 2434 5601" and lead["expired"] == 0 and lead["rating"] is None and not revs


def test_old_google_details_expire(google, monkeypatch):
    leads.run_search(leads.create_search("saree shops", "T. Nagar", "quick"), log=lambda *_: None)
    with leads.connect() as con:
        con.execute("UPDATE leads SET fetched_at = '2020-01-01T00:00:00+00:00' WHERE id = 'P1'")
    assert leads.expire_old() == 1
    lead, revs, _ = leads.get("P1")
    assert lead["expired"] == 1 and lead["phone"] == "" and not revs and lead["name"] == "Shop 1"
    assert "P1" not in {r["id"] for r in leads.find({})[0]} and leads.find({"expired": "1"})[1] == 24
    monkeypatch.setenv("LEADS_KEEP_DAYS", "0")
    with leads.connect() as con:
        con.execute("UPDATE leads SET fetched_at = '2020-01-01T00:00:00+00:00'")
    assert leads.expire_old() == 0


def test_talking_points_from_reviews(google, monkeypatch):
    leads.run_search(leads.create_search("saree shops", "T. Nagar", "quick"), log=lambda *_: None)
    seen = {}
    def fake(kind, system, user, schema, effort):
        seen["user"] = user
        ids = [line.split()[-1] for line in user.splitlines() if line.startswith("## lead_id")]
        return leads.LeadNotes(notes=[leads.LeadNote(lead_id=i, summary="Customers love the silk.",
                                                     talking_point="Your silk sarees get great reviews!") for i in ids])
    monkeypatch.setattr(llm, "_cached_parse", fake)
    ids = leads.needing_notes({}, 10)
    assert len(ids) == 10 and leads.write_notes(ids, log=lambda *_: None) == 10
    assert "Lovely silk sarees" in seen["user"]
    assert leads.get(ids[0])[0]["ai_point"] == "Your silk sarees get great reviews!"
    assert len(leads.needing_notes({}, 50)) == 14


def test_leads_pages(google, tmp_path):
    client = TestClient(web.app)
    assert "No Google key" not in client.get("/leads").text
    r = client.post("/leads/search", data={"what": "saree shops", "place": "T. Nagar, Chennai", "mode": "quick"},
                    follow_redirects=False)
    assert r.headers["location"] == "/leads?msg=searching"
    _wait_jobs()
    page = client.get("/leads?sort=score&phone=1").text
    assert "24 leads" in page and "Shop 1" in page and "No website" in page and "Google Maps" in page
    r = client.post("/leads/search", data={"what": "bakeries", "place": "T. Nagar", "mode": "area"}, follow_redirects=False)
    assert "estimate=" in r.headers["location"]
    assert "Run the sweep" in client.get(r.headers["location"].split("#")[0]).text
    csv_text = client.get("/leads/export.csv?city=Chennai").text
    assert csv_text.startswith("lead_id,source,name") and len(csv_text.strip().splitlines()) == 25
    r = client.post("/leads/import", files={"file": ("jd.csv", b"Name,Mobile\nKumar Stores,9876543210\n", "text/csv")},
                    follow_redirects=False)
    assert "1%20new" in r.headers["location"]
    lead_page = client.get("/leads/P1").text
    assert "Lovely silk sarees" in lead_page and "Why this score" in lead_page and "+35 no website" in lead_page
    client.post("/leads/P1/update", data={"status": "to_call", "dnd_checked": "1", "notes": "call after 11"})
    l = leads.get("P1")[0]
    assert (l["status"], l["dnd_checked"], l["notes"]) == ("to_call", 1, "call after 11")
    client.post("/leads/P1/update", data={"status": "to_call", "notes": "call after 11"})
    assert leads.get("P1")[0]["dnd_checked"] == 0
    assert client.get("/leads/nope").status_code == 404
    assert client.get("/leads/csv:9876543210").status_code == 200
    # a call whose meta.json has the lead's phone number shows on the lead page
    folder = tmp_path / "call1"; folder.mkdir()
    (folder / "meta.json").write_text(json.dumps({"call_id": "c1", "to": "+91 44 2434 5601"}), encoding="utf-8")
    with store.connect() as con:
        con.execute("INSERT INTO calls VALUES ('c1','website_proposal',?, 'r.json', 80, 0, 60, '2026-12-01', '2026-12-01')",
                    (str(folder),))
    assert 'href="/calls/c1"' in client.get("/leads/P1").text


def test_duplicates_are_joined_by_phone_number(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "db.sqlite")
    leads.import_csv("Name,Phone,City,Email\nSelvam Stores,0452-2345601 / 98421 00001,Madurai,\n"
                     "Kumar,98400 00001,Salem,\nKumar,98400 00002,Salem,\n", "a.csv")
    assert leads.import_csv("Name,Phone\nSelvam,0452 2345601\n", "b.csv")["merged"] == 1          # its second number
    with leads.connect() as con:                                        # one saved twice before numbers were compared
        for i, status, notes in (("x1", "new", "opens at 10"), ("x2", "interested", "Owner: Selvi")):
            con.execute("INSERT INTO leads (id, source, name, phone, area, status, notes, first_seen, fetched_at, updated_at) "
                        "VALUES (?, 'x', 'Selvam', ?, 'Anna Nagar', ?, ?, '2026-01-01', '', '')",
                        (i, "+91 98421 00001" if i == "x1" else "04522345601", status, notes))
            leads._index(con, i)
    client = TestClient(web.app)
    assert "Removed 2 duplicates" in client.post("/leads/duplicates").text
    lead = leads.get("x2")[0]                                           # the one the team worked on stays
    assert lead["status"] == "interested" and "Owner: Selvi" in lead["notes"] and "opens at 10" in lead["notes"]
    assert lead["city"] == "Madurai" and [s["source"] for s in leads.sources("x2")] == ["csv"]
    assert {r["phone"] for r in leads.find({"q": "kumar"})[0]} == {"98400 00001", "98400 00002"}     # same name, other number: kept
    assert leads.find({})[1] == 3 and "No duplicates" in client.post("/leads/duplicates").text
