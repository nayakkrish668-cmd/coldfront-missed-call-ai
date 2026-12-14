import base64

from automations import lead_score as ls
from automations import outreach

ADMIN = {"Authorization": "Basic " + base64.b64encode(b"admin:admin-pass").decode()}


def place(pid, name, reviews=80, rating=4.6, site="https://peachhvac.com", revs=None, addr=None, **kw):
    p = {"id": pid, "displayName": {"text": name}, "nationalPhoneNumber": "(404) 555-0" + pid[-3:].zfill(3),
         "websiteUri": site, "formattedAddress": addr or "12 Main St, Marietta, GA 30060, USA", "rating": rating,
         "userRatingCount": reviews, "businessStatus": "OPERATIONAL", "reviews": revs or []}
    p.update(kw)
    return p


def review(text, stars):
    return {"rating": stars, "text": {"text": text}, "relativePublishTimeDescription": "2 months ago"}


HOME = """<html><body><a href="/about-us">About</a><a href="/contact">Contact</a>
<p>Family owned since 1998.</p><script src="https://cdn.example/analytics.js"></script></body></html>"""
ABOUT = "<html><body><h2>Meet Mike Johnson, Owner</h2><p>Mike Johnson founded the company.</p></body></html>"
CONTACT = ("<html><body><a href='mailto:info@peachhvac.com'>info@peachhvac.com</a> "
           "<a href='mailto:mike@peachhvac.com'>email Mike</a> wix@sentry.io</body></html>")


def fake_fetch(pages):
    def fetch(url):
        for k, v in pages.items():
            if url.rstrip("/") == k.rstrip("/"):
                return v
        raise OSError("404")
    return fetch


def test_skip_rules():
    assert ls.skip_reason(place("p1", "Peach HVAC")) == ""
    assert ls.skip_reason(place("p2", "Peach HVAC", reviews=12)) == "under 20 reviews"
    assert ls.skip_reason(place("p3", "Peach HVAC", reviews=900)) == "over 300 reviews"
    assert ls.skip_reason(place("p4", "One Hour Heating & Air Conditioning of Marietta")) == "franchise or chain"
    assert ls.skip_reason(place("p5", "ARS / Rescue Rooter Atlanta")) == "franchise or chain"
    assert ls.skip_reason(place("p6", "Mars Heating and Air")) == ""  # not ARS
    assert ls.skip_reason(place("p7", "Johnstone Supply")) == "supply house, not a contractor"
    assert ls.skip_reason(place("p8", "Peach HVAC", nationalPhoneNumber="")) == "no phone"
    assert ls.skip_reason(place("p9", "Peach HVAC", addr="1 Rd, Chattanooga, TN 37401, USA"), "GA") == "outside the state"


def test_review_pain_ignores_five_star_praise():
    hits = ls.review_pain([
        review("Left a voicemail and they called me back in 10 minutes!", 5),
        review("Called three times and they never called me back. Went with someone else.", 1),
        review("Good work but it went to voicemail twice before I got someone.", 4),
        review("Tech didn't answer my questions about the filter.", 3),
        review("Great job.", 2),
    ])
    assert [(h["label"], h["weight"]) for h in hits] == [("never_called_back", 1.0), ("voicemail", 0.5)]
    assert "never called me back" in hits[0]["snippet"]


def test_review_pain_phrases():
    labels = [h["label"] for h in ls.review_pain([
        review("Nobody answers the phone at this place.", 2),
        review("I couldn't get through to anyone for two days.", 1),
        review("They didn't get back to me after the estimate.", 3),
    ])]
    assert labels == ["no_answer", "unreachable", "never_called_back"]


