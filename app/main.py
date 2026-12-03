import asyncio
import os
import re
import traceback
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List, Optional
from urllib.parse import urlsplit

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from . import applier, companies, db, inbox, routing, simplify
from .linkedin_import import parse_applications_csv, parse_connections_csv

STATIC = Path(__file__).parent / "static"
GMAIL_CHECK_MINUTES = max(5, int(os.environ.get("RF_GMAIL_CHECK_MINUTES", "30")))

db.init()

_tasks = set()


def _spawn(coro):
    """Run a coroutine in the background and keep it alive until it finishes."""
    task = asyncio.get_running_loop().create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def _background_loop():
    """While the app is running, every half hour: apply to internships that have waited
    long enough for a referral, and look for a new newsletter."""
    await asyncio.sleep(10)
    while True:
        try:
            for iid in routing.apply_after_wait():
                _spawn(applier.run_application(iid))
        except Exception:
            traceback.print_exc()
        try:
            summary = await asyncio.to_thread(simplify.sync)
            for iid in (summary or {}).get("apply_ids", []):
                _spawn(applier.run_application(iid))
        except simplify.SimplifyError:
            pass   # shown on the Sources tab
        except Exception:
            traceback.print_exc()
        try:
            if inbox.ready():
                summary = await inbox.check()
                for iid in summary["apply_ids"]:
                    _spawn(applier.run_application(iid))
        except inbox.InboxError:
            pass   # already recorded for the Gmail tab
        except Exception:
            traceback.print_exc()
        await asyncio.sleep(GMAIL_CHECK_MINUTES * 60)


@asynccontextmanager
async def lifespan(_app):
    # Re-run the contact check first (the matching rules may be newer than the stored results),
    # then pick up applications that were still queued when the app was last closed.
    if routing.connections_loaded():
        routing.recount()
    for iid in routing.interrupted_ids():
        _spawn(applier.run_application(iid))
    _spawn(_background_loop())
    yield
    for task in list(_tasks):
        task.cancel()


class LocalOnly:
    """Only answer pages this app served, on this computer.

    The app can read a mailbox and submit applications, and it has no login. So a
    request is refused when it is addressed to anything but localhost (another
    machine, or a website using a DNS trick), or when a browser says it was sent
    by a page from somewhere else (the Origin header).
    """

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            headers = {k.decode("latin-1"): v.decode("latin-1") for k, v in scope["headers"]}
            host = headers.get("host", "")
            name = host.split("]")[0] + "]" if host.startswith("[") else host.rsplit(":", 1)[0]
            origin = headers.get("origin")
            if name not in ("127.0.0.1", "localhost", "[::1]") or (
                    origin is not None and urlsplit(origin).netloc != host):
                refusal = JSONResponse({"detail": "This app only answers on the computer it runs on."},
                                       status_code=403)
                await refusal(scope, receive, send)
                return
        await self.inner(scope, receive, send)


app = FastAPI(title="Inside Track", lifespan=lifespan)
app.add_middleware(LocalOnly)


# ---------- contact lookup (counts only, never names) ----------

@app.get("/api/check")
def check(company: str):
    listed_as = routing.contacts_at(company)
    n = sum(h["count"] for h in listed_as)
    return {"company": company, "has_contact": n > 0, "contact_count": n, "listed_as": listed_as,
            "connections_loaded": routing.connections_loaded()}


# ---------- internships ----------

class NewInternship(BaseModel):
    company: str
    title: Optional[str] = None
    url: Optional[str] = None


class ApplyRequest(BaseModel):
    referral_link: Optional[str] = None
    url: Optional[str] = None   # a different application link, e.g. the employer's page for a Handshake listing


class StatusChange(BaseModel):
    status: str


class NotesChange(BaseModel):
    notes: str


NO_CONNECTIONS = ("Import your LinkedIn connections first (Connections tab). Until then the app can't tell "
                  "where you have contacts, so it won't apply to anything.")


def _row(r):
    d = dict(r)
    d["has_screenshot"] = (db.SHOT_DIR / f"{d['id']}.png").exists()
    return d


