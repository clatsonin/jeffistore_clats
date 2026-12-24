"""Streets read from addresses, and the Google Maps check (faked: no real requests)."""
import pytest
from fastapi.testclient import TestClient

from calldoctor import gmaps, leads, places, store, streets, web


@pytest.mark.parametrize("address, street", [
    ("No.26 B, First Floor, E Jones Rd, Chennai, 600015", "E Jones Road"),
    ("14,NSR Road, 4th Cross Rd, Coimbatore, 641011", "NSR Road"),
    ("110, S Veli St, Madurai", "S Veli Street"),
    ("Yaaz Automotive, 23/47, Pycrofts 1st Street, Chennai", "Pycrofts 1st Street"),
    ("No.141, #16 A, 100 Feet Rd, Chennai", "100 Feet Road"),
    ("AJ 70, 9th Main Rd, Chennai", "9th Main Road"),
    ("Citadines, 290, Rajiv Gandhi Salai, Old Mahabalipuram Road, Chennai", "Rajiv Gandhi Salai"),
    ("KUMBAKONAM MAIN ROAD, Neyveli", "Kumbakonam Main Road"),
    ("Devi Chit Fund Complex 5/35 Junction Main Road, Salem", "Junction Main Road"),
    ("5 Th Street Kannagi Nagar", "5th Street"),
    ("TTK Rd, next to Dell store, Chennai", "TTK Road"),
    ("near Periyar Bus Stand Road, Madurai", ""), ("51A, Chennai, 600042", ""), ("St Mary's Complex, Salem", ""), ("", "")])
def test_street(address, street):
    assert streets.street_of(address) == street


def test_same_street():
    assert streets.same("Nethaji Road", "Netaji Rd") and streets.same("E Jones Road", "Jones Road")
    assert not streets.same("Gandhi Road", "Nehru Road") and not streets.same("Main Road", "Main Road")


def shop(name="Sri Balaji Mobiles", phone="+91 98400 00001", address="12, Usman Rd, T. Nagar, Chennai, 600017", pin="600017",
         status="OPERATIONAL", i="G1"):
    return {"id": i, "displayName": {"text": name}, "formattedAddress": address, "businessStatus": status, "rating": 4.3,
            "userRatingCount": 57, "internationalPhoneNumber": phone, "websiteUri": "https://balaji.example",
            "addressComponents": [{"longText": pin, "types": ["postal_code"]}, {"longText": "Chennai", "types": ["locality"]}],
            "reviews": [{"rating": 5, "text": {"text": "Honest repair"}, "relativePublishTimeDescription": "a week ago",
                         "authorAttribution": {"displayName": "Priya", "uri": "https://maps.google.com/u/1", "photoUri": "https://lh3.example/p"}}]}


@pytest.fixture
def google(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "db.sqlite")
    monkeypatch.setenv("GOOGLE_PLACES_API_KEY", "test-key")
    gmaps.SEEN.clear()
    answers, asked = [], []
    monkeypatch.setattr(places, "_post", lambda body, fields: asked.append(body["textQuery"]) or {"places": answers.pop(0) if answers else []})
    leads.import_csv("Name,Phone,Address,Area,City,Pincode\n"
                     'Sri Balaji Mobiles,98400 00001,"12, Usman Road, Chennai",T. Nagar,Chennai,600017\n'
                     'Anna Tyres,98400 00002,"5/2, Anna Salai, Chennai",Guindy,Chennai,600032\n'
                     'Meena Silks,98400 00003,"7, Usman Rd, Salem",,Salem,636001\n', "a.csv")
    return answers, asked


A = "csv:9840000001"


def test_address_confirmed_and_reviews_are_not_saved(google):
    answers, asked = google
    answers.append([shop("Another Shop", "+91 90000 00000", i="X"), shop()])
    c = TestClient(web.app)
    page = c.post(f"/leads/{A}/gmaps").text
    assert "Address confirmed" in page and "Honest repair" in page and "Priya" in page and "balaji.example" in page
    lead, reviews, _ = leads.get(A)
    assert (lead["gmaps"], lead["gmaps_id"]) == ("match", "G1") and len(asked) == 1 and leads.usage()["search"] == 1
    assert not reviews and lead["rating"] is None and lead["website"] == ""                     # only the result and the ID
    with store.connect() as con:
        assert not [line for line in con.iterdump() if "Honest repair" in line or "12, Usman Rd, T. Nagar" in line]
    gmaps.SEEN.clear()                                                                          # the dashboard was closed
    page = c.get(f"/leads/{A}").text
    assert "Address confirmed" in page and "Honest repair" not in page and "Check again" in page