def test_enrich_finds_owner_email_and_scores():
    fetch = fake_fetch({"https://peachhvac.com": HOME, "https://peachhvac.com/about-us": ABOUT,
                        "https://peachhvac.com/contact": CONTACT})
    p = place("p1", "Peach HVAC, LLC", revs=[review("Called and called, no one picks up the phone.", 2)])
    lead = ls.enrich(p, "Atlanta, GA", fetch)
    assert lead["owner"] == "Mike Johnson"
    assert lead["owner_source"].endswith("/about-us")
    assert (lead["email"], lead["email_kind"]) == ("mike@peachhvac.com", "owner")
    assert lead["site"]["chat"] == "" and lead["site"]["booking"] == ""
    assert lead["site"]["owner_run"] == "family owned"
    # pain 30 + size 15 + no chat 10 + no booking 10 + no answering 5 + owner-run 5 + owner email 15 + rating 5
    assert lead["score"] == 95
    assert lead["first_line"].startswith("Saw a Google review for Peach HVAC where a customer said nobody picked up")
    assert lead["city"] == "Marietta"


def test_site_with_chat_and_booking_scores_lower_and_hook_falls_back():
    home = ('<html><script src="https://widget.podium.com/x.js"></script>'
            '<a href="https://book.housecallpro.com/peach">Book online</a> info@peachhvac.com</html>')
    lead = ls.enrich(place("p1", "Peach HVAC"), "Atlanta, GA", fake_fetch({"https://peachhvac.com": home}))
    assert lead["site"]["chat"] == "podium"
    assert lead["site"]["booking"]
    assert lead["email"] == "info@peachhvac.com" and lead["email_kind"] == "business"
    assert "no live chat" not in lead["reasons"]
    assert lead["first_line"].startswith("With 80 Google reviews you're clearly busy in Marietta")
    phone_only = ls.enrich(place("p2", "Peach HVAC"), "Atlanta, GA", fake_fetch({"https://peachhvac.com": "<p>Call us</p>"}))
    assert "only way to reach you is the phone" in phone_only["first_line"]
    assert phone_only["score"] > lead["score"]


def test_cloudflare_protected_email_and_owner_from_review():
    # "bob@peachhvac.com" xor 0x2a
    enc = "2a" + "".join(f"{ord(c) ^ 0x2a:02x}" for c in "bob@peachhvac.com")
    home = f'<a class="__cf_email__" data-cfemail="{enc}">[email protected]</a>'
    p = place("p1", "Peach HVAC", revs=[review("Bob, the owner, came out himself on a Sunday.", 5)])
    lead = ls.enrich(p, "Atlanta, GA", fake_fetch({"https://peachhvac.com": home}))
    assert lead["email"] == "bob@peachhvac.com"
    assert lead["owner"] == "Bob" and lead["owner_source"] == "Google review (first name only)"
    assert lead["email_kind"] == "owner"


def test_dead_website_still_scored():
    lead = ls.enrich(place("p1", "Peach HVAC"), "Atlanta, GA", fake_fetch({}))
    assert lead["site"]["checked"] is False
    assert "website not checked" in lead["reasons"] and "no email found" in lead["reasons"]


def test_collect_places_pages_and_budget():
    calls = []

    def http(method, url, body, headers):
        calls.append(body["textQuery"])
        n = len(calls)
        return {"places": [{"id": f"x{n}-{i}"} for i in range(20)], "nextPageToken": "t" if n % 3 else ""}

    places, used = ls.collect_places("Atlanta, GA", "key", max_searches=5, http=http)
    assert used == 5 and len(places) == 100
    assert calls[:4] == ["HVAC contractor in Atlanta, GA"] * 3 + ["HVAC contractor in Marietta, GA"]


def test_collect_stops_paging_when_results_repeat():
    def http(method, url, body, headers):
        return {"places": [{"id": f"same-{i}"} for i in range(20)], "nextPageToken": "t"}
    places, used = ls.collect_places("Atlanta, GA", "key", max_searches=10, http=http)
    assert len(places) == 20
    assert used == 10  # one search per town once pages stop adding shops


