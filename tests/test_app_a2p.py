"""App-level tests for per-client A2P registration: onboarding, held texts,
the client form, policy pages and the admin page. Twilio and Stripe are
mocked; nothing real is registered, bought or charged."""

import base64
import datetime
import os
import sqlite3
import tempfile
from unittest.mock import MagicMock, Mock

import pytest

for mod in ("flask", "twilio", "anthropic", "stripe"):
    pytest.importorskip(mod)

_tmp = tempfile.mkdtemp()
os.environ.update({
    "DB_PATH": os.path.join(_tmp, "test.db"),
    "SCHEDULER_ENABLED": "0",
    "PUBLIC_BASE_URL": "https://app.example",
    "TWILIO_NUMBER": "+17065550000",
    "FORWARD_TO": "+19125550000",
    "ADMIN_USERNAME": "admin",
    "ADMIN_PASSWORD": "test-password",
})
for var in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN", "ANTHROPIC_API_KEY", "STRIPE_SECRET_KEY"):
    os.environ.pop(var, None)

import a2p  # noqa: E402
import app as appmod  # noqa: E402

CLIENT = "+14045550100"
CUSTOMER = "+19125550101"
GOOD_FORM = {
    "legal_name": "Peach State Plumbing LLC", "business_type": "Limited Liability Corporation",
    "ein": "123456789", "industry": "CONSTRUCTION", "website_url": "https://peachstateplumbing.example",
    "street": "100 Main St", "city": "Statesboro", "state": "GA", "postal_code": "30458",
    "rep_first_name": "Pat", "rep_last_name": "Lee", "rep_email": "pat@peachstateplumbing.example",
    "rep_phone": "9125550101", "rep_title": "Owner", "rep_position": "CEO", "confirm": "1",
}
AUTH = {"Authorization": "Basic " + base64.b64encode(b"admin:test-password").decode()}


@pytest.fixture
def tw(monkeypatch):
    with sqlite3.connect(os.environ["DB_PATH"]) as conn:
        for table in ("client_registrations", "clients", "scheduled_messages", "sms_consent", "messages",
                      "processed_webhooks", "client_events", "onboarding_threads"):
            conn.execute(f"DELETE FROM {table}")
    appmod._endpoint_hits.clear()
    mock = MagicMock()
    monkeypatch.setattr(appmod, "twilio_client", mock)
    monkeypatch.setattr(appmod, "A2P_ISV_ENABLED", True)
    monkeypatch.setattr(appmod, "TWILIO_PRIMARY_CUSTOMER_PROFILE_SID", "BU_PRIMARY")
    monkeypatch.setattr(appmod, "A2P_ISV_EMAIL", "isv@coldfront.example")
    return mock


@pytest.fixture
def web():
    return appmod.app.test_client()


def add_client(status=a2p.AWAITING_DETAILS, subscription_id=None):
    appmod.upsert_client(CLIENT, "Peach State Plumbing", "plumbing", CUSTOMER,
                         subscription_id=subscription_id, routing_mode=appmod.ROUTING_CARRIER_FORWARD)
    appmod.a2p_store.create(CLIENT, "Peach State Plumbing", "plumbing", CUSTOMER)
    if status != a2p.AWAITING_DETAILS:
        appmod.a2p_store.update(CLIENT, status=status)


def sent_to(tw, number):
    return [c.kwargs["body"] for c in tw.messages.create.call_args_list if c.kwargs.get("to") == number]


# ---------------------------------------------------------------- holding texts

def test_send_sms_held_until_approved(tw):
    add_client()
    assert appmod.send_sms("+19125550199", "hello", CLIENT) is False
    tw.messages.create.assert_not_called()
    # ColdFront's own number is never held.
    assert appmod.send_sms(CUSTOMER, "hello", appmod.TWILIO_NUMBER) is True
    appmod.a2p_store.update(CLIENT, status=a2p.APPROVED)
    assert appmod.send_sms("+19125550199", "hello", CLIENT) is True
    assert tw.messages.create.call_count == 2


def test_legacy_client_without_registration_still_texts(tw):
    appmod.upsert_client("+14045550111", "Old Client", "hvac", CUSTOMER)
    assert appmod.send_sms("+19125550199", "hello", "+14045550111") is True


