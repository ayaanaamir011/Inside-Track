import asyncio
import functools
import http.server
import importlib
import os
import threading
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


def import_fixture(client):
    with open(FIXTURES / "Connections.csv", "rb") as f:
        r = client.post("/api/connections/import", files={"file": ("Connections.csv", f, "text/csv")})
    assert r.status_code == 200, r.text
    return r.json()


def test_normalize_and_match():
    from app.companies import matches, normalize
    assert normalize("Google LLC") == "google"
    assert normalize("Amazon Web Services (AWS)") == "amazon web services"
    assert normalize("AT&T Inc.") == "at and t"
    assert matches("amazon", "amazon web services")
    assert matches("google", "google")
    assert not matches("apple", "applebee s")
    assert not matches("meta", "metabase")


def test_import_skips_notes_and_blank_company(client):
    assert import_fixture(client) == {"imported": 4, "no_employer": 1, "network": "", "moved": 0}
    s = client.get("/api/summary").json()
    assert s["connections"] == 4 and s["companies"] == 4      # "Google" and "Google LLC" are listed separately


def test_check_returns_count_not_names(client):
    import_fixture(client)
    r = client.get("/api/check", params={"company": "google"}).json()
    assert (r["has_contact"], r["contact_count"], r["connections_loaded"]) == (True, 2, True)
    # where they are listed, by employer name only
    assert sorted((h["company"], h["count"]) for h in r["listed_as"]) == [("Google", 1), ("Google LLC", 1)]
    assert "Turing" not in str(r)
    assert client.get("/api/check", params={"company": "Amazon"}).json()["contact_count"] == 1
    assert client.get("/api/check", params={"company": "Figma"}).json()["has_contact"] is False


def test_company_with_contact_waits_for_referral(client):
    import_fixture(client)
    r = client.post("/api/internships", json={"company": "Stripe, Inc.", "url": "https://jobs.example.com/1"})
    it = r.json()
    assert it["status"] == "waiting_for_referral" and it["contact_count"] == 1
    assert client.apply_calls == []
    # Got a referral -> apply through it
    r = client.post(f"/api/internships/{it['id']}/apply", json={"referral_link": "https://ref.example.com/x"})
    assert r.json()["status"] == "applying" and r.json()["referral_link"] == "https://ref.example.com/x"
    assert client.apply_calls == [it["id"]]


def test_company_without_contact_applies_immediately(client):
    import_fixture(client)
    it = client.post("/api/internships", json={"company": "Figma", "url": "https://jobs.example.com/2"}).json()
    assert it["status"] == "applying"
    assert client.apply_calls == [it["id"]]


def test_duplicate_and_bad_urls(client):
    client.post("/api/internships", json={"company": "Figma", "url": "https://jobs.example.com/3"})
    assert client.post("/api/internships", json={"company": "Figma", "url": "https://jobs.example.com/3"}).status_code == 409
    assert client.post("/api/internships", json={"company": "Figma", "url": "javascript:alert(1)"}).status_code == 400


def test_status_changes(client):
    it = client.post("/api/internships", json={"company": "Figma"}).json()
    r = client.post(f"/api/internships/{it['id']}/status", json={"status": "applied"}).json()
    assert r["status"] == "applied" and r["applied_at"]
    assert client.post(f"/api/internships/{it['id']}/status", json={"status": "bogus"}).status_code == 400


def test_resume_upload_latest_wins(client):
    client.post("/api/resumes", files={"file": ("old.pdf", b"%PDF-1", "application/pdf")})
    client.post("/api/resumes", files={"file": ("new.pdf", b"%PDF-2", "application/pdf")})
    assert client.get("/api/summary").json()["resume"] == "new.pdf"
    assert client.post("/api/resumes", files={"file": ("x.exe", b"MZ", "application/octet-stream")}).status_code == 400


# ---------- real browser tests against local fixture forms ----------

def _have_browser():
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    return True


@pytest.fixture()
def fixture_server():
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(FIXTURES))
    handler.log_message = lambda *a, **k: None
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _setup_for_bot(tmp_path, monkeypatch, mode):
    monkeypatch.setenv("RF_DATA_DIR", str(tmp_path))
    from app import applier, db
    importlib.reload(db)
    importlib.reload(applier)
    db.init()
    db.set_setting("profile", {**db.DEFAULT_SETTINGS["profile"], "first_name": "Sam", "last_name": "Lee",
                               "email": "sam@example.com", "phone": "555-0100",
                               "linkedin_url": "https://linkedin.com/in/sam"})
    db.set_setting("apply_mode", mode)
    res = tmp_path / "resume.pdf"
    res.write_bytes(b"%PDF-1.4 test")
    with db.connect() as c:
        c.execute("INSERT INTO resumes(filename,path,uploaded_at) VALUES(?,?,?)", ("resume.pdf", str(res), db.now()))
    return applier, db


def _add(db, url):
    with db.connect() as c:
        return c.execute(
            "INSERT INTO internships(company,company_norm,url,status,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            ("Figma", "figma", url, db.APPLYING, db.now(), db.now()),
        ).lastrowid


