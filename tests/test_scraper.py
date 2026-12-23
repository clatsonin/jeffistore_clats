"""Other websites: a real browser on a small local site; Claude is replaced by a simple reader."""
import json
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from calldoctor import jobs, leads, llm, scraper, store, web

SHOPS = {1: [("Meena Bakery", "98400 10001"), ("Raja Sweets", "98400 10002")],
         2: [("Kavi Cakes", "98400 10003")]}
FORM = """<form action="/list"><label>Search <input name="q"></label>
<select name="city" aria-label="City"><option>Salem</option><option>Madurai</option></select><button>Find</button></form>"""


class Site(BaseHTTPRequestHandler):
    seen: list = []
    loops: set = set()               # shop ids whose page redirects to itself for ever

    def log_message(self, *a):
        pass

    def do_GET(self):
        u, status = urlsplit(self.path), 200
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        Site.seen.append((self.path, self.headers["User-Agent"]))
        if u.path == "/shop" and q["id"] in Site.loops:
            self.send_response(302)
            self.send_header("Location", self.path)
            self.end_headers()
            return
        if u.path == "/robots.txt":
            body = "User-agent: *\nDisallow: /private\nCrawl-delay: 1.5"
        elif u.path == "/list":
            n = int(q.get("page", 1))
            body = f"<h1>{q.get('q')} in {q.get('city')}</h1>" + "".join(
                f'<p>SHOP: <a href="/shop?id={n}{i}">{name}</a></p>' for i, (name, _) in enumerate(SHOPS[n]))
            if n == 1:
                body += f'<a href="/list?q={q.get("q")}&city={q.get("city")}&page=2">Next</a>'
        elif u.path == "/shop":
            name, phone = SHOPS[int(q["id"][0])][int(q["id"][1])]
            body = f'<p>SHOP: {name}</p><a href="tel:{phone}">Call</a>'
        elif u.path == "/labelled":
            body = '<script type="application/ld+json">' + json.dumps({"@graph": [
                {"@type": "Organization", "name": "The Directory", "telephone": "1800"},
                *[{"@type": "ClothingStore", "name": f"Silk {i}", "telephone": f"+91 98400 2000{i}",
                   "address": {"streetAddress": "1 Main Rd", "addressLocality": "Madurai", "postalCode": "625001"},
                   "aggregateRating": {"ratingValue": 4.5, "reviewCount": 60}} for i in range(3)]]}) + "</script>"
        elif u.path == "/captcha":
            body = "Please verify you are human"
        elif u.path == "/no":
            status, body = 403, "no"
        elif u.path == "/moved":                  # "localhost" counts as another website than 127.0.0.1
            body = f'<script>location.href = "http://localhost:{self.server.server_port}/list?q=a&city=b"</script>'
        elif u.path == "/parked":
            body = "The domain example.in maybe for sale. Click here for more information."
        elif u.path == "/to-private":
            body = '<a href="/private" target="_blank">Members</a>'
        else:
            body = FORM
        self.send_response(status)
        self.send_header("Content-Type", "text/plain" if u.path == "/robots.txt" else "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body.encode())


@pytest.fixture
def site(monkeypatch, tmp_path):
    monkeypatch.setattr(store, "DB_PATH", tmp_path / "db.sqlite")
    monkeypatch.setattr(scraper, "DELAY", 0)

    def reader(kind, system, user, schema, effort):
        rows = [{"name": m[1].strip(), "link": m[2] or ""} for m in re.finditer(r"SHOP: ([^\[\n]+)(?:\[(L\d+)\])?", user)]
        if phone := re.search(r"tel:([\d ]+)", user):
            rows[0]["phone"] = phone[1]
        return schema(businesses=rows + [{"name": "Made Up Shop", "phone": "9999999999"}])
    monkeypatch.setattr(llm, "_cached_parse", reader)
    Site.seen, Site.loops = [], set()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def run(url, steps="", what="", place="", most=50, minutes=10, **kw):
    rid = scraper.create_run(scraper.save_site("Test", url, steps, **kw), what, place, most, minutes)
    try:
        scraper.run_site(rid, log=lambda *_: None)
    except RuntimeError:
        pass
    return scraper.get_run(rid)


def test_fixed_steps_search_pages_and_details(site):
    steps = "type Search = {what}\nchoose City = {place}\nclick Find"
    r = run(site, steps, "bakeries & sweets", "Madurai", details=True)
    assert (r["status"], r["error"], r["pages"], r["found"], r["new"]) == ("done", "", 2, 3, 3)
    rows = {l["name"]: l for l in leads.find({"source": "127.0.0.1"})[0]}
    assert set(rows) == {"Meena Bakery", "Raja Sweets", "Kavi Cakes"}         # the made-up shop is dropped
    assert leads.digits(rows["Kavi Cakes"]["phone"]) == "9840010003"          # only on its own page
    assert any("bakeries+%26+sweets&city=Madurai" in p for p, _ in Site.seen)
    assert all("automated" in ua for _, ua in Site.seen)
    src = leads.sources(rows["Kavi Cakes"]["id"])[0]
    assert src["url"].endswith("/shop?id=20") and src["label"] == "bakeries & sweets in Madurai"
    assert run(site, steps, "bakeries & sweets", "Madurai", details=True)["new"] == 0
    assert leads.find({})[1] == 3


def test_ends_at_the_leads_or_minutes_asked_for(site, monkeypatch):
    url = site + "/list?q=a&city=b"
    r = run(url, details=True, most=1)
    assert (r["status"], r["new"]) == ("done", 1) and "1 new leads you asked for" in r["error"]
    assert sum(p.startswith("/shop") for p, _ in Site.seen) == 1 and not any("page=2" in p for p, _ in Site.seen)
    r = run(url, details=True, most=1)                      # again: the one we have doesn't count, so it goes on to a new one
    assert r["new"] == 1 and leads.find({})[1] == 2
    real, late = time.monotonic, []
    monkeypatch.setattr(scraper.time, "monotonic", lambda: real() + (3600 if late else 0))
    monkeypatch.setattr(scraper, "_details", lambda v, row: late.append(row))
    r = run(url, details=True, minutes=5)
    assert r["new"] == 0 and "5 minutes were up" in r["error"] and len(late) == 1 and r["pages"] == 1


def go_on(run_id):
    new = scraper.continue_run(run_id)
    try:
        scraper.run_site(new, log=lambda *_: None)
    except RuntimeError:
        pass
    return scraper.get_run(new)


def shops_opened():
    return [p for p, _ in Site.seen if p.startswith("/shop")]


def test_a_shop_page_that_redirects_in_a_circle_is_skipped(site):
    Site.loops = {"10"}
    r = run(site + "/list?q=a&city=b", details=True)
    assert (r["status"], r["pages"], r["new"], r["more"]) == ("done", 2, 2, 0) and "1 shop page didn't open and was skipped" in r["error"]


def test_three_in_a_row_stop_the_run_and_it_can_continue(site, monkeypatch):
    Site.loops = {"10", "11", "20"}
    r = run(site + "/list?q=a&city=b", details=True)
    assert r["status"] == "stopped" and "3 shop pages in a row" in r["error"] and "in a circle" in r["error"] and r["more"] == 1
    Site.loops = set()
    Site.seen = []
    r2 = go_on(r["id"])
    assert (r2["status"], r2["new"]) == ("done", 1) and shops_opened() == ["/shop?id=20"]        # page 2 only, not from the start
    with pytest.raises(ValueError, match="nothing left"):
        scraper.continue_run(r["id"])


def test_continue_doesnt_open_the_same_shops_again(site):
    r = run(site + "/list?q=a&city=b", details=True, most=1)
    assert r["more"] == 1 and "Press Continue" in r["error"]
    Site.seen = []
    r = go_on(r["id"])
    assert r["new"] == 1 and shops_opened() == ["/shop?id=11"]
    r = go_on(r["id"])
    assert r["new"] == 1 and shops_opened()[1:] == ["/shop?id=20"] and leads.find({})[1] == 3


def test_continue_after_steps_and_from_the_page(site, monkeypatch):
    steps = "type Search = {what}\nchoose City = {place}\nclick Find"
    r = run(site, steps, "cakes", "Madurai", details=True, most=1)
    monkeypatch.setattr(web.jobs, "submit_task", lambda label, fn, **kw: fn(lambda *_: None))
    monkeypatch.setattr(scraper, "browser_page", (lambda real: lambda show=False: real(False))(scraper.browser_page))
    c = TestClient(web.app)
    assert f"/sites/runs/{r['id']}/continue" in c.get("/sites").text
    page = c.post(f"/sites/runs/{r['id']}/continue").text
    assert f"/sites/runs/{r['id']}/continue" not in page and leads.find({})[1] == 2
    assert "nothing left" in c.post(f"/sites/runs/{r['id']}/continue").text


def test_labelled_pages_need_no_claude_and_sources_merge(site, monkeypatch):
    monkeypatch.setattr(llm, "_cached_parse", lambda *a, **k: pytest.fail("Claude wasn't needed"))
    leads.import_csv("Name,Phone,Email\nSilk Zero,9840020000,a@b.in\n", "jd.csv")
    r = run(site + "/labelled")
    assert (r["found"], r["new"]) == (3, 2)
    lead = leads.get("csv:9840020000")[0]
    assert lead["city"] == "Madurai" and lead["rating"] == 4.5 and lead["email"] == "a@b.in" and lead["score"] == 100
    assert {s["source"] for s in leads.sources(lead["id"])} == {"csv", "127.0.0.1"}


@pytest.mark.parametrize("path, why", [("/captcha", "human check"), ("/no", "403"),
                                       ("/moved", "different website, localhost"), ("/parked", "for sale")])
def test_stops_when_the_site_says_no(site, path, why):
    r = run(site + path)
    assert r["status"] == "stopped" and why in r["error"] and r["found"] == 0


def test_robots_txt_doesnt_block_but_its_wait_counts(site):
    r = run(site + "/to-private", "click Members")       # opens in a new tab on the site; listed in robots.txt
    assert r["status"] == "done" and any(p == "/private" for p, _ in Site.seen)
    assert scraper.Gate().delay(site) == 1.5 and scraper.Gate().delay("http://127.0.0.1:1/") == 0


def test_shops_on_their_own_subdomain_are_the_same_site():
    assert scraper.same_site("star-mobiles.wheree.com", "wheree.com") and scraper.same_site("a.in", "a.in")
    assert not scraper.same_site("notwheree.com", "wheree.com")


def test_missing_button_is_named(site):
    r = run(site, "click Go now")
    assert r["status"] == "failed" and "Go now" in r["error"]


def test_steps_and_addresses_are_checked():
    with pytest.raises(ValueError, match="Step 2"):
        scraper.parse_steps("wait 1\nhover Menu")
    assert scraper.parse_steps('type css:input[name="q"] = {what}') == [("type", 'css:input[name="q"]', "{what}")]
    with pytest.raises(ValueError):
        scraper.save_site("x", "file:///C:/secret")


def test_paste_a_link_on_the_leads_page(site, monkeypatch):
    shown = []
    real = scraper.browser_page
    monkeypatch.setattr(scraper, "browser_page", lambda show=False: (shown.append(show), real(False))[1])
    monkeypatch.setattr(web.jobs, "submit_task", lambda label, fn, **kw: fn(lambda *_: None))
    c = TestClient(web.app)
    page = c.post("/leads/link", data={"url": site + "/list?q=a&city=b", "max_leads": "50", "max_minutes": "5", "details": "1", "show": "1"}).text
    found = c.get("/leads/db?website_kind=any").text
    assert shown == [True] and "Kavi Cakes" in found and "98400 10003" in found
    assert "/list?q=a" in page and "No sites yet" in c.get("/sites").text       # a pasted link isn't a saved site
    c.post("/leads/link", data={"url": site + "/labelled"})
    assert shown == [True, False]


def test_stop_keeps_what_was_read(site):
    run_id = scraper.create_run(scraper.save_site("t", site + "/list?q=a&city=b", details=True), "", "")
    job = jobs.submit_task("t", lambda log: scraper.run_site(
        run_id, lambda line: (log(line), "opened 1" in line and jobs.stop(job.id))))
    while job.status in ("queued", "running"):
        time.sleep(0.1)
    r = scraper.get_run(run_id)
    assert job.status == r["status"] == "stopped" and "You stopped it" in r["error"]
    assert leads.find({})[1] == 1 and not any("page=2" in p for p, _ in Site.seen)      # the one whose number was read; page 2 never opened


def test_websites_page(site, monkeypatch):
    monkeypatch.setattr(web.jobs, "submit_task", lambda label, fn, **kw: fn(lambda *_: None))
    c = TestClient(web.app)
    assert "No sites yet" in c.get("/sites").text
    assert "terms" in c.post("/sites", data={"url": site}).text and not scraper.list_sites()
    c.post("/sites", data={"url": site + "/labelled?q={what}", "name": "Silk list", "terms_ok": "1"})
    sid = scraper.list_sites()[0]["id"]
    assert "needs what" in c.post(f"/sites/{sid}/run", data={}).text
    page = c.post(f"/sites/{sid}/run", data={"what": "silk", "max_leads": "50"}).text
    assert "Silk list" in page and "Done" in page
    assert "Silk 1" in c.get("/leads?source=127.0.0.1").text
    assert "1 Main Rd" in c.get("/leads/web:9840020001").text
    c.post(f"/sites/{sid}/delete")
    assert not scraper.list_sites() and leads.find({})[1] == 3