@app.post("/api/internships")
def add_internship(body: NewInternship, background: BackgroundTasks):
    company = body.company.strip()
    if not company:
        raise HTTPException(400, "Company is required.")
    url = (body.url or "").strip() or None
    if url and not re.match(r"https?://", url):
        raise HTTPException(400, "The posting link must start with http:// or https://")

    if url:
        with db.connect() as c:
            dup = c.execute(
                "SELECT id, status FROM internships WHERE (url=? OR source_url=?) AND status != ?",
                (url, url, db.ARCHIVED)
            ).fetchone()
        if dup:
            raise HTTPException(409, f"You already added this posting (status: {dup['status'].replace('_', ' ')}).")

    title = (body.title or "").strip() or None
    done = routing.already_applied(company, title, url)
    if done:
        raise HTTPException(409, "You already applied to this%s. It's under Applied." % routing.applied_note(done))

    if not routing.connections_loaded():
        raise HTTPException(400, NO_CONNECTIONS)

    row = routing.create(company, title, url)
    if row["status"] == db.APPLYING:
        background.add_task(applier.run_application, row["id"])
    d = _row(row)
    d["listed_as"] = routing.contacts_at(company)
    return d


@app.get("/api/internships")
def list_internships(status: Optional[str] = None):
    with db.connect() as c:
        if status:
            rows = c.execute("SELECT * FROM internships WHERE status=? ORDER BY updated_at DESC", (status,)).fetchall()
        else:
            rows = c.execute("SELECT * FROM internships ORDER BY updated_at DESC").fetchall()
    out = [_row(r) for r in rows]
    known, days = routing.network_employers(), routing.wait_days()
    for r, d in zip(rows, out):
        if d["status"] != db.ARCHIVED:     # which employer names your contacts there are listed under
            d["listed_as"] = routing.contacts_at(d["company"], known)
        d["applies_on"] = routing.applies_on(r, days)
    return out


@app.get("/api/summary")
def summary():
    with db.connect() as c:
        counts = {r["status"]: r["n"] for r in c.execute("SELECT status, COUNT(*) n FROM internships GROUP BY status")}
        conns = c.execute("SELECT COUNT(*) n, COUNT(DISTINCT company) k FROM connections WHERE network=''").fetchone()
    r = db.latest_resume()
    return {
        "counts": {s: counts.get(s, 0) for s in db.STATUSES},
        "connections": conns["n"],
        "companies": conns["k"],
        "networks": routing.networks(),
        "resume": r["filename"] if r else None,
    }


def _require(iid):
    it = db.get_internship(iid)
    if it is None:
        raise HTTPException(404, "Not found")
    return it


@app.post("/api/internships/{iid}/apply")
def apply_now(iid: int, background: BackgroundTasks, body: Optional[ApplyRequest] = None):
    it = _require(iid)
    if it["status"] == db.APPLYING:
        raise HTTPException(409, "Already applying.")
    link = (body.referral_link or "").strip() if body else ""
    if link and not re.match(r"https?://", link):
        raise HTTPException(400, "Referral link must start with http:// or https://")
    new_url = (body.url or "").strip() if body else ""
    if new_url and not re.match(r"https?://", new_url):
        raise HTTPException(400, "The application link must start with http:// or https://")
    if link:
        db.update_internship(iid, referral_link=link)
    if new_url and new_url != it["url"]:
        db.update_internship(iid, url=new_url, source_url=it["source_url"] or it["url"])
    # referral_decided: you chose to go ahead, so a later contact check won't pull it back.
    db.update_internship(iid, status=db.APPLYING, error=None, referral_decided=1)
    background.add_task(applier.run_application, iid)
    return _row(db.get_internship(iid))


@app.post("/api/internships/retry-all")
def retry_all(background: BackgroundTasks):
    """Hand every internship in Needs attention back to the bot."""
    with db.connect() as c:
        ids = [r["id"] for r in c.execute("SELECT id FROM internships WHERE status=? ORDER BY id",
                                          (db.NEEDS_ATTENTION,))]
    for iid in ids:
        db.update_internship(iid, status=db.APPLYING, error=None, referral_decided=1)
        background.add_task(applier.run_application, iid)
    return {"queued": len(ids)}


@app.post("/api/internships/{iid}/status")
def set_status(iid: int, body: StatusChange):
    _require(iid)
    if body.status not in db.STATUSES or body.status == db.APPLYING:
        raise HTTPException(400, "Invalid status")
    extra = {"applied_at": db.now()} if body.status == db.APPLIED else {}
    if body.status == db.WAITING:
        extra["waiting_since"] = db.now()
    db.update_internship(iid, status=body.status, **extra)
    return _row(db.get_internship(iid))


@app.post("/api/internships/{iid}/notes")
def set_notes(iid: int, body: NotesChange):
    _require(iid)
    db.update_internship(iid, notes=body.notes)
    return _row(db.get_internship(iid))


@app.delete("/api/internships/{iid}")
def delete_internship(iid: int):
    _require(iid)
    with db.connect() as c:
        c.execute("DELETE FROM internships WHERE id=?", (iid,))
    (db.SHOT_DIR / f"{iid}.png").unlink(missing_ok=True)
    return {"ok": True}


