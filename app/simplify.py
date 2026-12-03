"""Simplify's public internship list (github.com/SimplifyJobs/Summer2027-Internships).

Simplify and Pitt CSC keep a list of open internships on GitHub, updated
several times a day: company, title, locations, a direct application link,
category (Software, AI/ML/Data, Product, Quant, Hardware), terms and which
degree levels it is for. It is public and needs no account.

Every few hours (while the app is running) the app downloads the list, but
only when it changed, and takes the postings it hasn't seen before: on the
very first run only those posted in the last week, so it doesn't start with
thousands. Each batch is recorded like a newsletter email on the Sources tab,
every posting with what was decided and why. Postings that suit you go
through your usual filters, the defense-contractor switch, the contact check
and the duplicate check, then to the bot, up to a daily limit.

Postings on sites that need an account (Workday and the like) are listed but
not added unless you choose so (setting), because the bot can't do them and
they would fill Needs attention; "Apply anyway" adds any of them.
"""
import json
import re
import ssl
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

from . import applier, db, inbox, jobboards, newsletter, routing

LIST_URL = ("https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/"
            ".github/scripts/listings.json")
PAGE_URL = "https://github.com/SimplifyJobs/Summer2027-Internships"
SYNC_HOURS = 6
FIRST_RUN_DAYS = 7          # the first read only takes postings from the last week
MAX_AGE_DAYS = 14           # never treat an older posting as new
TIMEOUT = 60
DEFAULTS = {"enabled": True, "daily_limit": 30, "account_sites": False}

_US_SHORT = {"nyc", "sf", "la", "dc", "united states", "usa", "us", "remote in usa", "remote in us",
             "remote in united states"}


_lock = threading.Lock()     # one sync at a time (background loop and "Check now")


class SimplifyError(Exception):
    """A problem the user can act on. The message is shown in the app."""


# ---------- settings and state ----------

def settings() -> dict:
    s = dict(DEFAULTS)
    s.update(db.get_setting("simplify") or {})
    return s


def save_settings(enabled: bool, daily_limit: int, account_sites: bool) -> dict:
    if not 1 <= int(daily_limit) <= 200:
        raise SimplifyError("The daily limit must be between 1 and 200.")
    db.set_setting("simplify", {"enabled": bool(enabled), "daily_limit": int(daily_limit),
                                "account_sites": bool(account_sites)})
    return state()


def todo() -> Optional[str]:
    """What still has to be set up before the list is read; None when ready."""
    if not inbox.filters()["regions"]:
        return "Choose USA and/or Canada under “What to apply to” and save."
    if not routing.connections_loaded():
        return "Import your LinkedIn connections first, so the app can tell where you have contacts."
    if db.latest_resume() is None or not (db.get_setting("profile") or {}).get("email"):
        return "Upload your resume and fill in your details on Resume & profile."
    return None


def state() -> dict:
    return {"settings": settings(), "status": db.get_setting("simplify_state") or {}, "todo": todo(),
            "page": PAGE_URL, "sync_hours": SYNC_HOURS}


# ---------- downloading ----------

def download(etag: Optional[str] = None) -> Tuple[Optional[list], Optional[str]]:
    """(the list, its ETag), or (None, etag) when it hasn't changed since `etag`."""
    headers = {"User-Agent": jobboards.USER_AGENT, "Accept": "application/json"}
    if etag:
        headers["If-None-Match"] = etag
    req = urllib.request.Request(LIST_URL, headers=headers)
    ctx = ssl.create_default_context(cafile=jobboards._CAFILE)
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data if isinstance(data, list) else [], resp.headers.get("ETag")
    except urllib.error.HTTPError as e:
        if e.code == 304:
            return None, etag
        raise SimplifyError("Couldn't download Simplify's list (GitHub answered %s)." % e.code)
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise SimplifyError("Couldn't download Simplify's list: %s" % e)


# ---------- one posting ----------

def region_of(locations: List[str]) -> Optional[str]:
    """USA, Canada, another country's name, or None when unclear ("Remote")."""
    found = []
    for loc in locations or []:
        if loc.strip().lower() in _US_SHORT:
            found.append("USA")
            continue
        country = jobboards._country(loc)
        if country:
            found.append({"usa": "USA", "canada": "Canada"}.get(country, country.upper() if len(country) <= 3
                                                                 else country.title()))
            continue
        last = loc.split(",")[-1].strip()
        if "," in loc and re.fullmatch(r"[A-Z]{2,3}", last):        # "London, UK"
            found.append(last)
    for wanted in ("USA", "Canada"):
        if wanted in found:
            return wanted
    return found[0] if found else None


def _skip_reason(p: dict, take_account_sites: bool) -> Optional[str]:
    terms = [t for t in p.get("terms") or [] if t and t != "N/A"]
    if terms and not any("2027" in t for t in terms):
        return "For %s, a past term" % ", ".join(terms)
    degrees = p.get("degrees") or []
    if degrees and "Bachelor's" not in degrees:
        return "For %s students" % " / ".join(degrees)
    if not take_account_sites:
        site = applier.account_site(p.get("url") or "")
        if site:
            return "On %s, which needs an account, so the bot can't apply. Click Apply anyway to add it" % site
    return None