@pytest.mark.parametrize("found, result, said", [
    (shop(address="9, Nehru St, Chennai, 600050", pin="600050"), "differs", "Google has 600050"),
    (shop(address="9, Nehru St, Chennai, 600017"), "differs", "Google has Nehru Street"),
    (shop(status="CLOSED_PERMANENTLY"), "closed", "closed for good"),
    (shop(phone=""), "match", "different or missing on Google"),
    (shop("Sri Balaji Mobile", "+91 44 2434 5678"), "match", "different or missing on Google")])
def test_results(google, found, result, said):
    google[0].append([found])
    assert gmaps.check(A) == result
    assert said in TestClient(web.app).get(f"/leads/{A}").text


def test_not_found_tries_the_phone_number_too(google):
    answers, asked = google
    answers += [[shop("Balaji Bakery", "+91 90000 00000")], []]
    assert gmaps.check(A) == "missing" and asked == ["Sri Balaji Mobiles, 12, Usman Road, Chennai", "+91 98400 00001"]
    answers += [[], [shop("Balaji Cell World")]]                                                # another name, the same number
    assert gmaps.check(A) == "match" and leads.usage()["search"] == 4


def test_filters_and_twenty_at_once(google, monkeypatch):
    answers, _ = google
    c = TestClient(web.app)
    names = lambda **f: sorted(r["name"] for r in leads.find(f)[0])
    assert names(street="usman rd") == ["Meena Silks", "Sri Balaji Mobiles"] and names(street="Usman Road", city="Salem") == ["Meena Silks"]
    assert names(street="anna") == ["Anna Tyres"] and names(street="%") == []
    page = c.get("/leads/db?city=Salem").text
    assert 'value="Usman Road"' in page and 'value="Anna Salai"' not in page
    assert "<b>2 leads</b>" in c.get("/leads/db?street=usman").text
    monkeypatch.setattr(web.jobs, "submit_task", lambda label, fn, **kw: fn(lambda *_: None))
    answers += [[shop()]]
    c.post("/leads/gmaps", data={"qs": "street=usman&city=Chennai"})
    assert names(gmaps="match") == ["Sri Balaji Mobiles"] and names(gmaps="unchecked") == ["Anna Tyres", "Meena Silks"]
    assert "already checked" in c.post("/leads/gmaps", data={"qs": "street=usman&city=Chennai"}).text


def test_without_a_key_or_over_the_limit(google, monkeypatch):
    c = TestClient(web.app)
    monkeypatch.setenv("PLACES_MONTHLY_LIMIT", "1")
    google[0].append([])
    assert "limit is used up" in c.post(f"/leads/{A}/gmaps").text and leads.get(A)[0]["gmaps"] == ""
    monkeypatch.setattr(places, "has_key", lambda: False)
    page = c.post(f"/leads/{A}/gmaps").text
    assert "needs a Google key" in page and "https://www.google.com/maps/search/?api=1&amp;query=Sri+Balaji" in page
    assert "needs a Google key" in c.post("/leads/gmaps", data={"qs": ""}).text


def test_marks_made_by_hand(google):
    c = TestClient(web.app)
    page = c.get("/leads/db").text
    assert page.count('target="gmaps"') == 3 and "https://www.google.com/maps/search/?api=1&amp;query=Anna+Tyres" in page
    for on in ("match", "differs", "missing", ""):
        assert c.post(f"/leads/{A}/gmaps/mark", data={"on": on}).status_code == 200 and leads.get(A)[0]["gmaps"] == on
    assert c.post(f"/leads/{A}/gmaps/mark", data={"on": "x"}).status_code == 400
    assert c.post("/leads/nope/gmaps/mark", data={"on": "match"}).status_code == 404
