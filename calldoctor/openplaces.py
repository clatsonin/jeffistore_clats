"""Tamil Nadu shops without a website, from Overture Maps: a free business list published for anyone to download and
use (overturemaps.org; licences CDLA-Permissive-2.0 and Apache-2.0, credit shown on the Lead DB page).

The first search reads the list once (a few minutes) and keeps the usable shops in data/overture/. After that, adding
leads takes seconds. "No website" means neither the shop's entry nor another entry with the same number lists one.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Iterable

from . import jobs, leads, places

DIR = Path(__file__).resolve().parent.parent / "data" / "overture"
BUCKET = "overturemaps-us-west-2"
KEEP_DAYS = 45            # Overture publishes a new list about once a month
MAX_PER_GROUP = 1000
MIN_CONFIDENCE = 0.6      # Overture's own estimate that the place exists

# The team's categories (leads.GROUPS) -> Overture's shop types. Shops filed only as "shopping" are sorted by name.
CATEGORIES = {
    "Electronics & mobiles": "electronics_store mobile_phone_store computer_store appliance_store camera_and_photography_store "
                             "electronic_equipment_supplier",
    "Beauty & salons": "beauty_salon hair_salon spa barber makeup_artist beauty_supply_store skin_care_and_makeup nail_salon "
                       "massage_therapy tattoo_and_piercing cosmetic_and_beauty_supply_store",
    "Clothing & textiles": "clothing_store womens_clothing_store mens_clothing_store childrens_clothing_store fashion_boutique "
                           "fashion_and_apparel_store fabric_store sewing_and_alterations clothing_company",
    "Jewellery": "jewelry_store watch_store",
    "Footwear & bags": "shoe_store luggage_store leather_goods_store",
    "Bakery & sweets": "bakery dessert_shop ice_cream_shop candy_store chocolatier cake_shop",
    "Restaurants & cafes": "restaurant indian_restaurant south_indian_restaurant vegetarian_restaurant cafe coffee_shop "
                           "fast_food_restaurant chinese_restaurant asian_restaurant chicken_restaurant caterer tea_room "
                           "smoothie_juice_bar",
    "Grocery & supermarkets": "grocery_store organic_grocery_store supermarket convenience_store produce_store butcher_shop "
                              "specialty_foods_store",
    "Medical & pharmacy": "pharmacy medical_supply_store eyewear_store",
    "Furniture & home": "furniture_store home_goods_store home_improvement_store lighting_store mattress_store kitchen_supply_store",
    "Hardware & building": "hardware_store building_supply_store paint_store tile_store",
    "Vehicles & spares": "auto_parts_store tire_dealer_and_repair motorcycle_repair automotive_repair bike_store car_wash",
    "Gifts, books & stationery": "flowers_and_gifts_store gift_shop bookstore toy_store arts_crafts_and_hobby_store "
                                 "stationery_store printing_service",
    "Fitness & sports": "gym yoga_studio sporting_goods_store fitness_trainer",
}
GROUP_OF = {c: g for g, cats in CATEGORIES.items() for c in cats.split()}
GENERIC = {"shopping", "store", "retail"}

# Big chains: head office decides about their website, not the shop
CHAINS = ("sathya", "green trends", "naturals", "essensuals", "poorvika", "adyar ananda", "chai kings", "sangeetha",
          "vasanth", "reliance", "croma", "apollo", "medplus", "big bazaar", "dmart", "more supermarket", "nilgiris",
          "spencer", "kfc", "mcdonald", "domino", "pizza hut", "cafe coffee day", "bata", "titan", "tanishq", "tvs",
          "hero ", "honda", "yamaha", "bajaj", "suzuki", "hyundai", "tata ", "mahindra", "royal enfield", "samsung",
          "vivo", "oppo", "xiaomi", "mi home", "apple", "airtel", "jio", "vodafone", "lenskart", "kalyan", "malabar gold",
          "joyalukkas", "grt", "saravana stores", "pothys", "chennai silks", "rmkv", "max fashion", "trends", "slam ",
          "gold's gym", "decathlon", "godrej", "asian paints", "mrf", "ceat", "bosch", "univercell", "ramraj", "raymond",
          "cheap and best", "aavin", "kpn", "the french loaf", "a2b", "netmeds", "castrol service", "amul", "mi store", "realme store", "studieo 7", "first cry", "firstcry", "woodland")

QUERY = """
SELECT id, names."primary" AS name, confidence, websites, socials, emails, phones, brand.names."primary" AS brand,
       addresses[1].freeform AS street, addresses[1].locality AS city, addresses[1].postcode AS postcode,
       addresses[1].region AS region, operating_status AS status, taxonomy."primary" AS category
