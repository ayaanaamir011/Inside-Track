"""Simplify's public internship list: reading it, choosing postings, the daily limit.

The list below is made up, with the same fields as the real listings.json.
"""
import time
from datetime import datetime, timedelta, timezone

import pytest

from app import simplify
from tests.test_newsletter import filters, ready_to_apply

DAY = 86400


def posting(pid, company, title, url, days_ago=1, locations=("San Francisco, CA",), terms=("Summer 2027",),
            degrees=("Bachelor's",), category="Software", active=True):
    return {"id": pid, "company_name": company, "title": title, "url": url, "locations": list(locations),
            "terms": list(terms), "degrees": list(degrees), "category": category, "active": active,
            "is_visible": True, "date_posted": int(time.time() - days_ago * DAY), "sponsorship": "Other",
            "source": "Simplify", "company_url": "", "date_updated": int(time.time())}


LIST = [
    posting("p1", "Figma", "Software Engineer Intern", "https://job-boards.greenhouse.io/figma/jobs/1"),
    posting("p2", "Notion", "Data Science Intern", "https://jobs.ashbyhq.com/notion/2/application",
            locations=("NYC",), category="AI/ML/Data"),
    posting("p3", "Stripe", "Software Engineering Intern", "https://stripe.com/jobs/3", locations=("Seattle, WA",)),
    posting("p4", "Samsung", "Software Development Engineer Intern",
            "https://sec.wd3.myworkdayjobs.com/Samsung_Careers/job/x_R1"),
    posting("p5", "Meta", "Research Scientist Intern", "https://www.metacareers.com/jobs/5", degrees=("PhD",)),
    posting("p6", "Shopify", "Software Engineer Intern", "https://job-boards.greenhouse.io/shopify/jobs/6",
            locations=("Toronto, ON, Canada",)),
    posting("p7", "Revolut", "Software Engineer Intern", "https://jobs.lever.co/revolut/7", locations=("London, UK",)),
    posting("p8", "Benchling", "Software Engineer Intern", "https://jobs.ashbyhq.com/benchling/8/application",
            terms=("Summer 2026",)),
    posting("p9", "Veeva", "Software Engineer Intern", "https://jobs.lever.co/veeva/9", days_ago=30),
    posting("p10", "Closed Co", "Software Engineer Intern", "https://jobs.lever.co/closed/10", active=False),
    posting("p11", "Zoox", "AI Engineering Intern", "https://jobs.lever.co/zoox/11", category="AI/ML/Data"),
]


@pytest.fixture()
def lst(monkeypatch):
    """Serve LIST as the downloaded list; `lst.changed = False` makes it answer "not modified"."""
    class Fake:
        data, changed, etags = LIST, True, []

        def __call__(self, etag=None):
            self.etags.append(etag)
            return (list(self.data), '"v1"') if self.changed else (None, etag)
    fake = Fake()
    monkeypatch.setattr(simplify, "download", fake)
    return fake


def ready(client, limit=30, **settings):
    client.put("/api/gmail/filters", json=filters())
    ready_to_apply(client)
    r = client.put("/api/simplify", json={"enabled": True, "daily_limit": limit, "account_sites": False, **settings})
    assert r.status_code == 200, r.text


def test_regions():
    assert simplify.region_of(["NYC"]) == simplify.region_of(["Remote in USA"]) == "USA"
    assert simplify.region_of(["Austin, TX"]) == "USA"
    assert simplify.region_of(["Toronto, ON, Canada"]) == "Canada"
    assert simplify.region_of(["London, UK"]) == "UK"
    assert simplify.region_of(["Bengaluru, Karnataka, India"]) == "India"
    assert simplify.region_of(["London, UK", "NYC"]) == "USA"                 # anywhere in the US counts
    assert simplify.region_of(["Remote"]) is None


