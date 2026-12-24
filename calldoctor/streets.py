"""The street in an Indian address: "No.26 B, First Floor, E Jones Rd, Chennai" -> "E Jones Road"."""
from __future__ import annotations

import re
from difflib import SequenceMatcher

FULL = {"st": "Street", "str": "Street", "rd": "Road", "ave": "Avenue", "hwy": "Highway", "ln": "Lane", "bazar": "Bazaar"}
WORD = re.compile(r"\b(street|st|str|road|rd|salai|lane|ln|avenue|ave|highway|hwy|expressway|bypass|theru|veedhi|veethi|"
                  r"bazaar|bazar|nh[ -]?\d+|ecr|omr)\b\.?", re.I)
BESIDE = re.compile(r"\W*(near|nr|opp|opposite|behind|next to|beside|above|adjacent)\b", re.I)
DOOR = re.compile(r"(?!nh-?\d)[a-z]{0,3}[-/.:#]{0,2}\d[\w/&.:()\-]*$|\W+$|(door|shop|plot|flat|old|new|d|no|nos|number|building)[.:]*$|[a-z]$", re.I)
ORDINAL = re.compile(r"\d+(st|nd|rd|th)$", re.I)
PLAIN = {"main road", "road", "street", "service road", "cross street", "cross road", "nh service road", "bypass", "bypass road", "highway"}


def _clean(part: str) -> str:
    """One piece of an address -> the street name in it, or ""."""
    hits = [m for m in WORD.finditer(part) if not (m[1].lower() == "st" and not re.search(r"\w", part[:m.start()]))]   # St Mary's
    if not hits or BESIDE.match(part):
        return ""
    words = re.sub(r"\s*-\s+|\s+-\s*", " - ", part[:hits[-1].end()]).split()
    last = max((i for i, w in enumerate(words) if re.search(r"\d/\d", w)), default=-1)
    words = words[last + 1:]                        # "Fund Complex 5/35 Junction Main Road"
    if len(words) > 2 and words[0].isdigit() and words[1].lower() in ("st", "nd", "rd", "th"):
        words[:2] = [words[0] + words[1].lower()]   # "5 Th Street"
    while len(words) > 1 and DOOR.match(words[0]) and not ORDINAL.match(words[0]) and words[1].lower() not in ("feet", "ft"):
        # a single letter is a door ("26 B") only after a number; otherwise it's an initial ("E Jones Rd")
        if re.fullmatch(r"[A-Za-z]", words[0]) and not (len(words) > 2 and DOOR.match(words[1]) and not re.fullmatch(r"[A-Za-z]", words[1])):
            break
        if words[0].lower().strip(".:") in ("old", "new") and not re.search(r"\d", words[1]) and words[1].lower().strip(".:") != "no":
            break                                   # "Old Mahabalipuram Road"
        words.pop(0)
    out = []
    for w in words:
        bare = w.strip(".").lower()
        shout = part.isupper() and len(bare) > 3 and w.isalpha()          # not initials: "TTK Road"
        out.append(FULL.get(bare) or (w if re.search(r"[A-Z]", w) and not shout else w if ORDINAL.match(w) else w.capitalize()))
    name = " ".join(out).strip(" -.:&")
    return "" if name.lower() in FULL or name in FULL.values() else name


def street_of(address: str) -> str:
    found = [s for p in re.split(r"[,;]", address or "") if (s := _clean(p.strip()))]
    return next((s for s in found if s.lower() not in PLAIN), found[0] if found else "")


def spelled_out(text: str) -> str:
    """What someone types in the filter, written the way streets are kept: "usman rd" -> "usman road"."""
    return " ".join(FULL.get(w.strip(".").lower(), w) for w in text.split())


def same(a: str, b: str) -> bool:
    """The same street, allowing for spelling: Nethaji Road and Netaji Rd."""
    def key(s):
        s = WORD.sub(" ", s.lower())
        return "".join(w for w in re.findall(r"\w+", s) if w not in ("n", "s", "e", "w", "north", "south", "east", "west", "main", "old", "new"))
    a, b = key(a), key(b)
    if not a or not b:
        return False
    return a == b or (min(len(a), len(b)) >= 5 and SequenceMatcher(None, a, b).ratio() >= 0.8)