FROM read_parquet('{src}', hive_partitioning=1)
WHERE bbox.xmin BETWEEN 76.2 AND 80.4 AND bbox.ymin BETWEEN 8.0 AND 13.6 AND len(phones) > 0
"""


# ---------------------------------------------------------------- choosing usable shops

def mobile(phones: Iterable[str]) -> str:
    """The first Indian mobile number as "98401 23456", or ""."""
    for p in phones or []:
        d = re.sub(r"\D", "", p or "")
        if m := re.fullmatch(r"(?:91|0)?([6-9]\d{9})", d):
            return f"{m[1][:5]} {m[1][5:]}"
    return ""


def pincode(row: dict) -> str:
    """The Tamil Nadu pincode (60-64) in the postcode or the street, or ""."""
    for text in (row.get("postcode"), row.get("street")):
        if m := re.search(r"(?<!\d)(6[0-4]\d)\s?(\d{3})(?!\d)", text or ""):
            return m[1] + m[2]
    return ""


def in_tamil_nadu(row: dict, pin: str) -> bool:
    region, city = (row.get("region") or "").upper(), (row.get("city") or "").lower()
    if region not in ("", "IN-TN", "TN", "TAMIL NADU"):
        return False
    if re.search(r"puducherry|pondicherry|karaikal", f"{city} {(row.get('street') or '').lower()}"):
        return False                         # a separate territory inside Tamil Nadu, with the same pincode range
    if re.fullmatch(r"6050\d\d|6096\d\d", pin) and region == "":
        return False
    return bool(pin or region)


def _parts(street: str, city: str) -> list[str]:
    """Pieces of the address that could be an area: "5, 6th Main Rd, Velachery, Chennai" -> ["Velachery"]."""
    out = []
    for p in re.split(r"[,;\n]", street or ""):
        p = re.sub(r"[-\s.]*\b\d{3}\s?\d{3}\b\.?", "", p).strip(" .-:()")
        if not 4 <= len(p) <= 28 or re.search(r"\d", p) or not re.fullmatch(r"[A-Za-z .'-]+", p):
            continue
        if re.search(r"\b(roa?d|rd|st|street|salai|lane|cross|floor|opp|opposite|near|next|behind|building|complex|bus|"
                     r"stand|hospital|bank|temple|theatre|school|college|station|shop|plot|main|india|tamil ?nadu|"
                     r"district|dist|tk|taluk|post|po|via|towers?|plaza|mall|bazaa?r|no|door|signal|hotel|petrol|"
                     r"bunk|flats?|apartments?|corner|beside|above|below|opp\w*|market)\b", p, re.I):
            continue
        if p.lower() not in ((city or "").lower(), "anna", "besant"):      # "Anna Nagar" cut short in the source
            out.append(p.title() if p.isupper() or p.islower() else p)
    return out


def pick(rows: Iterable[dict]) -> list[dict]:
    """The shops worth calling: in Tamil Nadu, a mobile number, no website anywhere, open, not a chain."""
    has_site, numbers, names, maybe = set(), Counter(), Counter(), []
    for r in rows:                           # one pass over everything, keeping only the possible ones in memory
        r["phone"] = mobile(r.get("phones"))
        if r["phone"]:
            numbers[r["phone"]] += 1
            if r.get("websites"):
                has_site.add(r["phone"])
        names[(r.get("name") or "").lower()] += 1
        if r["phone"] and not r.get("websites") and (r.get("confidence") or 0) >= MIN_CONFIDENCE:
            maybe.append(r)
    kept, by_city, by_pin = {}, defaultdict(Counter), defaultdict(Counter)
    for r in maybe:
        name = " ".join((r.get("name") or "").split())
        pin, low = pincode(r), name.lower() + " "
        if (not name or r["phone"] in has_site or not in_tamil_nadu(r, pin)
                or r.get("brand") or "closed" in (r.get("status") or "")
                or numbers[r["phone"]] > 2 or names[name.lower()] >= 8
                or any(re.search(r"\b" + re.escape(c), low) for c in CHAINS)):
            continue
        cat = r.get("category") or ""
        group = GROUP_OF.get(cat) or (leads.group_of("", name) if cat in GENERIC else "")
        if group not in CATEGORIES:
            continue
        city = (r.get("city") or "").strip()
        parts = _parts(r.get("street") or "", city)
        for p in set(parts):
            by_city[city][p] += 1
            by_pin[pin][p] += 1
        social = next(iter(r.get("socials") or []), "")
        old = kept.get(r["phone"])
        if old is None or r["confidence"] > old["confidence"]:
            kept[r["phone"]] = {
                "name": name, "group": group, "category": cat.replace("_", " ").capitalize() if cat not in GENERIC else "Shop",
                "address": ", ".join(x for x in ((r.get("street") or "").strip(" ,"), city, pin) if x),
                "city": city, "state": "Tamil Nadu", "pincode": pin, "phone": r["phone"], "website": social,
                "email": next(iter(r.get("emails") or []), ""), "confidence": round(float(r["confidence"]), 2), "parts": parts}
    for s in kept.values():        # an area many addresses in the city name; else the one usual for the pincode
        known = [p for p in s.pop("parts") if by_city[s["city"]][p] >= 3]
        usual = by_pin[s["pincode"]].most_common(1) if s["pincode"] else []
        s["area"] = (max(known, key=lambda p: by_city[s["city"]][p]) if known
                     else usual[0][0] if usual and usual[0][1] >= 3 else "")
    return sorted(kept.values(), key=lambda s: -s["confidence"])


# ---------------------------------------------------------------- reading the list (in its own program, so Stop works)

def latest_release() -> str:
    req = urllib.request.Request(f"https://{BUCKET}.s3.amazonaws.com/?list-type=2&prefix=release/&delimiter=/")
    with places.open_url(req, 30) as r:
        found = re.findall(r"<Prefix>release/(\d{4}-\d\d-\d\d\.\d+)/</Prefix>", r.read().decode("utf-8"))
    if not found:
        raise RuntimeError("Couldn't find the current Overture Maps list.")
    return max(found)


def build(src: str, out: Path) -> int:
    """Read the published list and save the usable shops. Returns how many."""
    import duckdb

    con = duckdb.connect()
    out.parent.mkdir(parents=True, exist_ok=True)
    con.execute(f"SET memory_limit='500MB'; SET threads=3; SET preserve_insertion_order=false; "
                f"SET temp_directory='{(out.parent / 'tmp').as_posix()}'")
    if src.startswith("s3://"):
        con.execute("INSTALL httpfs; LOAD httpfs; SET s3_region='us-west-2'")
    cur = con.execute(QUERY.format(src=src))
    cols = [d[0] for d in cur.description]

    def rows():
        while chunk := cur.fetchmany(5000):
            yield from (dict(zip(cols, v)) for v in chunk)

    shops = pick(rows())
    part = out.with_suffix(".part")
    part.write_text("\n".join(json.dumps(s, ensure_ascii=False) for s in shops), encoding="utf-8")
    part.replace(out)
    return len(shops)


def saved() -> Path | None:
    """The shops kept from the last read, unless they're too old."""
    files = sorted(DIR.glob("tamil_nadu_*.jsonl"))
    if not files:
        return None
    age = datetime.now(timezone.utc) - datetime.fromtimestamp(files[-1].stat().st_mtime, timezone.utc)
    return files[-1] if age < timedelta(days=KEEP_DAYS) else None