def test_which_postings_are_skipped_and_why():
    by = {p["id"]: simplify.to_listing(p) for p in LIST}
    assert by["p1"]["skip_reason"] is None and by["p1"]["region"] == "USA" and by["p1"]["section"] == "Software"
    assert by["p4"]["skip_reason"].startswith("On Workday, which needs an account")
    assert simplify.to_listing(LIST[3], take_account_sites=True)["skip_reason"] is None
    assert by["p5"]["skip_reason"] == "For PhD students"
    assert by["p8"]["skip_reason"] == "For Summer 2026, a past term"
    many = posting("x", "A", "B", "https://a.example/1", locations=("NYC", "SF", "LA", "Austin, TX", "Dallas, TX"))
    assert simplify.to_listing(many)["location"] == "NYC; SF; LA +2 more"


def test_first_read_routes_this_weeks_matches(client, lst):
    ready(client)
    r = client.post("/api/simplify/sync")
    assert r.status_code == 200, r.text
    r = r.json()
    # p9 is too old for a first read and p10 is closed; the other 9 are this week's open postings.
    assert (r["new"], r["matched"], r["applying"], r["waiting"]) == (9, 4, 3, 1)

    its = {i["company"]: i for i in client.get("/api/internships").json()}
    assert set(its) == {"Figma", "Notion", "Stripe", "Zoox"}
    figma = its["Figma"]
    assert (figma["source"], figma["url"], figma["status"]) == (
        "simplify", "https://job-boards.greenhouse.io/figma/jobs/1", "applying")
    assert its["Stripe"]["status"] == "waiting_for_referral"              # you have a contact there
    assert sorted(client.apply_calls) == sorted(i["id"] for n, i in its.items() if n != "Stripe")

    batch = client.get("/api/newsletter/emails").json()[0]
    assert batch["source"] == "simplify" and batch["subject"] == "9 new internships on Simplify's list"
    why = {l["company"]: l["reason"] for l in batch["listings"]}
    assert why["Samsung"].startswith("On Workday")
    assert why["Meta"] == "For PhD students"
    assert why["Shopify"] == "Canada isn't one of your regions"
    assert why["Revolut"] == "UK isn't one of your regions"
    assert why["Benchling"] == "For Summer 2026, a past term"

    # Nothing is considered twice, and an unchanged list isn't downloaded again.
    assert client.post("/api/simplify/sync").json()["new"] == 0
    lst.changed = False
    assert client.post("/api/simplify/sync").json()["new"] == 0
    assert lst.etags[-1] == '"v1"'

    # A Workday posting can still be added by hand.
    samsung = next(l for l in batch["listings"] if l["company"] == "Samsung")
    added = client.post("/api/newsletter/listings/%d/apply" % samsung["id"]).json()
    assert added["decision"] == "routed"


def test_daily_limit_holds_the_rest_for_later_days(client, lst):
    ready(client, limit=2)
    r = client.post("/api/simplify/sync").json()
    assert (r["matched"], r["pending"]) == (4, 2)
    held = [l for l in client.get("/api/newsletter/emails").json()[0]["listings"] if l["decision"] == "pending"]
    assert len(held) == 2 and held[0]["reason"] == "Over today's limit of 2; click Apply to add it"

    lst.changed = False
    assert client.post("/api/simplify/sync").json()["new"] == 0
    assert len(client.get("/api/internships").json()) == 2                 # today's limit is used up

    from app import db
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
    with db.connect() as c:
        c.execute("UPDATE internships SET created_at=? WHERE source='simplify'", (yesterday,))
    client.post("/api/simplify/sync")                                     # a new day: the held ones go in
    assert len(client.get("/api/internships").json()) == 4
    reasons = {l["reason"] for l in client.get("/api/newsletter/emails").json()[0]["listings"]
               if l["decision"] == "routed"}
    assert "Added on a later day, within the daily limit" in reasons


def test_needs_setup_and_respects_switch_and_schedule(client, lst):
    r = client.post("/api/simplify/sync")
    assert r.status_code == 400 and "USA" in r.json()["detail"]
    ready(client)
    assert simplify.sync() is not None                                    # first background read is due
    assert simplify.sync() is None                                        # not again within 6 hours
    client.put("/api/simplify", json={"enabled": False, "daily_limit": 30, "account_sites": False})
    st = client.get("/api/simplify").json()
    assert st["settings"]["enabled"] is False and st["status"]["last_new"]["new"] == 9
    assert client.put("/api/simplify", json={"enabled": True, "daily_limit": 0}).status_code == 400
