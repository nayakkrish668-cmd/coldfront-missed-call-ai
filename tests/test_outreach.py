import base64
import datetime

from conftest import utc

from automations import base, outreach, va


def test_find_email_prefers_own_domain(env, monkeypatch):
    class R:
        headers = {"Content-Type": "text/html"}
        def __init__(self, body): self.body = body
        def read(self, n=None): return self.body.encode()
        def __enter__(self): return self
        def __exit__(self, *a): return False
    monkeypatch.setattr(outreach.urllib.request, "urlopen",
                        lambda req, timeout=10: R("<a href='mailto:info@peachhvac.com'>x</a> wix@sentry.io bob@gmail.com"))
    assert outreach.find_email("https://www.peachhvac.com/") == "info@peachhvac.com"
    assert outreach.find_email("not a url") == ""


def test_pull_dedupes_and_stores(env, monkeypatch):
    page = {"places": [
        {"id": "p1", "displayName": {"text": "Peach HVAC"}, "nationalPhoneNumber": "(404) 555-0444",
         "websiteUri": "https://peach.com", "formattedAddress": "Atlanta", "businessStatus": "OPERATIONAL"},
        {"id": "p2", "displayName": {"text": "Closed Co"}, "businessStatus": "CLOSED_PERMANENTLY"},
    ]}
    monkeypatch.setenv("OUTREACH_METROS", "Atlanta, GA")
    monkeypatch.setattr(outreach, "places_search", lambda q, t="": page)
    monkeypatch.setattr(outreach, "find_email", lambda w: "info@peach.com")
    assert outreach.pull_leads() == 1
    assert outreach.pull_leads() == 0


def test_push_waits_for_va_call_and_merges_line(env, monkeypatch):
    monkeypatch.setenv("INSTANTLY_CAMPAIGN_ID", "camp")
    outreach.add_lead("Peach HVAC", "4045550444", "info@peach.com", metro="Atlanta, GA")
    outreach.add_lead("Called Off", "4045550555", "x@called.com", metro="Atlanta, GA")
    outreach.add_lead("Unsub Co", "4045550666", "gone@unsub.com", metro="Atlanta, GA")
    base.add_unsubscribe("gone@unsub.com")
    va.log_call("Maria", "Called Off", "4045550555", utc(2026, 12, 8, 15), "person", "dnc")
    now = utc(2026, 12, 8, 21)
    # Fresh lead, not called yet, within the wait: not due.
    assert outreach.leads_due(now) == []
    va.log_call("Maria", "Peach HVAC", "4045550444", utc(2026, 12, 8, 19, 14), "voicemail", "no_answer")
    sent = []
    monkeypatch.setattr(base, "instantly", lambda m, p, b: sent.append(b) or {"leads_uploaded": 1})
    assert outreach.push_due(now) == 1
    body = sent[0]
    assert body["campaign_id"] == "camp" and body["skip_if_in_workspace"] is True
    lead = body["leads"][0]
    assert lead["email"] == "info@peach.com"
    assert lead["custom_variables"]["secret_shopper_line"] == "We called your line today at 2:14 PM and it went to voicemail."
    assert outreach.leads_due(now) == []


def test_uncalled_lead_goes_after_wait_without_line(env, monkeypatch):
    outreach.add_lead("Quiet HVAC", "4045550777", "q@quiet.com")
    later = base.utcnow() + datetime.timedelta(days=4)
    due = outreach.leads_due(later)
    assert [d["email"] for d in due] == ["q@quiet.com"]


def test_jobs_respect_flags(env, monkeypatch):
    called = []
    monkeypatch.setattr(outreach, "pull_leads", lambda: called.append("pull") or 0)
    monkeypatch.setattr(outreach, "push_due", lambda now: called.append("push") or 0)
    monday_9am = utc(2026, 12, 7, 14)
    outreach.run_jobs(monday_9am)
    assert called == []
    monkeypatch.setenv("OUTREACH_LEAD_PULL_ENABLED", "1")
    monkeypatch.setenv("OUTREACH_SEND_ENABLED", "1")
    outreach.run_jobs(monday_9am)
    outreach.run_jobs(monday_9am)
    assert called == ["pull", "push"]


