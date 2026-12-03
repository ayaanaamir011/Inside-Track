"""Someone else's connections next to yours, Retry all, and the missing-browser message."""
import asyncio

import pytest

ZIA = (b"Notes:\n\"...\"\n\nFirst Name,Last Name,URL,Email Address,Company,Position,Connected On\n"
       b"A,One,https://x/1,,Snowflake,Director,01 Jan 2024\n"
       b"B,Two,https://x/2,,Snowflake Inc.,VP Engineering,02 Jan 2024\n"
       b"C,Three,https://x/3,,Stripe,Engineering Manager,03 Jan 2024\n")


def _import(client, data, network=""):
    r = client.post("/api/connections/import", data={"network": network},
                    files={"file": ("Connections.csv", data, "text/csv")})
    assert r.status_code == 200, r.text
    return r.json()


def test_someone_elses_network_is_kept_apart_from_yours(client):
    before = client.get("/api/summary").json()
    assert _import(client, ZIA, "  Zia  ")["network"] == "Zia"
    s = client.get("/api/summary").json()
    assert s["connections"] == before["connections"]                     # yours untouched
    assert [(n["network"], n["connections"]) for n in s["networks"]] == [("", before["connections"]), ("Zia", 3)]

    snow = client.get("/api/check", params={"company": "Snowflake"}).json()
    assert snow["has_contact"] and snow["contact_count"] == 2
    assert {(h["company"], h["count"], h["via"]) for h in snow["listed_as"]} == {
        ("Snowflake", 1, "Zia"), ("Snowflake Inc.", 1, "Zia")}
    stripe = client.get("/api/check", params={"company": "Stripe"}).json()["listed_as"]
    assert [h["via"] for h in stripe] == ["", "Zia"]                    # yours first
    assert "Director" not in client.get("/api/check", params={"company": "Snowflake"}).text   # never who

    it = client.post("/api/internships", json={"company": "Snowflake", "title": "Software Engineer Intern",
                                               "url": "https://careers.snowflake.com/1"}).json()
    assert it["status"] == "waiting_for_referral"


def test_reimporting_replaces_only_that_persons_list(client):
    mine = client.get("/api/summary").json()["connections"]
    _import(client, ZIA, "Zia")
    _import(client, ZIA.replace(b"C,Three,https://x/3,,Stripe,Engineering Manager,03 Jan 2024\n", b""), "Zia")
    nets = {n["network"]: n["connections"] for n in client.get("/api/connections/networks").json()}
    assert nets == {"": mine, "Zia": 2}
    from app import routing
    assert routing.clean_network("mine") == routing.clean_network(" Me ") == ""


def test_removing_a_network(client):
    _import(client, ZIA, "Zia")
    assert client.delete("/api/connections/networks", params={"network": "Zia"}).json() == {"removed": 3}
    assert client.get("/api/check", params={"company": "Snowflake"}).json()["has_contact"] is False
    assert client.delete("/api/connections/networks", params={"network": "Zia"}).status_code == 404
    assert client.delete("/api/connections/networks", params={"network": ""}).status_code == 400   # yours stay


def test_retry_all(client):
    ids = []
    for n in (1, 2):
        it = client.post("/api/internships", json={"company": "Figma", "url": "https://jobs.example.com/%d" % n}).json()
        client.post(f"/api/internships/{it['id']}/status", json={"status": "needs_attention"})
        ids.append(it["id"])
    client.apply_calls.clear()
    assert client.post("/api/internships/retry-all").json() == {"queued": 2}
    assert client.apply_calls == ids
    rows = {i["id"]: i for i in client.get("/api/internships", params={"status": "applying"}).json()}
    assert all(rows[i]["referral_decided"] == 1 for i in ids)
    assert client.post("/api/internships/retry-all").json() == {"queued": 0}


def _have_playwright():
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    return True


@pytest.mark.skipif(not _have_playwright(), reason="playwright not installed")
def test_a_missing_browser_says_how_to_fix_it(tmp_path, monkeypatch):
    from tests.test_app import _add, _setup_for_bot
    applier, db = _setup_for_bot(tmp_path, monkeypatch, "auto")
    monkeypatch.setenv("CHROMIUM_PATH", str(tmp_path / "no-browser-here"))
    iid = _add(db, "https://boards.greenhouse.io/figma/jobs/1")
    asyncio.run(applier.run_application(iid))
    it = db.get_internship(iid)
    assert it["status"] == db.NEEDS_ATTENTION and it["error"] == applier.BROWSER_MISSING
    assert "playwright install chromium" in it["error"] and "Retry all" in it["error"]