def shops(log: Callable[[str], None] = print) -> tuple[list[dict], str]:
    """Every usable shop, reading the published list first when there's no recent copy. Also the list's date."""
    path = saved()
    if path is None:
        release = latest_release()
        path = DIR / f"tamil_nadu_{release}.jsonl"
        log(f"Reading the Overture Maps list of {release[:10]} (once, about 4 minutes)")
        p = subprocess.Popen([sys.executable, "-m", "calldoctor.openplaces",
                              f"s3://{BUCKET}/release/{release}/theme=places/type=place/*", str(path)],
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                             errors="replace", cwd=Path(__file__).resolve().parent.parent)
        with p, jobs.waiting_for(p):
            try:
                said, _ = p.communicate(timeout=1800)
            except BaseException:
                p.kill()
                raise
        if p.returncode != 0 or not path.exists():
            raise RuntimeError(f"Couldn't read the Overture Maps list: {said.strip()[-300:]}")
    # split on \n only: splitlines() also breaks on characters that can sit inside a name
    return [json.loads(x) for x in path.read_text(encoding="utf-8").split("\n") if x], path.stem.rpartition("_")[2][:10]


# ---------------------------------------------------------------- adding leads

def fill_sure() -> None:
    """Give the leads from this list its score for how sure it is that the shop exists."""
    path = saved()
    with leads.connect() as con:
        ids = {r["d10"]: r["id"] for r in con.execute("SELECT id, d10 FROM leads WHERE sure IS NULL AND id IN "
                                                      "(SELECT lead_id FROM lead_sources WHERE source = 'overture')")}
        if path and ids:
            con.executemany("UPDATE leads SET sure = ? WHERE id = ?", [
                (round(s["confidence"] * 100), ids[d]) for s in map(json.loads, path.read_text(encoding="utf-8").split("\n"))
                if (d := leads.digits(s["phone"])) in ids])


def collect(groups: list[str], per: int, log: Callable[[str], None] = print, city: str = "") -> dict[str, int]:
    """Add up to `per` new shops for each category to the leads, the surest ones first. Returns how many were added."""
    everything, date = shops(log)
    want = city.strip().lower()
    added = {}
    for g in groups:
        jobs.check()
        n = 0
        with leads.connect() as con:
            phones = leads.phone_index(con)
            for s in everything:
                if n >= per:
                    break
                if (s["group"] != g or leads.digits(s["phone"]) in phones
                        or (want and want not in (s["city"].lower(), s["area"].lower()))):
                    continue
                data = {k: v for k, v in s.items() if v and k not in ("group", "confidence")}
                n += leads.add_business(con, phones, data, "overture", f"Overture Maps, {date}") == "added"
        fill_sure()
        added[g] = n
        log(f"{g}: {n} new")
    log(f"{sum(added.values())} new shops with a mobile number and no website")
    return added


if __name__ == "__main__":
    print(build(sys.argv[1], Path(sys.argv[2])), "shops")
