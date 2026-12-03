"""Handshake saved-search alerts: reading them, and routing their internships.

The alert below is built the way Handshake's are (checked against a real one):
each job is a click-tracking link wrapping company / title / "pay • type •
location", and the tracking token is compressed text whose `l=` parameter is
the real job address. All ids and names here are made up.
"""
import base64
import zlib
from collections import Counter
from urllib.parse import urlencode

from app import handshake as hs
from tests.conftest import make_email
from tests.test_newsletter import connect, filters, ready_to_apply

SCHOOL = "https://utdallas.joinhandshake.com"


def tracked(target: str, **extra) -> str:
    query = urlencode({"l": target, "user_id": "1", "job_alert_id": "7", "email_notification_id": "x", **extra})
    token = base64.urlsafe_b64encode(zlib.compress(query.encode())).decode().rstrip("=")
    return "https://email.notifications.joinhandshake.com/c/%s" % token


def job(company, title, meta, job_id):
    href = tracked("%s/job-search/%d?utm_campaign=job_alert_digest&utm_content=position_0&utm_medium=email"
                   % (SCHOOL, job_id))
    return ('<a href="%s"><table><tr><td><img src="https://cdn.example/logo.png" alt="%s logo"></td>'
            '<td><span>%s</span><br><span>%s</span><br><span>%s</span></td></tr></table></a>'
            % (href, company, company, title, meta))


ALERT = """<html><body>
<a href="%s"><img alt="Handshake"></a> <span>AB</span>
<h1>New matches for your saved search</h1>
%s
<a href="%s/postings?job.industries%%5B%%5D=1103">View more jobs like this</a>
<a href="%s">Manage email preferences</a> <a href="https://email.notifications.joinhandshake.com/u/abc">unsubscribe</a>
</body></html>""" % (
    tracked(SCHOOL), "\n".join([
        job("Figma", "Software Engineer Intern", "$45/hr • Internship • San Francisco, CA (Hybrid)", 101),
        job("Infosys", "Specialist Programmer", "$90K/yr • Full-Time • Raleigh, NC +2 (Onsite)", 102),
        job("Lockheed Martin", "Software Engineering Intern", "Internship • Fort Worth, TX (Onsite)", 103),
        job("Wipro", "Human Resources Intern", "$20/hr • Internship • Plano, TX (Onsite)", 104),
        job("Notion", "Data Science Co-op", "Co-op • New York, NY (Hybrid)", 105),
    ]), SCHOOL, tracked(SCHOOL + "/settings"))

MESSAGE = """<html><body><p>Naidelyn just messaged you about a job</p>
<a href="%s">View message</a></body></html>""" % tracked(SCHOOL + "/messages/1")


def test_reads_every_job_in_an_alert():
    jobs = hs.parse_alert(ALERT)
    assert [(j["company"], j["title"], j["job_type"]) for j in jobs] == [
        ("Figma", "Software Engineer Intern", "Internship"),
        ("Infosys", "Specialist Programmer", "Full-Time"),
        ("Lockheed Martin", "Software Engineering Intern", "Internship"),
        ("Wipro", "Human Resources Intern", "Internship"),
        ("Notion", "Data Science Co-op", "Co-op"),
    ]
    figma = jobs[0]
    assert figma["url"] == SCHOOL + "/job-search/101"              # read out of the tracker, utm_* dropped
    assert (figma["location"], figma["region"], figma["pay"]) == ("San Francisco, CA", "USA", "$45/hr")
    assert jobs[2]["pay"] is None and jobs[2]["location"] == "Fort Worth, TX"
    assert hs.not_an_internship(jobs[1]) == "Full-Time, not an internship"
    assert hs.not_an_internship(jobs[0]) is None and hs.not_an_internship(jobs[4]) is None


def test_other_handshake_emails_are_not_alerts():
    assert not hs.is_alert(MESSAGE) and hs.parse_alert(MESSAGE) == []
    assert not hs.is_alert(None)


def test_links_that_cannot_be_decoded_are_kept():
    odd = "https://email.notifications.joinhandshake.com/c/not-a-token"
    assert hs.job_link(odd) == odd
    assert hs.job_link("https://jobs.example.com/1?utm_source=x&id=2") == "https://jobs.example.com/1?id=2"
    private = tracked("http://127.0.0.1/admin")
    assert hs.job_link(private) == private                          # never swaps in a private address


def _alert(**kw):
    return make_email(html=ALERT, sender=hs.SENDER, name="Handshake",
                      subject='"Software intern": Figma - Software Engineer Intern and more', **kw)


def test_check_routes_handshake_internships(client, fake_gmail):
    srv = fake_gmail([
        _alert(days_ago=1),
        make_email(html=MESSAGE, sender=hs.SENDER, name="Naidelyn via Handshake", subject="IBM role", days_ago=1),
        _alert(days_ago=2, auth="fail", message_id="<spoof@x>"),
    ])
    connect(client)
    client.put("/api/gmail/filters", json=filters())
    ready_to_apply(client)

    r = client.post("/api/gmail/check").json()
    assert (r["new_emails"], r["listings"], r["matched"]) == (2, 5, 2)
    assert any('FROM "%s"' % hs.SENDER in cmd for cmd in srv.commands)

    emails = client.get("/api/newsletter/emails").json()
    assert {e["source"] for e in emails} == {"handshake"}            # the recruiter message isn't recorded
    real = next(e for e in emails if e["listings"])
    assert "couldn't confirm" in next(e for e in emails if not e["listings"])["note"]
    by = {l["company"]: l for l in real["listings"]}
    assert Counter(l["decision"] for l in real["listings"]) == {"routed": 2, "skipped": 3}
    assert by["Infosys"]["reason"] == "Full-Time, not an internship"
    assert by["Lockheed Martin"]["reason"] == "Lockheed Martin is a defense contractor"
    assert by["Wipro"]["reason"] == "Doesn't match your keywords"

    its = {i["company"]: i for i in client.get("/api/internships").json()}
    figma = its["Figma"]
    assert (figma["source"], figma["url"], figma["status"]) == ("handshake", SCHOOL + "/job-search/101", "applying")
    assert its["Notion"]["title"] == "Data Science Co-op"
    assert sorted(client.apply_calls) == sorted(i["id"] for i in its.values())

    # "Apply anyway" on a skipped Handshake job keeps its Handshake link (nothing to follow)
    listing = client.post("/api/newsletter/listings/%d/apply" % by["Wipro"]["id"]).json()
    assert listing["decision"] == "routed" and listing["url"] == SCHOOL + "/job-search/104"

    assert client.post("/api/gmail/check").json()["new_emails"] == 0     # each alert handled once


def test_handshake_alerts_can_be_turned_off(client, fake_gmail):
    srv = fake_gmail([_alert(days_ago=1)])
    connect(client)
    client.put("/api/gmail/filters", json={**filters(), "handshake": False})
    ready_to_apply(client)
    assert client.post("/api/gmail/check").json()["new_emails"] == 0
    assert not any(hs.SENDER in cmd for cmd in srv.commands)
    assert client.get("/api/gmail").json()["filters"]["handshake"] is False
