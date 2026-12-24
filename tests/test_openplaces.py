"""Tamil Nadu shops from the open business list, and the Find leads / Lead DB pages."""
import json
import time

import pytest
from fastapi.testclient import TestClient

from calldoctor import jobs, leads, openplaces, store, web


def row(i, **kw):
    return {"id": f"o{i}", "name": f"Shop {i}", "confidence": 0.9, "websites": None, "socials": None, "emails": None,
            "phones": [f"+9198400{i:05d}"], "brand": None, "street": "5, 2nd Main Rd, Velachery", "city": "Chennai",
            "postcode": "600042", "region": "IN-TN", "status": None, "category": "electronics_store", **kw}


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(openplaces, "DIR", tmp_path / "overture")
    return tmp_path


def keep(tmp_path, rows):
    (tmp_path / "overture").mkdir(exist_ok=True)
    (tmp_path / "overture" / "tamil_nadu_2026-12-16.0.jsonl").write_text(
        "\n".join(json.dumps(s, ensure_ascii=False) for s in openplaces.pick(rows)), encoding="utf-8")


def test_only_shops_worth_calling():
    rows = [row(1), row(2, websites=["https://shop2.in"]), row(3, phones=["+914424345678"]),       # website; landline
            row(4, region="IN-KL", postcode="682001"), row(5, city="Puducherry", postcode="605001"),
            row(6, region=None, postcode=None), row(7, confidence=0.3), row(8, status="permanently_closed"),
            row(9, brand="Croma"), row(10, name="Naturals Salon - Palladam", category="beauty_salon"),
            row(11, category="hospital"), row(12, socials=["https://www.facebook.com/1"]),
            row(13), row(14, name="Other entry", phones=["+919840000013"], websites=["https://shop13.in"]),
            row(15, region=None, postcode="600 042"), row(16, name="Kumar Bakery", category="shopping"),
            row(17, name="Kumar Enterprises", category="shopping")]
    got = {s["name"]: s for s in openplaces.pick(rows)}
    assert set(got) == {"Shop 1", "Shop 12", "Shop 15", "Kumar Bakery"}
    s = got["Shop 1"]
    assert (s["phone"], s["city"], s["area"], s["state"], s["pincode"]) == ("98400 00001", "Chennai", "Velachery", "Tamil Nadu", "600042")
    assert got["Kumar Bakery"]["group"] == "Bakery & sweets" and got["Shop 12"]["website"].startswith("https://www.facebook")


def test_every_type_lands_in_its_category():
    for cat, group in openplaces.GROUP_OF.items():
        assert leads.group_of(cat.replace("_", " ").capitalize()) == group, cat
    assert set(openplaces.CATEGORIES) == set(leads.GROUPS)
    assert leads.group_of("", "Spare Parts Centre") == "Vehicles & spares"          # not a spa
    assert leads.group_of("Store", "Kumar Traders") == "Other"


def test_collect_adds_new_ones_each_time(db):
    keep(db, [row(i, confidence=0.6 + i / 100) for i in range(1, 9)]
         + [row(i, category="bakery", city="Madurai", postcode="625001", street="Simmakkal") for i in range(20, 23)])
    quiet = lambda *_: None
    assert openplaces.collect(["Electronics & mobiles", "Bakery & sweets"], 5, quiet) == {"Electronics & mobiles": 5, "Bakery & sweets": 3}
    assert leads.find({})[1] == 8 and leads.get("web:9840000008")[0] is not None     # surest first
    assert openplaces.collect(["Electronics & mobiles"], 5, quiet) == {"Electronics & mobiles": 3}
    assert openplaces.collect(["Bakery & sweets"], 5, quiet, city="Chennai") == {"Bakery & sweets": 0}
    lead = leads.get("web:9840000020")[0]
    assert (lead["source"], lead["grp"], lead["state"], lead["website_kind"]) == ("overture", "Bakery & sweets", "Tamil Nadu", "none")


def test_reading_the_published_list(db):
    duckdb = pytest.importorskip("duckdb")
    src = db / "places.parquet"
    duckdb.connect().execute(f"""COPY (SELECT 'a' AS id, {{'primary': 'Velan Mobiles'}} AS names, 0.9 AS confidence,
        NULL::VARCHAR[] AS websites, NULL::VARCHAR[] AS socials, NULL::VARCHAR[] AS emails, ['+919840012345'] AS phones,
        {{'names': {{'primary': NULL::VARCHAR}}}} AS brand, NULL::VARCHAR AS operating_status,
        [{{'freeform': '1 Car St', 'locality': 'Salem', 'postcode': '636001', 'region': 'IN-TN'}}] AS addresses,
        {{'primary': 'mobile_phone_store'}} AS taxonomy, {{'xmin': 78.1, 'ymin': 11.6}} AS bbox) TO '{src.as_posix()}' (FORMAT parquet)""")
    out = openplaces.DIR / "tamil_nadu_2026-12-16.0.jsonl"
    assert openplaces.build(src.as_posix(), out) == 1
    shops, date = openplaces.shops()
    assert shops[0]["name"] == "Velan Mobiles" and date == "2026-12-16"