def to_listing(p: dict, take_account_sites: bool = False) -> dict:
    locs = [l for l in p.get("locations") or [] if l]
    shown = "; ".join(locs[:3]) + (" +%d more" % (len(locs) - 3) if len(locs) > 3 else "")
    return {"company": p["company_name"], "title": p["title"], "url": p["url"], "location": shown or None,
            "region": region_of(locs), "section": p.get("category"),
            "skip_reason": _skip_reason(p, take_account_sites)}


# ---------- syncing ----------

def _added_today() -> int:
    today = datetime.now(timezone.utc).date().isoformat()
    with db.connect() as c:
        return c.execute("SELECT COUNT(*) n FROM internships WHERE source='simplify' AND created_at >= ?",
                         (today,)).fetchone()["n"]


def _route_held(room: int) -> List[int]:
    """Add postings held back by an earlier day's limit, oldest first, up to `room`. Returns ids for the bot."""
    if room <= 0:
        return []
    with db.connect() as c:
        held = [r["id"] for r in c.execute(
            "SELECT l.id FROM newsletter_listings l JOIN newsletter_emails e ON e.id = l.email_id "
            "WHERE e.source='simplify' AND l.decision='pending' ORDER BY e.id, l.position LIMIT ?", (room,))]
    out = []
    for lid in held:
        _, iid = inbox.apply_listing(lid, reason="Added on a later day, within the daily limit")
        if iid:
            out.append(iid)
    return out


def sync(force: bool = False, _download=None) -> Optional[dict]:
    """Read the list if it is due (or `force`). Returns the batch summary, or None when not due.

    The summary has `apply_ids`: internships the caller should hand to the bot. (Blocking.)
    """
    with _lock:
        return _sync(force, _download or download)


def _sync(force: bool, _download) -> Optional[dict]:
    s = settings()
    if not s["enabled"] and not force:
        return None
    st = db.get_setting("simplify_state") or {}
    now = datetime.now(timezone.utc)
    if not force and st.get("last_checked") and \
            now - datetime.fromisoformat(st["last_checked"]) < timedelta(hours=SYNC_HOURS):
        return None
    missing = todo()
    if missing:
        raise SimplifyError(missing)

    st.update({"last_checked": now.isoformat(timespec="seconds"), "last_error": None})
    held = _route_held(s["daily_limit"] - _added_today())      # yesterday's overflow goes first
    try:
        data, etag = _download(st.get("etag") if st.get("initialized") else None)
    except SimplifyError as e:
        st["last_error"] = str(e)
        db.set_setting("simplify_state", st)
        raise
    empty = {"new": 0, "listings": 0, "matched": 0, "waiting": 0, "applying": 0, "pending": 0, "apply_ids": held}
    if data is None:                                   # unchanged since last time
        db.set_setting("simplify_state", st)
        return empty

    first = not st.get("initialized")
    oldest = (now - timedelta(days=FIRST_RUN_DAYS if first else MAX_AGE_DAYS)).timestamp()
    with db.connect() as c:
        seen = {r["id"] for r in c.execute("SELECT id FROM simplify_seen")}
    fresh = [p for p in data if p.get("id") and p["id"] not in seen and p.get("active")
             and p.get("is_visible", True) and p.get("title") and p.get("company_name") and p.get("url")]
    with db.connect() as c:
        c.executemany("INSERT OR IGNORE INTO simplify_seen(id, seen_at) VALUES(?,?)",
                      [(p["id"], st["last_checked"]) for p in fresh])
    recent = sorted((p for p in fresh if (p.get("date_posted") or 0) >= oldest),
                    key=lambda p: p.get("date_posted") or 0, reverse=True)
    st.update({"initialized": True, "etag": etag})
    if not recent:
        db.set_setting("simplify_state", st)
        return empty

    listings = [to_listing(p, s["account_sites"]) for p in recent]
    subject = "%d new internship%s on Simplify's list" % (len(listings), "" if len(listings) == 1 else "s")
    with db.connect() as c:
        email_id = c.execute(
            "INSERT INTO newsletter_emails(message_id, subject, sender, received_at, processed_at, note, source) "
            "VALUES(?,?,?,?,?,?,?)",
            ("simplify:" + st["last_checked"], subject, PAGE_URL, st["last_checked"], db.now(), None, "simplify"),
        ).lastrowid
    summary = inbox.handle_listings(email_id, subject, listings, inbox.filters(), "simplify",
                                    limit=max(0, s["daily_limit"] - _added_today()))
    summary["new"] = len(listings)
    summary["apply_ids"] = held + summary["apply_ids"]
    st["last_new"] = {k: v for k, v in summary.items() if k not in ("apply_ids", "email_id")}
    st["last_new"]["at"] = st["last_checked"]
    db.set_setting("simplify_state", st)
    return summary