def test_run_saves_ranked_leads_and_import(env, monkeypatch):
    monkeypatch.setattr(env.core, "GOOGLE_PLACES_API_KEY", "key")
    data = {"places": [
        place("p1", "Quiet Air", site=""),
        place("p2", "Peach HVAC", revs=[review("never called me back", 1)]),
        place("p3", "Service Experts Heating & Air"),
    ]}
    fetch = fake_fetch({"https://peachhvac.com": CONTACT})
    run_id, why = ls.start_run("Atlanta, GA", 1, background=False, http=lambda *a: data, fetch=fetch)
    assert why == ""
    leads = ls.run_leads(run_id)
    assert [l["business"] for l in leads] == ["Peach HVAC", "Quiet Air"]
    assert leads[0]["rank"] == 1 and leads[0]["email"] == "mike@peachhvac.com"
    resp = env.client.get(f"/admin/leads/scored.csv?run={run_id}", headers=ADMIN)
    assert resp.status_code == 200 and "Peach HVAC" in resp.get_data(as_text=True)
    page = env.client.get("/admin/leads/scored", headers=ADMIN).get_data(as_text=True)
    assert "franchise or chain: 1" in page and "searches used this month: 1" in page
    assert ls.import_top(run_id, 10) == 1  # Quiet Air has no email
    with ls.base.db() as conn:
        row = conn.execute("SELECT * FROM outreach_leads").fetchone()
    assert row["business"] == "Peach HVAC" and row["source"] == "scored" and row["status"] == "ready"
    assert ls.import_top(run_id, 10) == 0
    assert outreach.leads_due  # outreach untouched


def test_monthly_cap_blocks_run(env, monkeypatch):
    monkeypatch.setenv("LEAD_SCORE_MONTHLY_SEARCHES", "100")
    run_id, why = ls.start_run("Atlanta, GA", 120, background=False, http=lambda *a: {})
    assert run_id == 0 and "free searches" in why
    assert ls.start_run("Nowhere, ZZ", 1, background=False)[0] == 0


def test_missing_key_marks_run_failed(env, monkeypatch):
    monkeypatch.setattr(env.core, "GOOGLE_PLACES_API_KEY", "")
    run_id, _ = ls.start_run("Atlanta, GA", 1, background=False)
    with ls.base.db() as conn:
        row = conn.execute("SELECT * FROM lead_score_runs WHERE id = ?", (run_id,)).fetchone()
    assert row["status"] == "failed" and "GOOGLE_PLACES_API_KEY" in row["error"]


def test_other_trades_and_suppliers_skipped():
    other = "other trade, not HVAC"
    for name in ["Raymond's Roofing LLC", "Compass Electric", "Delta Wye Electrical Solutions",
                 "AJ Certified Plumbing", "Potate's Douglasville Appliance", "Billy's Handyman Services LLC",
                 "JustFixToday - Handyman Services | AC Repair", "Disaster Recovery Specialists",
                 "Integrity Air and Home Inspection of Metro Atlanta"]:
        assert ls.skip_reason(place("p1", name)) == other, name
    assert ls.skip_reason(place("p2", "Peach Services", primaryType="electrician")) == other
    for name in ["Home Run Heating, Cooling and Electrical", "HVAC Guyz & Plumbing Inc",
                 "Forsyth Appliance Heating & Air", "A Plus Heating Cooling & Remodeling LLC",
                 "Peach Services", "Scarangello Heating, AC & Plumbing"]:
        assert ls.skip_reason(place("p3", name)) == "", name
    supply = "supply house, not a contractor"
    assert ls.skip_reason(place("p4", "Mingledorff's - Conyers")) == supply
    assert ls.skip_reason(place("p5", "Cumming MEC", site="https://www.mingledorffs.com/")) == supply
    assert ls.skip_reason(place("p6", "Price Industries Inc.")) == supply


def test_titles_are_not_owner_names():
    for bad in ["Senior Vice", "Electrician Direct", "Forsyth County", "General Manager"]:
        assert not ls._ok_name(bad, "Peach HVAC"), bad
    assert ls._ok_name("Rusty Moses", "Oak Hill Heating")


def test_vendor_email_dropped_and_shop_email_kept():
    pages = {"https://peachhvac.com": "support@allcontractormarketing.com info@www.thompsongo.com"}
    assert ls.pick_email(pages, "https://peachhvac.com", "")[0] == ""
    pages["https://peachhvac.com/contact"] = "peachhvac@gmail.com"
    assert ls.pick_email(pages, "https://peachhvac.com", "")[:2] == ("peachhvac@gmail.com", "personal")