def test_csv_import_and_call_list(env, monkeypatch):
    admin = base64.b64encode(b"admin:admin-pass").decode()
    import io
    data = {"csv": (io.BytesIO(b"business,phone,email,website,metro\nPeach HVAC,4045550444,info@peach.com,https://peach.com,Atlanta\n"), "leads.csv")}
    resp = env.client.post("/admin/outreach", data=data, content_type="multipart/form-data",
                           headers={"Authorization": f"Basic {admin}"})
    assert "Imported 1 new leads" in resp.get_data(as_text=True)
    assert [r["business"] for r in outreach.call_list()] == ["Peach HVAC"]
    va.log_call("Maria", "Peach HVAC", "4045550444", utc(2026, 12, 8, 15), "person", "callback")
    assert outreach.call_list() == []


def test_trades_default_and_legacy(env, monkeypatch):
    assert outreach.trades() == [("hvac", "HVAC contractor"), ("plumbing", "plumber")]
    monkeypatch.setenv("OUTREACH_TRADE_QUERY", "HVAC company")
    assert outreach.trades() == [("hvac", "HVAC company")]
    monkeypatch.setenv("OUTREACH_TRADES", "plumbing=plumbing contractor")
    assert outreach.trades() == [("plumbing", "plumbing contractor")]


def test_pull_splits_across_trades_and_tags(env, monkeypatch):
    monkeypatch.setenv("OUTREACH_METROS", "Atlanta, GA")
    queries = []

    def fake_search(q, t=""):
        queries.append(q)
        kind = "hvac" if q.startswith("HVAC") else "plumb"
        return {"places": [{"id": f"{kind}{i}", "displayName": {"text": f"{kind} {i}"},
                            "nationalPhoneNumber": f"(404) 555-{'1' if kind == 'hvac' else '2'}{i:03d}",
                            "businessStatus": "OPERATIONAL"} for i in range(10)]}
    monkeypatch.setattr(outreach, "places_search", fake_search)
    monkeypatch.setattr(outreach, "find_email", lambda w: "")
    assert outreach.pull_leads(limit=10) == 10
    assert queries[0] == "HVAC contractor in Atlanta, GA" and "plumber in Atlanta, GA" in queries
    with base.db() as conn:
        counts = {r["trade"]: r["n"] for r in conn.execute("SELECT trade, COUNT(*) AS n FROM outreach_leads GROUP BY trade")}
    assert counts == {"hvac": 5, "plumbing": 5}


def test_push_uses_trade_campaign_and_holds_trade_without_one(env, monkeypatch):
    monkeypatch.setenv("INSTANTLY_CAMPAIGN_ID", "hvac-camp")
    outreach.add_lead("Peach HVAC", "", "info@peach.com", metro="Atlanta, GA")
    outreach.add_lead("Drip Plumbing", "", "hi@drip.com", metro="Tampa, FL", trade="plumbing")
    sent = []
    monkeypatch.setattr(base, "instantly", lambda m, p, b: sent.append(b) or {"leads_uploaded": len(b["leads"])})
    now = base.utcnow()
    # No plumbing campaign yet: only the HVAC lead goes, plumbing waits.
    assert outreach.push_due(now) == 1
    assert [(b["campaign_id"], b["leads"][0]["custom_variables"]["trade"]) for b in sent] == [("hvac-camp", "hvac")]
    assert [d["email"] for d in outreach.leads_due(now)] == ["hi@drip.com"]
    monkeypatch.setenv("INSTANTLY_CAMPAIGN_ID_PLUMBING", "plumb-camp")
    assert outreach.push_due(now) == 1
    assert sent[-1]["campaign_id"] == "plumb-camp"
    assert sent[-1]["leads"][0]["custom_variables"]["trade"] == "plumbing"


def test_existing_table_gets_trade_column(env):
    with base.db() as conn:
        conn.execute("DROP TABLE outreach_leads")
        conn.execute("CREATE TABLE outreach_leads (id INTEGER PRIMARY KEY AUTOINCREMENT, place_id TEXT UNIQUE, "
                     "business TEXT NOT NULL, phone TEXT, email TEXT, website TEXT, address TEXT, metro TEXT, "
                     "rating REAL, review_count INTEGER, source TEXT NOT NULL, status TEXT NOT NULL, pushed_at TEXT, "
                     "error TEXT, created_at TEXT NOT NULL)")
        conn.execute("INSERT INTO outreach_leads (business, source, status, created_at) VALUES ('Old', 'csv', 'ready', '2026-12-01T00:00:00+00:00')")
        conn.commit()
    outreach.init_db()
    with base.db() as conn:
        assert conn.execute("SELECT trade FROM outreach_leads").fetchone()[0] == "hvac"
