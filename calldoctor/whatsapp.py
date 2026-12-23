"""Does WhatsApp's public chat page show a photo or business name for a number?

A photo or name means the number is on WhatsApp. Nothing shown proves nothing: many people have no photo or
hide it, so those leads are marked to be asked on the call. Read signed out, one number per press of the
button; WhatsApp doesn't allow collecting people's details in bulk, so there's no "check all".
"""
from __future__ import annotations

import html
import re
import threading
import time
import urllib.error
import urllib.request

from .scraper import USER_AGENT

PAGE = "https://api.whatsapp.com/send/?phone=91{}&type=phone_number&app_absent=0"
GAP = 3                  # seconds between two checks, however fast the button is pressed
_one = threading.Lock()
_last = 0.0


def read(page: str) -> tuple[bool, str]:
    """(shows a photo or name, the name) from the page's HTML. Raises ValueError if it isn't the page we know."""
    og = {k: html.unescape(v) for k, v in re.findall(r'<meta property="og:(\w+)" content="([^"]*)"', page)}
    name = "" if og.get("title") in (None, "Share on WhatsApp") else og["title"].strip()
    if og.get("image", "").startswith("https://pps.whatsapp.net/"):
        return True, name
    if "Chat on WhatsApp with" in page:          # what it says when it shows only the number
        return False, ""
    if name and og.get("site_name") == "WhatsApp.com":
        return True, name                        # a business without a photo
    raise ValueError("WhatsApp's page looked different than expected, so nothing was marked. Open the chat and check by hand.")


def check(d10: str) -> tuple[bool, str]:
    """Open the chat page for a 10-digit Indian mobile and read it. Raises ValueError with a reason to show."""
    global _last
    if not re.fullmatch(r"[6-9]\d{9}", d10):
        raise ValueError("Only mobile numbers can be checked.")
    with _one:
        time.sleep(max(0, min(GAP, _last + GAP - time.monotonic())) if _last else 0)
        try:
            req = urllib.request.Request(PAGE.format(d10), headers={"User-Agent": USER_AGENT, "Accept-Language": "en"})
            with urllib.request.urlopen(req, timeout=20) as r:
                page = r.read(2_000_000).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise ValueError(f"WhatsApp refused the check (error {e.code}). Wait a while before trying again.") from None
        except OSError:
            raise ValueError("Couldn't reach WhatsApp. Check the internet connection.") from None
        finally:
            _last = time.monotonic()
    return read(page)