@app.get("/api/internships/{iid}/screenshot")
def screenshot(iid: int):
    p = db.SHOT_DIR / f"{iid}.png"
    if not p.exists():
        raise HTTPException(404, "No screenshot")
    return FileResponse(p, headers={"Cache-Control": "no-store"})


# ---------- connections ----------

@app.post("/api/connections/import")
async def import_connections(file: UploadFile = File(...), replace: bool = Form(True), network: str = Form("")):
    """Import a LinkedIn Connections.csv: yours, or someone else's (network = their name).

    Replaces only that network's previous list.
    """
    network = routing.clean_network(network)
    try:
        rows, no_employer = parse_connections_csv(await file.read())
    except ValueError as e:
        raise HTTPException(400, str(e))
    with db.connect() as c:
        if replace:
            c.execute("DELETE FROM connections WHERE network=?", (network,))
        c.executemany(
            "INSERT INTO connections(first_name,last_name,url,company,company_norm,position,connected_on,network) "
            "VALUES(:first_name,:last_name,:url,:company,:company_norm,:position,:connected_on,:network)",
            [dict({k: r.get(k) for k in ("first_name", "last_name", "url", "company", "company_norm",
                                         "position", "connected_on")}, network=network) for r in rows],
        )
    return {"imported": len(rows), "no_employer": no_employer, "network": network, "moved": routing.recount()}


@app.get("/api/connections/networks")
def list_networks():
    return routing.networks()


@app.delete("/api/connections/networks")
def remove_network(network: str):
    """Remove someone else's imported connections. (Yours are replaced by importing a new file.)"""
    network = routing.clean_network(network)
    if not network:
        raise HTTPException(400, "To change your own connections, import a new Connections.csv.")
    with db.connect() as c:
        removed = c.execute("DELETE FROM connections WHERE network=?", (network,)).rowcount
    if not removed:
        raise HTTPException(404, "No connections imported for %s." % network)
    routing.recount()
    return {"removed": removed}


@app.post("/api/linkedin/applications/import")
async def import_applications(file: UploadFile = File(...)):
    """Jobs you applied to on LinkedIn (Job Applications CSV): added to Applied, never applied to again."""
    try:
        rows = parse_applications_csv(await file.read())
    except ValueError as e:
        raise HTTPException(400, str(e))
    added, had = routing.import_applications(rows)
    return {"imported": added, "already_had": had, "archived": routing.skip_already_applied(),
            "undated": sum(1 for r in rows if not r["applied_at"])}


@app.get("/api/connections/companies")
def connection_companies(q: str = ""):
    """How employers are written in your connections (names and head counts, never people)."""
    known = routing.employers()
    raw, squashed = companies.fold(q).strip(), companies.normalize(q).replace(" ", "")
    hits = [(name, n) for name, n in known
            if not raw or raw in companies.fold(name)
            or (squashed and squashed in companies.normalize(name).replace(" ", ""))]
    hits.sort(key=lambda h: (-h[1], h[0].lower()))
    return {"companies": len(known), "matching": len(hits),
            "results": [{"company": name, "count": n} for name, n in hits[:60]]}


class CompanyGroups(BaseModel):
    text: str


@app.get("/api/connections/groups")
def get_company_groups():
    return {"text": "\n".join(" = ".join(g) for g in routing.user_groups()),
            "built_in": [" = ".join(g) for g in companies.KNOWN_GROUP_NAMES]}


@app.put("/api/connections/groups")
def put_company_groups(body: CompanyGroups):
    """Your own "same company" lines, e.g. "Meta = Facebook = Instagram"."""
    groups = companies.parse_groups(body.text)
    db.set_setting("company_groups", groups)
    return {"groups": len(groups), "moved": routing.recount()}


# ---------- resumes ----------

@app.post("/api/resumes")
async def upload_resume(file: UploadFile = File(...)):
    name = Path(file.filename or "resume.pdf").name
    if not re.search(r"\.(pdf|docx?)$", name, re.I):
        raise HTTPException(400, "Resume must be a PDF or Word file.")
    ts = db.now()
    dest = db.RESUME_DIR / f"{ts.replace(':', '-')}_{name}"
    dest.write_bytes(await file.read())
    with db.connect() as c:
        c.execute("INSERT INTO resumes(filename, path, uploaded_at) VALUES(?,?,?)", (name, str(dest), ts))
    return {"filename": name, "uploaded_at": ts}