def test_filters(db):
    leads.import_csv("Name,Mobile,City,Area,Category,Website\n"
                     "A Mobiles,9840000001,Chennai,Velachery,Mobile shop,\n"
                     "B Beauty,044 24345678,Chennai,Adyar,Beauty parlour,\n"
                     "C Silks,9840000003,Madurai,Simmakkal,Saree shop,https://csilks.in\n"
                     "D Silks,9840000004,Madurai,Simmakkal,Saree shop,https://facebook.com/dsilks\n", "a.csv")
    names = lambda **f: {r["name"] for r in leads.find(f)[0]}
    assert names(phone="mobile") == {"A Mobiles", "C Silks", "D Silks"} and names(phone="1") == names()
    assert names(website_kind="no_own") == {"A Mobiles", "B Beauty", "D Silks"} and len(names(website_kind="any")) == 4
    assert names(grp="Clothing & textiles", website_kind="no_own") == {"D Silks"}
    assert names(city="Chennai", area="Adyar") == {"B Beauty"}
    f = leads.facets({"city": "Madurai", "website_kind": "no_own"})
    assert [a["area"] for a in f["areas"]] == ["Simmakkal"] and f["stats"]["mobile"] == 3
    # every number is what picking it gives together with the other filters
    assert {g["grp"]: g["n"] for g in f["groups"]} == {"Clothing & textiles": 1, "Electronics & mobiles": 0, "Beauty & salons": 0}
    f = leads.facets({"grp": "Clothing & textiles", "city": "Chennai"})
    assert [(c["city"], c["n"]) for c in f["cities"]] == [("Madurai", 2)] and f["areas"] == []
    page = TestClient(web.app).get("/leads/db", params={"grp": "Clothing & textiles", "city": "Chennai"}).text
    assert "<b>0 leads</b>" in page and '<option value="Chennai" selected>Chennai (0)</option>' in page      # stays picked


def test_old_database_gets_the_new_columns(db):
    leads.import_csv("Name,Mobile,Category\nA Mobiles,9840000001,Mobile shop\n", "a.csv")
    with leads.connect() as con:
        con.execute("ALTER TABLE leads DROP COLUMN grp"); con.execute("ALTER TABLE leads DROP COLUMN d10")
    assert leads.find({"grp": "Electronics & mobiles", "phone": "mobile"})[1] == 1


def test_two_pages(db):
    keep(db, [row(i) for i in range(1, 4)])
    client = TestClient(web.app)
    assert "Tamil Nadu shops without a website" in client.get("/leads").text
    r = client.post("/leads/open", data={"grp": ["Electronics & mobiles"], "per": 2}, follow_redirects=False)
    assert r.headers["location"] == "/leads?msg=collecting"
    end = time.time() + 20
    while jobs.pending() and time.time() < end:
        time.sleep(0.05)
    page = client.get("/leads/db?phone=mobile&grp=Electronics+%26+mobiles").text
    assert "<b>2 leads</b>" in page and "Velachery" in page and "Overture Maps" in page
    assert "Exists: " in page and all(x["sure"] for x in leads.find({"sort": "sure"})[0])
    assert "err=" in client.post("/leads/open", data={"per": 2}, follow_redirects=False).headers["location"]
    r = client.get("/leads?source=overture&sort=newest", follow_redirects=False)          # older links to a filtered list
    assert r.status_code == 303 and r.headers["location"].startswith("/leads/db?") and "source=overture" in r.headers["location"]


def test_only_leads_we_can_reach(db):
    out = leads.import_csv("Name,Mobile,Email\nA Mobiles,9840000001,\nB Mobiles,,b@example.com\nC Mobiles,,\n", "a.csv")
    assert (out["added"], out["skipped"]) == (2, 1)
    with leads.connect() as con:                     # saved before this rule: kept, but not shown or counted
        con.execute("INSERT INTO leads (id, source, name, first_seen, fetched_at, updated_at) VALUES ('web:old', 'x', 'Old', '', '', '')")
        assert not leads.upsert(con, {"id": "G1", "displayName": {"text": "No phone"}}, "shops")
    f = leads.facets()
    assert {r["name"] for r in leads.find({})[0]} == {"A Mobiles", "B Mobiles"}
    assert (f["stats"]["total"], f["hidden"]) == (2, 1) and leads.get("G1")[0] is None
    assert "1 without a phone or email not shown" in TestClient(web.app).get("/leads/db").text
    leads.import_csv("Name,Mobile\nOld,9840000009\n", "b.csv")          # its number turns up later: a lead again
    assert leads.find({})[1] == 3 and leads.facets()["hidden"] == 0