def test_inbound_text_gets_no_reply_while_pending(tw, web, monkeypatch):
    add_client()
    monkeypatch.setattr(appmod, "request_validator", Mock(validate=Mock(return_value=True)))
    monkeypatch.setattr(appmod, "ai_reply", Mock(side_effect=AssertionError("AI should not run")))
    resp = web.post("/sms", data={"From": "+19125550199", "To": CLIENT, "Body": "need a plumber", "MessageSid": "SM1"})
    assert resp.status_code == 200
    assert b"<Message>" not in resp.data
    resp = web.post("/sms", data={"From": "+19125550199", "To": CLIENT, "Body": "STOP", "MessageSid": "SM2"})
    assert b"<Message>" not in resp.data
    assert appmod.is_opted_out("+19125550199")


def test_missed_call_text_held_while_pending(tw):
    add_client()
    appmod.send_missed_call_text("+19125550199", appmod.resolve_client(CLIENT))
    tw.messages.create.assert_not_called()


def test_scheduled_messages_wait_for_approval(tw):
    add_client()
    now = appmod._utcnow()
    quote = appmod.schedule_message(CLIENT, "+19125550199", "quote_followup_1", "Following up on your quote",
                                    now - datetime.timedelta(minutes=1))
    remind = appmod.schedule_message(CLIENT, "+19125550199", "appt_reminder_24h", "Reminder",
                                     now - datetime.timedelta(minutes=1))
    assert appmod.run_due_messages(now) == 0
    tw.messages.create.assert_not_called()
    with sqlite3.connect(os.environ["DB_PATH"]) as conn:
        rows = dict(conn.execute("SELECT id, status FROM scheduled_messages").fetchall())
    assert rows[quote] == "pending"
    assert rows[remind] == "skipped_a2p_pending"


# ---------------------------------------------------------------- onboarding

def _provisioning_mocks(tw):
    tw.lookups.v2.phone_numbers.return_value.fetch.return_value = Mock(valid=True)
    tw.available_phone_numbers.return_value.local.list.return_value = [Mock(phone_number=CLIENT)]
    tw.incoming_phone_numbers.create.return_value = Mock(phone_number=CLIENT, sid="PN1")


def test_onboarding_registers_client_and_holds_trial(tw, monkeypatch):
    _provisioning_mocks(tw)
    hold, extend = Mock(), Mock()
    monkeypatch.setattr(appmod, "hold_trial_for_registration", hold)
    monkeypatch.setattr(appmod, "extend_trial_to_full_term", extend)
    thread = {"business": "Peach State Plumbing", "subscription_id": "sub_1", "tier": "Starter ($397/mo)"}
    appmod.complete_onboarding(CUSTOMER, thread, {"trade": "plumbing", "forward_to": "9125550101",
                                                  "business_phone": "9125550102"})

    reg = appmod.a2p_store.get(CLIENT)
    assert reg["status"] == a2p.AWAITING_DETAILS
    assert reg["contact_phone"] == CUSTOMER
    tw.messaging.v1.services.return_value.phone_numbers.create.assert_not_called()  # not on the shared service
    hold.assert_called_once_with("sub_1", "Peach State Plumbing")
    extend.assert_not_called()
    texts = " ".join(sent_to(tw, CUSTOMER))
    assert "https://app.example/register/" in texts
    assert "trial starts that day" in texts


def test_onboarding_unchanged_when_switched_off(tw, monkeypatch):
    monkeypatch.setattr(appmod, "A2P_ISV_ENABLED", False)
    _provisioning_mocks(tw)
    monkeypatch.setattr(appmod, "extend_trial_to_full_term", Mock())
    appmod.complete_onboarding(CUSTOMER, {"business": "Peach State Plumbing", "subscription_id": "sub_1",
                                          "tier": "Starter"}, {"trade": "plumbing", "forward_to": "9125550101"})
    assert appmod.a2p_store.get(CLIENT) is None
    tw.messaging.v1.services.return_value.phone_numbers.create.assert_called_once_with(phone_number_sid="PN1")
    assert "/register/" not in " ".join(sent_to(tw, CUSTOMER))


# ---------------------------------------------------------------- client form

