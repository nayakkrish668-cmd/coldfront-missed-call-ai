"""Exercise the live demo webhooks with synthetic callers and no outside services."""
from types import SimpleNamespace
from unittest.mock import MagicMock
from xml.etree import ElementTree

import pytest
from twilio.base.exceptions import TwilioException

import demo_sms

PHONE = "+15555550143"


@pytest.fixture
def demo(env):
    core = env.core
    env.monkeypatch.setattr(core, "request_validator", MagicMock())
    env.monkeypatch.setattr(core, "ai_client", MagicMock())
    for name in ("ai_sales_reply", "send_checkout_link_to_lead", "notify_owner_of_lead"):
        env.monkeypatch.setattr(core, name, MagicMock(side_effect=AssertionError(name)))
    core.mark_demo_override(PHONE, "Cedar HVAC", "HVAC")
    start(env, "CA1")
    return env


def start(env, sid):
    result = env.client.post("/voice/opt-in", data={
        "From": PHONE, "To": env.core.TWILIO_NUMBER, "Digits": "1", "CallSid": sid})
    assert result.status_code == 200
    assert "Cedar HVAC" in env.sent[-1].body


def sms(env, body, to=None, sid=""):
    response = env.client.post("/sms", data={
        "From": PHONE, "To": to or env.core.TWILIO_NUMBER, "Body": body, "MessageSid": sid})
    assert response.status_code == 200
    return "\n".join(ElementTree.fromstring(response.data).itertext())


def model(env, **facts):
    env.core.ai_client.with_options.return_value = env.core.ai_client
    env.core.ai_client.messages.create.return_value = SimpleNamespace(content=[
        SimpleNamespace(type="text", text="I can get a technician out tomorrow. [signup link]"),
        SimpleNamespace(type="tool_use", name="extract_request", input=facts),
    ])


def test_demo_full_flow(demo):
    model(demo, issue="AC stopped", time="tomorrow", name="Invented")
    answer = sms(demo, "My AC stopped. Can someone come tomorrow?")
    assert "confirm availability" in answer and "name" in answer
    assert "technician" not in answer and "SETUP" not in answer
    model(demo, name="Sam")
    assert "address" in sms(demo, "Sam")
    model(demo)
    assert "address" in sms(demo, "What did you need?")
    model(demo, address="14 Oak Street")
    summary = sms(demo, "14 Oak Street")
    for value in ["Cedar HVAC", "Sam", "AC stopped", "14 Oak Street", "tomorrow", "not booked", "SETUP"]:
        assert value in summary
    assert demo_sms.current(demo.core, PHONE)["facts"] == "{}"
    offer = sms(demo, "Maybe but tell me more")
    assert "60 days free" in offer and "$397" in offer and "Card required" in offer
    assert "sent Krish" in sms(demo, "Ok", sid="SM1")
    assert sms(demo, "Ok", sid="SM1") == ""
    assert "No payment" in sms(demo, "JOIN")
    assert len(demo.sent) == 2 and demo.sent[-1].to == demo.core.FORWARD_TO
    assert demo.core.ai_client.messages.create.call_count == 4


def test_repeat_call_resets_fields_and_offer(demo):
    model(demo, issue="AC stopped", name="Sam")
    sms(demo, "Sam, AC stopped")
    start(demo, "CA2")
    model(demo, issue="leak")
    assert "name" in sms(demo, "leak")
    assert "waitlist" in sms(demo, "SETUP")
    start(demo, "CA3")
    assert "name" in sms(demo, "leak")


@pytest.mark.parametrize("legacy", ["sales", "wrapup"])
def test_pre_deployment_handoff(env, legacy):
    c = env.core
    env.monkeypatch.setattr(c, "request_validator", MagicMock())
    c.set_consent(PHONE, True)
    if legacy == "sales":
        c.mark_sales_thread(PHONE, "Cedar", "HVAC", "", c.DEMO_LINE_SOURCE)
    else:
        c.claim_request_once(f"demo_wrapup:{PHONE}")
    assert sms(env, "Maybe but tell me more") == demo_sms.OFFER
    assert "sent Krish" in sms(env, "Ok")


def test_stop_help_and_retry(demo):
    assert "STOP" in sms(demo, "HELP")
    assert "unsubscribed" in sms(demo, "STOP")
    assert not sms(demo, "JOIN")
    assert "resubscribed" in sms(demo, "START")
    assert sms(demo, "SETUP") == demo_sms.OFFER
    with demo.monkeypatch.context() as patch:
        patch.setattr(demo.core, "send_sms", MagicMock(side_effect=TwilioException("unavailable")))
        assert "retry" in sms(demo, "JOIN")
    assert "sent Krish" in sms(demo, "JOIN")


def test_client_number_is_not_a_demo(demo):
    c = demo.core
    c.upsert_client("+15550000777", "Client Shop", "HVAC", "+15550000888")
    c.mark_sales_thread(PHONE, "Cedar", "HVAC", "", c.DEMO_LINE_SOURCE)
    demo.monkeypatch.setattr(c, "ai_reply", lambda caller, body, client: client["business_name"])
    assert sms(demo, "My AC broke", to="+15550000777") == "Client Shop"


def test_no_ai_or_untrusted_output(demo):
    model(demo, name="[signup link]", issue="https://example.org", address="unknown")
    assert sms(demo, "[signup link] https://example.org unknown") == demo_sms.QUESTIONS["issue"]
    demo.monkeypatch.setattr(demo.core, "ai_client", None)
    assert "unavailable" in sms(demo, "my AC stopped")
    assert "emergency" in sms(demo, "gas leak")


def test_waitlist_decline_and_missing_sender(demo):
    sms(demo, "SETUP")
    assert "No further action" in sms(demo, "No thanks")
    assert len(demo.sent) == 1
    demo.monkeypatch.setattr(demo.core, "twilio_client", None)
    assert "retry" in sms(demo, "JOIN")


def test_regular_sales_thread_unchanged_without_demo(env):
    core = env.core
    env.monkeypatch.setattr(core, "request_validator", MagicMock())
    core.mark_sales_thread(PHONE, "Cedar", "HVAC", "", "website")
    env.monkeypatch.setattr(core, "ai_sales_reply", lambda *args: "Website sales")
    assert sms(env, "Tell me more") == "Website sales"


def test_combined_request_and_yes(demo):
    model(demo, issue="no heat", name="Jo", address="5 Pine St", time="Friday")
    assert "not booked" in sms(demo, "Jo, no heat at 5 Pine St, Friday")
    assert sms(demo, "SETUP") == demo_sms.OFFER
    assert "sent Krish" in sms(demo, "Yes")