def test_whatsapp_link_and_mark(db):
    leads.import_csv("Name,Phone\nA Mobiles,+91 98400 00001\nB Mobiles,98400 00002\nC Office,044 24345678\n", "a.csv")
    c = TestClient(web.app)
    page = c.get("/leads/db").text
    assert "https://wa.me/919840000001" in page and page.count("https://wa.me/") == 2          # not for the landline
    assert "https://wa.me/919840000001" in c.get("/leads/csv:9840000001").text
    r = c.post("/leads/csv:9840000001/whatsapp", data={"on": "yes"}, headers={"referer": "http://testserver/leads/db?city=X"}, follow_redirects=False)
    assert r.headers["location"] == "/leads/db?city=X"
    c.post("/leads/csv:9840000002/whatsapp", data={"on": "no"})
    names = lambda v: [r["name"] for r in leads.find({"whatsapp": v})[0]]
    assert (names("yes"), names("no"), names("unchecked")) == (["A Mobiles"], ["B Mobiles"], [])
    assert "<b>1 lead</b>" in c.get("/leads/db?whatsapp=yes").text and ",yes," in c.get("/leads/export.csv?whatsapp=yes").text
    c.post("/leads/csv:9840000001/whatsapp", data={"on": ""})
    assert names("unchecked") == ["A Mobiles"] and c.post("/leads/csv:9840000001/whatsapp", data={"on": "maybe"}).status_code == 400
    c.post("/leads/csv:9840000002/update", data={"status": "to_call"})
    assert leads.get("csv:9840000002")[0]["whatsapp"] == "no"                                  # saving the lead keeps it


def wa_page(title="Share on WhatsApp", image="https://static.whatsapp.net/x.png", body="Chat on WhatsApp with +91 98400 00001"):
    return (f'<meta property="og:title" content="{title}" /><meta property="og:image" content="{image}" />'
            f'<meta property="og:site_name" content="WhatsApp.com" /><h3>{body}</h3>')


def test_whatsapp_photo_check(db, monkeypatch):
    from calldoctor import whatsapp
    photo = "https://pps.whatsapp.net/v/1.jpg?a=1&amp;b=2"
    assert whatsapp.read(wa_page("A &amp; B Mobiles", photo, "")) == (True, "A & B Mobiles")
    assert whatsapp.read(wa_page(image=photo)) == (True, "")
    assert whatsapp.read(wa_page("A Mobiles", body="")) == (True, "A Mobiles")                # a business without a photo
    assert whatsapp.read(wa_page()) == (False, "")
    for other in ("", "<h1>Too many requests</h1>", wa_page(body="")):                         # never guessed
        with pytest.raises(ValueError):
            whatsapp.read(other)

    leads.import_csv("Name,Phone\nA Mobiles,+91 98400 00001\nC Office,044 24345678\n", "a.csv")
    c = TestClient(web.app)
    page = {"html": wa_page()}
    asked = []

    class Reply:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n): return page["html"].encode()

    monkeypatch.setattr(whatsapp, "GAP", 0)
    monkeypatch.setattr(whatsapp.urllib.request, "urlopen", lambda req, timeout: asked.append(req.full_url) or Reply())
    press = lambda i="csv:9840000001": c.post(f"/leads/{i}/whatsapp/check")
    mark = lambda: leads.get("csv:9840000001")[0]["whatsapp"]
    assert "Check photo" in c.get("/leads/db").text
    assert press().json()["on"] == mark() == "ask" and "phone=919840000001&" in asked[0]
    assert "<b>1 lead</b>" in c.get("/leads/db?whatsapp=ask").text
    page["html"] = "blocked"
    assert "by hand" in press().json()["said"] and mark() == "ask"
    page["html"] = wa_page("A Mobiles", photo, "")
    assert "A Mobiles" in press().json()["said"] and mark() == "yes"
    page["html"] = wa_page()
    assert press().json()["on"] == mark() == "yes"                                             # no photo doesn't undo a yes
    n = len(asked)
    office = leads.find({"q": "Office"})[0][0]["id"]
    assert "Only mobile" in press(office).json()["said"] and len(asked) == n and press("nope").status_code == 404