def test_same_phone_kept_once():
    a = place("p1", "AAAC Service Heating and Air", reviews=40)
    b = place("p2", "AAAC Service Heating and Air", reviews=37, nationalPhoneNumber=a["nationalPhoneNumber"])
    leads, skipped = ls.score_places([a, b], "Atlanta, GA", fetch=fake_fetch({}))
    assert len(leads) == 1 and skipped["same shop listed twice"] == 1


def test_slow_websites_cannot_hold_up_a_run(monkeypatch):
    import time as _time
    monkeypatch.setattr(ls, "SITES_SECONDS", 0.3)

    def slow(url):
        _time.sleep(2)
        return ""
    t0 = _time.monotonic()
    leads, _ = ls.score_places([place("p1", "Peach HVAC")], "Atlanta, GA", fetch=slow, workers=1)
    assert _time.monotonic() - t0 < 1.5
    assert len(leads) == 1 and "no website" not in leads[0]["reasons"]


def test_dead_run_stops_blocking_new_runs(env, monkeypatch):
    from automations import base
    old = base.iso(base.utcnow() - __import__("datetime").timedelta(minutes=45))
    with base.db() as conn:
        conn.execute("INSERT INTO lead_score_runs (metro, status, searches, started_at) VALUES (?, ?, ?, ?)",
                     ("Orlando, FL", "checking websites", 52, old))
        conn.commit()
    monkeypatch.setattr(ls, "execute_run", lambda *a, **k: None)
    run_id, err = ls.start_run("Charlotte, NC", 10, background=False)
    assert err == "" and run_id
    with base.db() as conn:
        assert conn.execute("SELECT status FROM lead_score_runs WHERE metro = 'Orlando, FL'").fetchone()[0] == "failed"
    # a run that just started still blocks
    run2, err2 = ls.start_run("Tampa, FL", 10, background=False)
    assert run2 == 0 and "already going" in err2


def test_new_metros_search_in_their_own_state():
    for metro in ("Nashville, TN", "Birmingham, AL", "Raleigh, NC", "Columbia, SC", "Savannah, GA", "Charleston, SC",
                  "Greenville, SC", "Knoxville, TN", "Chattanooga, TN", "Huntsville, AL", "Greensboro, NC",
                  "Augusta, GA", "Macon, GA", "Montgomery, AL", "Wilmington, NC", "Asheville, NC",
                  "Myrtle Beach, SC", "Columbus, GA", "Mobile, AL", "Fayetteville, NC", "Athens, GA",
                  "Florence, SC"):
        assert metro in ls.METRO_TOWNS and len(ls.METRO_TOWNS[metro]) >= 10
    calls = []

    def http(method, url, body, headers):
        calls.append(body["textQuery"])
        return {}
    ls.collect_places("Columbia, SC", "key", max_searches=3, http=http)
    assert calls == ["HVAC contractor in Columbia, SC", "HVAC contractor in Lexington, SC", "HVAC contractor in Irmo, SC"]


def test_big_pages_are_cut_short(monkeypatch):
    class Body:
        headers = {"Content-Type": "text/html"}

        def __init__(self):
            self.sent = 0

        def read(self, n):
            if self.sent > 5_000_000:
                return b""
            self.sent += n
            return b"a" * n

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False
    monkeypatch.setattr(ls.urllib.request, "urlopen", lambda req, timeout=10: Body())
    assert len(ls._get("https://big.example")) <= ls.PAGE_BYTES


def test_website_checks_stay_few_at_a_time():
    import inspect
    assert ls.SITE_WORKERS <= 3
    assert inspect.signature(ls.score_places).parameters["workers"].default == ls.SITE_WORKERS


def test_long_base64_in_a_page_scans_fast():
    import time
    blob = "<img src='data:image/png;base64," + "QUJD" * 100_000 + "'>" + "x" * 300_000
    page = "<html><body>" + blob + "<a href='mailto:mike@peachhvac.com'>Mike</a></body></html>"
    start = time.monotonic()
    found = ls.emails_on({"https://peachhvac.com": page})
    assert time.monotonic() - start < 2
    assert found[0][0] == "mike@peachhvac.com"
