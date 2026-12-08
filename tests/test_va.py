import base64
import datetime
from types import SimpleNamespace

from conftest import utc

from automations import va

SHOP = "+14045550444"


def log(env, when, answered="voicemail", outcome="no_answer", phone=SHOP, **kw):
    return va.log_call("Maria", "Peach HVAC", phone, when, answered, outcome, **kw)


def test_secret_shopper_line_voicemail_in_work_hours(env):
    # Tue Dec 8 2026, 2:14 PM Eastern = 19:14 UTC
    log(env, utc(2026, 12, 8, 19, 14))
    assert va.secret_shopper_line_for(SHOP, now=utc(2026, 12, 10, 15)) == \
        "We called your line Tuesday at 2:14 PM and it went to voicemail."
    assert va.secret_shopper_line_for(SHOP, now=utc(2026, 12, 9, 15)).startswith("We called your line yesterday at 2:14 PM")
    assert "on December 8" in va.secret_shopper_line_for(SHOP, now=utc(2026, 12, 20, 15))


def test_no_line_when_person_answered_or_after_hours_or_stale(env):
    log(env, utc(2026, 12, 8, 19, 14), answered="person", outcome="not_interested")
    assert va.secret_shopper_line_for(SHOP, now=utc(2026, 12, 10)) == ""
    other = "+14045550555"
    log(env, utc(2026, 12, 8, 23, 30), phone=other)  # 6:30 PM local: after hours
    assert va.secret_shopper_line_for(other, now=utc(2026, 12, 10)) == ""
    third = "+14045550666"
    log(env, utc(2026, 12, 8, 19), phone=third)
    assert va.secret_shopper_line_for(third, now=utc(2027, 1, 20)) == ""


def test_only_first_call_counts(env):
    log(env, utc(2026, 12, 8, 15), answered="person", outcome="callback")
    log(env, utc(2026, 12, 9, 15), answered="voicemail")
    assert va.secret_shopper_line_for(SHOP, now=utc(2026, 12, 10)) == ""


def test_demo_matching_exact_then_window_and_skips_krish(env):
    t1 = log(env, utc(2026, 12, 8, 15), answered="person", outcome="demo_tried")
    t2 = log(env, utc(2026, 12, 8, 16), answered="person", outcome="demo_tried", phone="+14045550777")
    t3 = log(env, utc(2026, 12, 8, 17), answered="person", outcome="demo_tried", phone="+14045550888")
    tries = [c for c in va.calls() if c["outcome"] == "demo_tried"]
    twilio = [
        {"sid": "A", "from": SHOP, "start": utc(2026, 12, 8, 15, 3), "duration": 40},
        {"sid": "B", "from": "+13125550000", "start": utc(2026, 12, 8, 16, 5), "duration": 30},  # owner's cell
        {"sid": "C", "from": env.core.FORWARD_TO, "start": utc(2026, 12, 8, 17, 2), "duration": 30},  # Krish testing
    ]
    m = va.match_demo_tries(tries, twilio)
    assert m[t1]["sid"] == "A" and m[t2]["sid"] == "B" and t3 not in m


def test_pay_summary_and_client_bonus(env):
    env.monkeypatch.setenv("DEMO_LINE_NUMBER", "+14045559999")
    log(env, utc(2026, 12, 8, 15), answered="person", outcome="demo_tried", email_captured="pat@peach.com")
    env.tw.calls.list.return_value = [SimpleNamespace(sid="CA1", from_=SHOP, start_time=utc(2026, 12, 8, 15, 4),
                                                      date_created=None, duration="45")]
    with env.core.closing(env.core.get_db()) as conn:
        conn.execute("INSERT INTO va_hours (va_name, work_date, hours, created_at) VALUES ('Maria', '2026-12-08', 10, 'x')")
        conn.commit()
    va.record_signup("+19995550000", "Peach HVAC, LLC", "PAT@peach.com", "cs_1")
    with env.core.closing(env.core.get_db()) as conn:
        conn.execute("UPDATE paid_signups SET created_at = ?", (env.core._iso(utc(2026, 12, 10, 12)),))
        conn.commit()
    s = va.pay_summary(datetime.date(2026, 12, 7))
    assert s["hours"] == 10 and len(s["matched"]) == 1 and len(s["clients"]) == 1
    assert s["total"] == 10 * 6 + 2 + 25
    assert "$87.00" in va.summary_text(s)


def test_va_login_is_separate_from_admin(env):
    env.monkeypatch.setenv("VA_USERNAME", "maria")
    env.monkeypatch.setenv("VA_PASSWORD", "s3cret")
    admin = base64.b64encode(b"admin:admin-pass").decode()
    vauth = base64.b64encode(b"maria:s3cret").decode()
    assert env.client.get("/va", headers={"Authorization": f"Basic {admin}"}).status_code == 401
    assert env.client.get("/admin/va-calls", headers={"Authorization": f"Basic {vauth}"}).status_code == 401
    resp = env.client.post("/va", headers={"Authorization": f"Basic {vauth}"}, data={
        "business": "Peach HVAC", "phone": "(404) 555-0444", "timezone": "America/New_York",
        "called_at": "2026-12-08T14:14", "answered": "voicemail", "outcome": "no_answer"})
    assert "Saved." in resp.get_data(as_text=True)
    row = va.calls()[0]
    assert row["phone"] == SHOP and row["called_at"].startswith("2026-12-08T19:14")


def test_va_page_off_without_credentials(env):
    assert env.client.get("/va").status_code == 401


def test_secret_shopper_csv(env):
    log(env, utc(2026, 12, 8, 19, 14), email_captured="=cmd()")
    admin = base64.b64encode(b"admin:admin-pass").decode()
    body = env.client.get("/admin/secret-shopper.csv", headers={"Authorization": f"Basic {admin}"}).get_data(as_text=True)
    assert body.splitlines()[0] == "phone,business,email,first_call_result,secret_shopper_line"
    assert "+14045550444,Peach HVAC,'=cmd()" in body


def test_checkout_records_signup_with_referral(env):
    va.on_checkout_completed({"id": "cs_9", "client_reference_id": "ref_abc"}, "Shop", "+14045550000", "a@b.co")
    va.on_checkout_completed({"id": "cs_9", "client_reference_id": "ref_abc"}, "Shop", "+14045550000", "a@b.co")
    with env.core.closing(env.core.get_db()) as conn:
        rows = conn.execute("SELECT * FROM paid_signups").fetchall()
    assert len(rows) == 1 and rows[0]["referral_code"] == "ref_abc"
