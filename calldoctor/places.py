"""Google Places API (New): the only Google service Call Doctor calls.

Design note: one endpoint, Text Search. A search for "saree shops in T. Nagar"
returns up to 20 businesses per request and at most 3 pages (60 results).
To cover a whole town, `grid` cuts the town's map box into small squares and
the same search runs once per square (with a location restriction), so a
busy town still gives every shop, not only the first 60.

Google bills per request, at the price of the costliest field asked for.
Reviews make every search an "Enterprise + Atmosphere" request; finding a
town's map box uses one cheaper "Pro" request. Usage is counted in the
database (leads.py) so the dashboard can stop before a monthly limit.

The key is read from the environment or the project's .env file
(GOOGLE_PLACES_API_KEY), which git ignores. It is never shown or logged.
Plain urllib does the requests; certifi supplies the certificates, because
Python on Windows doesn't always find the system's.
"""
from __future__ import annotations

import json
import math
import os
import ssl
import urllib.error
import urllib.request
from pathlib import Path

import certifi

ENDPOINT = "https://places.googleapis.com/v1/places:searchText"
ROOT = Path(__file__).resolve().parent.parent
PAGE_SIZE = 20
MAX_PAGES = 3            # Google stops at 60 results per search

# everything Call Doctor keeps about a business (see leads.parse_place)
SEARCH_FIELDS = ",".join("places." + f for f in [
    "id", "displayName", "primaryType", "primaryTypeDisplayName", "types", "formattedAddress",
    "addressComponents", "location", "nationalPhoneNumber", "internationalPhoneNumber",
    "websiteUri", "googleMapsUri", "rating", "userRatingCount", "priceLevel",
    "regularOpeningHours", "businessStatus", "reviews",
]) + ",nextPageToken"
LOCATE_FIELDS = "places.id,places.displayName,places.formattedAddress,places.location,places.viewport"

SKU_SEARCH = "search"    # Text Search Enterprise + Atmosphere (has reviews)
SKU_LOCATE = "locate"    # Text Search Pro (map box of a town or area)


class PlacesError(RuntimeError):
    """Google refused or couldn't be reached; the message is safe to show (never has the key)."""


def open_url(req: urllib.request.Request, timeout: float):
    return urllib.request.urlopen(req, timeout=timeout, context=ssl.create_default_context(cafile=certifi.where()))


def setting(name: str, default: str = "") -> str:
    """An environment variable, else a KEY=value line in the project's .env file."""
    if v := os.environ.get(name, "").strip():
        return v
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            k, sep, v = line.partition("=")
            if sep and k.strip() == name:
                return v.strip().strip("'\"")
    return default


def has_key() -> bool:
    return bool(setting("GOOGLE_PLACES_API_KEY"))


def _post(body: dict, fields: str) -> dict:
    key = setting("GOOGLE_PLACES_API_KEY")
    if not key:
        raise PlacesError("No Google Places API key yet: add GOOGLE_PLACES_API_KEY=... to the .env file "
                          "in the call_doctor folder, then restart the dashboard.")
    req = urllib.request.Request(ENDPOINT, data=json.dumps(body).encode(), method="POST", headers={
        "Content-Type": "application/json", "X-Goog-Api-Key": key, "X-Goog-FieldMask": fields})
    try:
        with open_url(req, 30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read())["error"]["message"]
        except Exception:
            msg = f"HTTP {e.code}"
        raise PlacesError(f"Google refused the search: {msg}") from None
    except urllib.error.URLError as e:
        raise PlacesError(f"Couldn't reach Google: {e.reason}") from None


def locate(where: str) -> dict | None:
    """The map box of a town or area ("Adyar, Chennai"): {name, address, viewport}. One Pro request."""
    out = _post({"textQuery": where, "pageSize": 1, "regionCode": "IN", "languageCode": "en"}, LOCATE_FIELDS)
    p = (out.get("places") or [None])[0]
    if not p or "viewport" not in p:
        return None
    return {"name": p.get("displayName", {}).get("text", where), "address": p.get("formattedAddress", ""),
            "viewport": p["viewport"]}


def search_page(text: str, rect: dict | None = None, page_token: str | None = None) -> tuple[list[dict], str | None]:
    """One page (up to 20 businesses) of a Text Search; rect limits it to a map square."""
    body = {"textQuery": text, "pageSize": PAGE_SIZE, "regionCode": "IN", "languageCode": "en"}
    if rect:
        body["locationRestriction"] = {"rectangle": rect}
    if page_token:
        body["pageToken"] = page_token
    out = _post(body, SEARCH_FIELDS)
    return out.get("places", []), out.get("nextPageToken")


# ---------------------------------------------------------------- map squares

def size_km(vp: dict) -> tuple[float, float]:
    lo, hi = vp["low"], vp["high"]
    mid = math.radians((lo["latitude"] + hi["latitude"]) / 2)
    return ((hi["longitude"] - lo["longitude"]) * 111.32 * math.cos(mid),
            (hi["latitude"] - lo["latitude"]) * 110.57)


def grid(vp: dict, cell_km: float) -> list[dict]:
    """Cut a map box into squares of about cell_km on each side."""
    w, h = size_km(vp)
    nx, ny = max(1, math.ceil(w / cell_km)), max(1, math.ceil(h / cell_km))
    lo, hi = vp["low"], vp["high"]
    dlat = (hi["latitude"] - lo["latitude"]) / ny
    dlng = (hi["longitude"] - lo["longitude"]) / nx
    return [{"low": {"latitude": lo["latitude"] + j * dlat, "longitude": lo["longitude"] + i * dlng},
             "high": {"latitude": lo["latitude"] + (j + 1) * dlat, "longitude": lo["longitude"] + (i + 1) * dlng}}
            for j in range(ny) for i in range(nx)]


def split(rect: dict) -> list[dict]:
    """A square that hit Google's 60-result cap, cut in four."""
    return grid(rect, max(size_km(rect)) / 2 + 1e-9)


def plan_grid(vp: dict, cell_km: float = 2.0, max_cells: int = 120) -> tuple[float, int]:
    """Square size and count for a sweep: 2 km squares, bigger if the area would need too many."""
    while len(grid(vp, cell_km)) > max_cells:
        cell_km = round(cell_km * 1.25, 2)
    return cell_km, len(grid(vp, cell_km))