def test_registration_form_flow(tw, web, monkeypatch):
    add_client()
    kick = Mock()
    monkeypatch.setattr(appmod, "_kick_registration", kick)
    url = appmod.a2p_form_url(CLIENT).replace("https://app.example", "")

    assert b"Legal business name" in web.get(url).data
    bad = web.post(url, data=dict(GOOD_FORM, ein="12"))
    assert b"Please fix" in bad.data
    assert appmod.a2p_store.get(CLIENT)["status"] == a2p.AWAITING_DETAILS

    ok = web.post(url, data=GOOD_FORM)
    assert b"all set" in ok.data
    reg = appmod.a2p_store.get(CLIENT)
    assert reg["status"] == a2p.DETAILS_RECEIVED
    assert reg["details"]["legal_name"] == "Peach State Plumbing LLC"
    kick.assert_called_once_with(CLIENT)
    # A second visit shows status instead of the form.
    assert b"Registration received" in web.get(url).data


def test_registration_form_rejects_bad_token(tw, web):
    assert web.get("/register/not-a-real-token").status_code == 404


# ---------------------------------------------------------------- policy pages

def test_policy_pages(tw, web):
    add_client()
    page = web.get("/legal/14045550100/sms-privacy")
    assert page.status_code == 200
    assert b"Peach State Plumbing" in page.data
    assert b"No mobile information will be shared" in page.data
    assert web.get("/legal/14045550100/sms-terms").status_code == 200
    assert web.get("/legal/15555550123/sms-privacy").status_code == 404


# ---------------------------------------------------------------- approval + churn

def test_approval_starts_trial_and_tells_everyone(tw, monkeypatch):
    add_client(status=a2p.CAMPAIGN_PENDING, subscription_id="sub_9")
    extend = Mock()
    monkeypatch.setattr(appmod, "extend_trial_to_full_term", extend)

    def fake_advance(number):
        appmod.a2p_store.update(number, status=a2p.APPROVED)
        return a2p.CAMPAIGN_PENDING, a2p.APPROVED

    monkeypatch.setattr(appmod, "_registrar", lambda: Mock(advance=fake_advance))
    assert appmod.advance_registration(CLIENT) == a2p.APPROVED
    extend.assert_called_once_with("sub_9", "Peach State Plumbing")
    assert any("trial starts today" in b for b in sent_to(tw, CUSTOMER))
    assert any("approved" in b for b in sent_to(tw, appmod.FORWARD_TO))


def test_needs_attention_alerts_once(tw, monkeypatch):
    add_client(status=a2p.BRAND_PENDING)

    def fake_advance(number):
        appmod.a2p_store.update(number, status=a2p.NEEDS_ATTENTION, last_error="Brand failed: EIN mismatch")
        return a2p.BRAND_PENDING, a2p.NEEDS_ATTENTION

    monkeypatch.setattr(appmod, "_registrar", lambda: Mock(advance=fake_advance))
    appmod.advance_registration(CLIENT)
    appmod.advance_registration(CLIENT)
    alerts = [b for b in sent_to(tw, appmod.FORWARD_TO) if "needs you" in b]
    assert len(alerts) == 1 and "EIN mismatch" in alerts[0]


def test_release_tears_down_campaign(tw):
    add_client(status=a2p.APPROVED)
    appmod.a2p_store.update(CLIENT, sids={"messaging_service": "MG_CLIENT", "campaign": "QE1"})
    tw.incoming_phone_numbers.list.return_value = [Mock()]
    appmod.release_client_number(CLIENT, "Peach State Plumbing")
    tw.messaging.v1.services.return_value.us_app_to_person.return_value.delete.assert_called_once()
    tw.messaging.v1.services.return_value.delete.assert_called_once()
    assert appmod.a2p_store.get(CLIENT)["status"] == a2p.CANCELED


# ---------------------------------------------------------------- admin

def test_admin_registrations_page(tw, web):
    add_client()
    assert web.get("/admin/registrations").status_code == 401
    page = web.get("/admin/registrations", headers=AUTH)
    assert page.status_code == 200
    assert b"Waiting on client" in page.data
    assert b"/register/" in page.data


def test_admin_start_registration_for_existing_client(tw, web):
    appmod.upsert_client(CLIENT, "Peach State Plumbing", "plumbing", CUSTOMER)
    page = web.post("/admin/registrations", headers=AUTH, data={"action": "start", "client_number": CLIENT})
    assert b"Started a registration" in page.data
    assert appmod.a2p_store.get(CLIENT)["status"] == a2p.AWAITING_DETAILS
