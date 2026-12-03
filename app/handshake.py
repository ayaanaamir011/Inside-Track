"""Read Handshake's saved-search alert emails ("New matches for your saved search").

Each job in the email is one link wrapping three lines:

    Wipro
    TRAINEE L1 (222568)
    $41.6–52K/mo • Internship • Plano, TX (Onsite)

i.e. company, title, then pay (optional) • job type • location. The link goes
through Handshake's click tracker, whose token is just compressed text holding
the real address (https://<school>.joinhandshake.com/job-search/<id>), so the
app reads that address without visiting the tracker or Handshake. Handshake
makes you sign in, so the bot never opens these links either: it looks for the
job on the company's own board (see jobboards.py) or hands it back to you.

Other emails from the same address (recruiter messages, notices) are not job
alerts and are ignored.
"""
import base64
import re
import zlib
from typing import List, Optional
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

from . import newsletter

SENDER = "handshake@notifications.joinhandshake.com"
ALERT_MARK = "new matches for your saved search"
INTERNSHIP_RE = re.compile(r"\bintern(ship)?s?\b|\bco-?op\b", re.I)
WORKPLACE_RE = re.compile(r"\s*\((onsite|on-site|remote|hybrid)\)\s*$", re.I)


def is_alert(html: Optional[str]) -> bool:
    return bool(html) and ALERT_MARK in " ".join(BeautifulSoup(html, "html.parser").get_text(" ").split()).lower()


def job_link(href: str) -> str:
    """The Handshake job address behind a click-tracking link (or the link itself)."""
    try:
        p = urlsplit(href)
    except ValueError:
        return href
    host = (p.hostname or "").lower()
    if host.endswith("joinhandshake.com") and p.path.startswith("/c/"):
        token = p.path[3:].split("/")[0]
        try:
            text = zlib.decompress(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))).decode("utf-8")
            target = parse_qs(text).get("l", [None])[0]
        except Exception:
            target = None
        if target and newsletter.is_public_url(target):
            return newsletter.clean_url(target)
    return newsletter.clean_url(href) if newsletter.is_public_url(href) else href


def _meta(line: str) -> dict:
    """'$41.6–52K/mo • Internship • Plano, TX (Onsite)' -> pay, job type, location, workplace."""
    parts = [p.strip() for p in line.split("•") if p.strip()]
    out = {"pay": None, "job_type": None, "location": None, "workplace": None}
    if not parts:
        return out
    loc = parts[-1]
    m = WORKPLACE_RE.search(loc)
    if m:
        out["workplace"] = m.group(1).title()
        loc = loc[:m.start()].strip()
    out["location"] = loc or None
    for p in parts[:-1]:
        if "$" in p and out["pay"] is None:
            out["pay"] = p
        elif out["job_type"] is None:
            out["job_type"] = p
    return out


def parse_alert(html: str) -> List[dict]:
    """Every job in a Handshake alert: {title, company, location, url, job_type, pay, region, section}."""
    if not is_alert(html):
        return []
    soup = BeautifulSoup(html, "html.parser")
    out, seen = [], set()
    for a in soup.find_all("a"):
        pieces = [" ".join(s.split()) for s in a.stripped_strings]
        if len(pieces) < 3 or "•" not in pieces[-1]:
            continue
        url = job_link(a.get("href") or "")
        if not url or url in seen:
            continue
        seen.add(url)
        meta = _meta(pieces[-1])
        out.append({
            "company": pieces[0], "title": " ".join(pieces[1:-1]), "url": url,
            "location": meta["location"], "job_type": meta["job_type"], "pay": meta["pay"],
            "region": newsletter.infer_region(meta["location"]), "section": None,
        })
    return out


def not_an_internship(listing: dict) -> Optional[str]:
    """Why a listing is skipped for not being an internship, or None."""
    kind = listing.get("job_type")
    if kind and not INTERNSHIP_RE.search(kind) and not INTERNSHIP_RE.search(listing.get("title") or ""):
        return "%s, not an internship" % kind
    return None