@pytest.mark.skipif(not _have_browser(), reason="playwright not installed")
def test_bot_fills_and_submits(tmp_path, monkeypatch, fixture_server):
    applier, db = _setup_for_bot(tmp_path, monkeypatch, "auto")
    iid = _add(db, fixture_server + "/greenhouse_like.html")
    asyncio.run(applier.run_application(iid))
    it = db.get_internship(iid)
    assert it["status"] == db.APPLIED, it["error"]
    assert (db.SHOT_DIR / f"{iid}.png").exists()


@pytest.mark.skipif(not _have_browser(), reason="playwright not installed")
def test_bot_stops_on_unanswered_required_question(tmp_path, monkeypatch, fixture_server):
    applier, db = _setup_for_bot(tmp_path, monkeypatch, "auto")
    iid = _add(db, fixture_server + "/custom_question.html")
    asyncio.run(applier.run_application(iid))
    it = db.get_internship(iid)
    assert it["status"] == db.NEEDS_ATTENTION
    assert "Why do you want to work here" in it["error"]


@pytest.mark.skipif(not _have_browser(), reason="playwright not installed")
def test_bot_dry_run_does_not_submit(tmp_path, monkeypatch, fixture_server):
    applier, db = _setup_for_bot(tmp_path, monkeypatch, "dry_run")
    iid = _add(db, fixture_server + "/greenhouse_like.html")
    asyncio.run(applier.run_application(iid))
    it = db.get_internship(iid)
    assert it["status"] == db.NEEDS_ATTENTION
    assert "Dry run" in it["error"] and "first_name" in it["error"] and "resume" in it["error"]


def test_bot_hands_over_sites_that_need_an_account(tmp_path, monkeypatch):
    applier, db = _setup_for_bot(tmp_path, monkeypatch, "auto")
    monkeypatch.setenv("CHROMIUM_PATH", "/nonexistent/browser")      # proves no browser is even started
    workday = _add(db, "https://citi.wd5.myworkdayjobs.com/2/job/New-York/Summer-Analyst_26012345")
    oracle = _add(db, "https://jpmc.fa.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1001/job/210690282")
    # Oracle Recruiting under the company's own address
    dell = _add(db, "https://enterpriseplatform.dell.com/hcmUI/CandidateExperience/en/sites/careers/job/300226/"
                    "?utm_medium=career+site&utm_source=job+alert")
    for iid in (workday, oracle, dell):
        asyncio.run(applier.run_application(iid))
    for iid, name in ((workday, "Workday"), (oracle, "Oracle"), (dell, "Oracle")):
        it = db.get_internship(iid)
        assert it["status"] == db.NEEDS_ATTENTION and name in it["error"] and "account" in it["error"]
    assert applier.account_site("https://jobs.lever.co/zoox/85c6aec7") is None
    assert applier.account_site("https://notworkday.example/myworkdayjobs.com") is None
    assert applier.account_site("https://careers.example.com/jobs/hcmUI-candidate-experience") is None


def test_lever_postings_are_sent_to_their_apply_page():
    from app.applier import LEVER_POSTING_RE
    base = "https://jobs.lever.co/palantir/cd64bcd4-50bb-4aeb-a135-4e0487ffd312"
    for landed in (base, base + "/", base + "?utm_source=newsletter.interninsider.me&utm_medium=newsletter"):
        assert LEVER_POSTING_RE.match(landed).group(1) == base
    assert LEVER_POSTING_RE.match(base + "/apply") is None           # already on the form
    assert LEVER_POSTING_RE.match("https://jobs.lever.co/palantir") is None


@pytest.mark.skipif(not _have_browser(), reason="playwright not installed")
def test_bot_never_touches_a_sign_in_page(tmp_path, monkeypatch, fixture_server):
    applier, db = _setup_for_bot(tmp_path, monkeypatch, "auto")
    iid = _add(db, fixture_server + "/login_wall.html")
    asyncio.run(applier.run_application(iid))
    it = db.get_internship(iid)
    assert it["status"] == db.NEEDS_ATTENTION                      # not "applied", though this form would accept anything
    assert "sign in or create an account" in it["error"]


# ---------- Handshake listings: apply on the company's own board ----------

HANDSHAKE = "https://app.joinhandshake.com/jobs/11463252"


def _add_listing(db, url, title="Software Engineering Intern", company="Figma", location="San Francisco, CA"):
    with db.connect() as c:
        return c.execute(
            "INSERT INTO internships(company,company_norm,title,url,location,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (company, company.lower(), title, url, location, db.APPLYING, db.now(), db.now()),
        ).lastrowid


def _board_lookup(monkeypatch, applier, result):
    asked = []

    def fake(company, title, location=None):
        asked.append((company, title, location))
        return result

    monkeypatch.setattr(applier.jobboards, "find_posting", fake)
    return asked