@app.get("/api/resumes")
def list_resumes():
    with db.connect() as c:
        return [dict(id=r["id"], filename=r["filename"], uploaded_at=r["uploaded_at"])
                for r in c.execute("SELECT * FROM resumes ORDER BY id DESC")]


# ---------- settings ----------

class Settings(BaseModel):
    profile: dict
    apply_mode: str = "auto"
    referral_wait_days: Optional[int] = None


@app.get("/api/settings")
def get_settings():
    return {"profile": db.get_setting("profile"), "apply_mode": db.get_setting("apply_mode"),
            "referral_wait_days": routing.wait_days()}


@app.put("/api/settings")
def put_settings(body: Settings, background: BackgroundTasks):
    if body.apply_mode not in ("auto", "dry_run"):
        raise HTTPException(400, "apply_mode must be auto or dry_run")
    if body.referral_wait_days is not None:
        if not 0 <= body.referral_wait_days <= 60:
            raise HTTPException(400, "Days to wait for a referral must be between 0 and 60.")
        db.set_setting("referral_wait_days", body.referral_wait_days)
        for iid in routing.apply_after_wait():    # a shorter wait can make some due now
            background.add_task(applier.run_application, iid)
    allowed = db.DEFAULT_SETTINGS["profile"].keys()
    db.set_setting("profile", {k: str(body.profile.get(k, "")).strip() for k in allowed})
    db.set_setting("apply_mode", body.apply_mode)
    return get_settings()


# ---------- Gmail newsletter import ----------

class GmailConnect(BaseModel):
    address: str
    app_password: str
    sender: Optional[str] = None


class NewsletterFilters(BaseModel):
    regions: List[str]
    keywords: List[str]
    exclude: List[str] = []
    mode: str = "auto"
    skip_defense: bool = True
    handshake: bool = True


def _gmail_state():
    s = inbox.state()
    s["check_minutes"] = GMAIL_CHECK_MINUTES
    return s


@app.get("/api/gmail")
def gmail_state():
    return _gmail_state()


@app.post("/api/gmail/connect")
async def gmail_connect(body: GmailConnect):
    try:
        await asyncio.to_thread(inbox.connect, body.address, body.app_password, body.sender)
    except inbox.InboxError as e:
        raise HTTPException(400, str(e))
    return _gmail_state()


@app.post("/api/gmail/disconnect")
def gmail_disconnect():
    inbox.disconnect()
    return _gmail_state()


@app.put("/api/gmail/filters")
def gmail_filters(body: NewsletterFilters):
    try:
        inbox.save_filters(body.regions, body.keywords, body.exclude, body.mode, body.skip_defense, body.handshake)
    except inbox.InboxError as e:
        raise HTTPException(400, str(e))
    return _gmail_state()


@app.post("/api/gmail/check")
async def gmail_check(background: BackgroundTasks):
    try:
        result = await inbox.check()
    except inbox.InboxError as e:
        raise HTTPException(400, str(e))
    for iid in result.pop("apply_ids"):
        background.add_task(applier.run_application, iid)
    return result


# ---------- Simplify's internship list ----------

class SimplifySettings(BaseModel):
    enabled: bool = True
    daily_limit: int = 30
    account_sites: bool = False


@app.get("/api/simplify")
def simplify_state():
    return simplify.state()


@app.put("/api/simplify")
def simplify_settings(body: SimplifySettings):
    try:
        return simplify.save_settings(body.enabled, body.daily_limit, body.account_sites)
    except simplify.SimplifyError as e:
        raise HTTPException(400, str(e))


@app.post("/api/simplify/sync")
async def simplify_sync(background: BackgroundTasks):
    try:
        summary = await asyncio.to_thread(simplify.sync, True)
    except simplify.SimplifyError as e:
        raise HTTPException(400, str(e))
    for iid in summary.pop("apply_ids"):
        background.add_task(applier.run_application, iid)
    summary.pop("email_id", None)
    return summary


@app.get("/api/newsletter/emails")
def newsletter_emails():
    return inbox.recent_emails()


@app.post("/api/newsletter/listings/{listing_id}/apply")
async def newsletter_apply(listing_id: int, background: BackgroundTasks):
    listing, iid = await asyncio.to_thread(inbox.apply_listing, listing_id)
    if listing is None:
        raise HTTPException(404, "Not found")
    if iid:
        background.add_task(applier.run_application, iid)
    return listing


@app.post("/api/newsletter/emails/{email_id}/apply-all")
async def newsletter_apply_all(email_id: int, background: BackgroundTasks):
    ids = await asyncio.to_thread(inbox.apply_all_pending, email_id)
    for iid in ids:
        background.add_task(applier.run_application, iid)
    return {"queued": len(ids)}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")
