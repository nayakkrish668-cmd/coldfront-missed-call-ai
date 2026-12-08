import base64
import datetime
from types import SimpleNamespace

from conftest import utc

from automations import upkeep

CLIENT = "+14045550222"
OWNER = "+14045550111"


def make_client(env, live_at, routing=None):
    env.core.upsert_client(CLIENT, "Peach HVAC", "HVAC", OWNER, routing_mode=routing or env.core.ROUTING_CARRIER_FORWARD)
    with env.core.closing(env.core.get_db()) as conn:
        conn.execute("UPDATE clients SET created_at = ? WHERE twilio_number = ?", (env.core._iso(live_at), CLIENT))
        conn.commit()


def event(env, kind, at):
    with env.core.closing(env.core.get_db()) as conn:
        conn.execute("INSERT INTO client_events (client_number, kind, contact, detail, created_at) VALUES (?, ?, '', '', ?)",
                     (CLIENT, kind, env.core._iso(at)))
        conn.commit()


def test_watchdog_alerts_once_and_rearms(env):
    env.monkeypatch.setenv("WATCHDOG_ENABLED", "1")
    make_client(env, utc(2026, 11, 1))
    now = utc(2026, 12, 8, 15)
    for d in (6, 7, 9):
        event(env, "missed_call", now - datetime.timedelta(days=d))
    upkeep.run_jobs(now)
    upkeep.run_jobs(now + datetime.timedelta(hours=1))
    alerts = [m for m in env.sent if m.to == env.core.FORWARD_TO]
    assert len(alerts) == 1 and "forwarding may be off" in alerts[0].body
    event(env, "missed_call", now + datetime.timedelta(hours=2))
    assert upkeep.watchdog(env.core.get_client_row(CLIENT), now + datetime.timedelta(hours=3)) is False
    assert upkeep._proof(CLIENT)["watchdog_alerted_at"] is None


def test_watchdog_quiet_for_low_volume_or_off(env):
    make_client(env, utc(2026, 11, 1))
    now = utc(2026, 12, 8, 15)
    event(env, "missed_call", now - datetime.timedelta(days=6))
    upkeep.run_jobs(now)  # flag off
    env.monkeypatch.setenv("WATCHDOG_ENABLED", "1")
    upkeep.run_jobs(now)  # only 1 call in baseline
    assert not env.sent


def test_review_ask_day_30_once_with_numbers(env):
    env.monkeypatch.setenv("PROOF_REVIEW_ASK_ENABLED", "1")
    env.monkeypatch.setenv("COLDFRONT_REVIEW_LINK", "https://g.page/r/coldfront/review")
    make_client(env, utc(2026, 11, 5, 15))
    event(env, "missed_call", utc(2026, 11, 10))
    event(env, "missed_call", utc(2026, 11, 11))
    event(env, "appt_scheduled", utc(2026, 11, 11))
    upkeep.run_jobs(utc(2026, 11, 30, 16))  # day 25: too early
    assert not env.sent
    upkeep.run_jobs(utc(2026, 12, 7, 16))  # Mon 11 AM ET, day 32
    upkeep.run_jobs(utc(2026, 12, 7, 17))
    asks = [m for m in env.sent if m.to == OWNER]
    assert len(asks) == 1 and "caught 2 missed calls and booked 1 job" in asks[0].body
    assert "g.page/r/coldfront/review" in asks[0].body


def test_referral_text_after_first_booked_job_and_checkout_credit(env):
    env.monkeypatch.setenv("REFERRAL_TEXT_ENABLED", "1")
    env.monkeypatch.setenv("REFERRAL_LINK_BASE", "https://buy.stripe.com/launch")
    make_client(env, utc(2026, 11, 1))
    now = utc(2026, 12, 8, 16)
    upkeep.run_jobs(now)
    assert not env.sent
    event(env, "appt_scheduled", now)
    upkeep.run_jobs(now)
    upkeep.run_jobs(now)
    texts = [m for m in env.sent if m.to == OWNER]
    assert len(texts) == 1 and "client_reference_id=ref_" in texts[0].body and "$100 off" in texts[0].body
    code = upkeep.referral_code(CLIENT)
    upkeep.on_checkout_completed({"id": "cs_1", "client_reference_id": code}, "Ridge Heating", "", "")
    upkeep.on_checkout_completed({"id": "cs_1", "client_reference_id": code}, "Ridge Heating", "", "")
    krish = [m for m in env.sent if m.to == env.core.FORWARD_TO]
    assert len(krish) == 1 and "Ridge Heating" in krish[0].body and "Peach HVAC" in krish[0].body


def test_proof_page_and_case_study(env):
    make_client(env, utc(2026, 11, 1))
    event(env, "missed_call", utc(2026, 11, 10))
    seen = {}

    def create(**kw):
        seen["prompt"] = kw["messages"][0]["content"]
        return SimpleNamespace(content=[SimpleNamespace(type="text", text="Peach HVAC stopped losing calls")])
    env.monkeypatch.setattr(env.core, "ai_client", SimpleNamespace(messages=SimpleNamespace(create=create)))
    auth = {"Authorization": "Basic " + base64.b64encode(b"admin:admin-pass").decode()}
    page = env.client.post("/admin/proof", data={"client_number": CLIENT, "action": "case_study"}, headers=auth)
    body = page.get_data(as_text=True)
    assert "Case study drafted" in body and "stopped losing calls" in body
    assert "Missed calls caught: 1" in seen["prompt"]