@pytest.mark.skipif(not _have_browser(), reason="playwright not installed")
def test_handshake_listing_is_applied_to_on_the_employers_board(tmp_path, monkeypatch, fixture_server):
    applier, db = _setup_for_bot(tmp_path, monkeypatch, "dry_run")
    employer = fixture_server + "/greenhouse_like.html"
    asked = _board_lookup(monkeypatch, applier, {"url": employer, "title": "Software Engineering Intern",
                                                 "location": "San Francisco, California", "board": "Greenhouse"})
    iid = _add_listing(db, HANDSHAKE)
    asyncio.run(applier.run_application(iid))
    it = db.get_internship(iid)
    assert asked == [("Figma", "Software Engineering Intern", "San Francisco, CA")]
    assert it["url"] == employer and it["source_url"] == HANDSHAKE
    assert it["status"] == db.NEEDS_ATTENTION and "Dry run" in it["error"]      # it filled the employer's form


def test_handshake_listing_not_on_a_board_is_handed_back_unopened(tmp_path, monkeypatch):
    applier, db = _setup_for_bot(tmp_path, monkeypatch, "auto")
    monkeypatch.setenv("CHROMIUM_PATH", "/nonexistent/browser")      # proves no browser is even started
    _board_lookup(monkeypatch, applier, None)
    iid = _add_listing(db, HANDSHAKE)
    asyncio.run(applier.run_application(iid))
    it = db.get_internship(iid)
    assert it["status"] == db.NEEDS_ATTENTION and it["url"] == HANDSHAKE
    for words in ("Handshake", "isn't on the company's Greenhouse, Lever or Ashby", "Apply externally"):
        assert words in it["error"]
    assert applier.listing_site("https://app.joinhandshake.com/stu/jobs/1") == "Handshake"
    assert applier.listing_site("https://joinhandshake.com.example/jobs/1") is None


def test_listing_without_a_link_is_looked_up(tmp_path, monkeypatch):
    applier, db = _setup_for_bot(tmp_path, monkeypatch, "auto")
    monkeypatch.setenv("CHROMIUM_PATH", "/nonexistent/browser")
    asked = _board_lookup(monkeypatch, applier, None)
    iid = _add_listing(db, None)
    asyncio.run(applier.run_application(iid))
    it = db.get_internship(iid)
    assert len(asked) == 1
    assert it["error"].startswith("No application URL. It isn't on the company's")
    # nothing to look up without a title
    untitled = _add_listing(db, None, title=None)
    asyncio.run(applier.run_application(untitled))
    assert len(asked) == 1 and db.get_internship(untitled)["error"].startswith("No application URL. Paste")


def test_a_referral_link_is_used_as_is(tmp_path, monkeypatch):
    applier, db = _setup_for_bot(tmp_path, monkeypatch, "auto")
    monkeypatch.setenv("CHROMIUM_PATH", "/nonexistent/browser")
    asked = _board_lookup(monkeypatch, applier, None)
    iid = _add_listing(db, HANDSHAKE)
    db.update_internship(iid, referral_link="https://figma.wd5.myworkdayjobs.com/ref/123")
    asyncio.run(applier.run_application(iid))
    assert asked == [] and "Workday" in db.get_internship(iid)["error"]


def test_retry_with_a_different_link(client):
    it = client.post("/api/internships", json={"company": "Figma", "title": "Software Engineering Intern",
                                               "url": HANDSHAKE}).json()
    client.post(f"/api/internships/{it['id']}/status", json={"status": "needs_attention"})
    bad = client.post(f"/api/internships/{it['id']}/apply", json={"url": "ftp://figma.example/1"})
    assert bad.status_code == 400
    r = client.post(f"/api/internships/{it['id']}/apply",
                    json={"url": "https://boards.greenhouse.io/figma/jobs/123"}).json()
    assert r["status"] == "applying" and r["url"] == "https://boards.greenhouse.io/figma/jobs/123"
    assert r["source_url"] == HANDSHAKE
    # the Handshake link still counts as this posting
    assert client.post("/api/internships", json={"company": "Figma", "url": HANDSHAKE}).status_code == 409
    from app import routing
    assert routing.find_existing("Figma", None, HANDSHAKE)["id"] == it["id"]


@pytest.mark.skipif(not _have_browser(), reason="playwright not installed")
def test_resume_is_sent_under_its_own_name(tmp_path, monkeypatch, fixture_server):
    applier, db = _setup_for_bot(tmp_path, monkeypatch, "dry_run")
    stored = tmp_path / "2026-11-19T01-32-38+00-00_Ayaan_Aamir_Resume.pdf"
    stored.write_bytes(b"%PDF-1.4 test")
    resume = {"filename": "Ayaan_Aamir_Resume.pdf", "path": str(stored)}
    assert applier._resume_file(resume)["mimeType"] == "application/pdf"

    async def attach():
        from playwright.async_api import async_playwright
        launch = {"executable_path": os.environ["CHROMIUM_PATH"]} if os.environ.get("CHROMIUM_PATH") else {}
        async with async_playwright() as p:
            browser = await p.chromium.launch(**launch)
            page = await browser.new_page()
            frame = await applier._open_form(page, fixture_server + "/greenhouse_like.html")
            assert await applier._attach_resume(frame, applier._resume_file(resume))
            name = await frame.evaluate("document.getElementById('resume').files[0].name")
            await browser.close()
            return name

    assert asyncio.run(attach()) == "Ayaan_Aamir_Resume.pdf"
