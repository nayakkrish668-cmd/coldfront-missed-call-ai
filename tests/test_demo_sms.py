"""Exercise the live demo webhooks with synthetic callers and no outside services."""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from xml.etree import ElementTree

import pytest
from twilio.base.exceptions import TwilioException

import demo_sms
import sms_queue

PHONE = "+15555550143"


@pytest.fixture
def demo(env):
    core = env.core
    env.monkeypatch.setattr(core, "_utcnow", lambda: datetime(2026, 12, 16, 16, tzinfo=timezone.utc))
    env.tw.messages.create.return_value.sid = 'SMtest'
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
    for value in ["Cedar HVAC", "Sam", "AC stopped", "14 Oak Street", "tomorrow", "not booked"]:
        assert value in summary
    assert sms_queue.current(demo.core, demo.core.TWILIO_NUMBER, PHONE)["facts"] == "{}"
    offer = sms(demo, "Maybe but tell me more")
    assert offer == demo_sms.HOW
    assert sms(demo, "Ok", sid="SM1") == demo_sms.DEMO_OPTIONS
    assert not sms(demo, "okay")
    assert not demo.tw.messages.create.called
    assert "recorded" in sms(demo, "JOIN", sid="SM2")
    assert not sms(demo, "JOIN", sid="SM2")
    assert demo.tw.messages.create.call_count == 1
    assert demo.tw.messages.create.call_args.kwargs["to"] == demo.core.FORWARD_TO
    assert demo.core.ai_client.messages.create.call_count == 4


def test_repeat_call_resets_fields_and_offer(demo):
    model(demo, issue="AC stopped", name="Sam")
    sms(demo, "Sam, AC stopped")
    start(demo, "CA2")
    model(demo, issue="leak")
    assert "name" in sms(demo, "leak")
    assert "60 days free" in sms(demo, "SETUP")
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
    assert sms(env, "Maybe but tell me more") == demo_sms.HOW
    assert sms(env, "Ok") == demo_sms.DEMO_OPTIONS
    assert not env.tw.messages.create.called


def test_stop_help_and_retry(demo):
    assert "STOP" in sms(demo, "HELP")
    assert "unsubscribed" in sms(demo, "STOP")
    assert not sms(demo, "JOIN")
    assert "resubscribed" in sms(demo, "START")
    assert sms(demo, "SETUP") == demo_sms.OFFER
    demo.tw.messages.create.side_effect = TwilioException("unavailable")
    assert "recorded" in sms(demo, "JOIN")
    with demo.core.get_db() as db:
        assert db.execute("SELECT state FROM intake_tasks").fetchone()[0] == "unknown"


def test_client_number_is_not_a_demo(demo):
    c = demo.core
    c.upsert_client("+15550000777", "Client Shop", "HVAC", "+15550000888")
    c.mark_sales_thread(PHONE, "Cedar", "HVAC", "", c.DEMO_LINE_SOURCE)
    model(demo, issue="AC broke")
    assert "name" in sms(demo, "My AC broke", to="+15550000777")
    assert sms_queue.current(c, "+15550000777", PHONE)["phase"] == "intake"


def test_no_ai_or_untrusted_output(demo):
    model(demo, name="[signup link]", issue="https://example.org", address="unknown")
    assert "http" not in sms(demo, "[signup link] https://example.org unknown")
    demo.monkeypatch.setattr(demo.core, "ai_client", None)
    assert "unavailable" in sms(demo, "my AC stopped")
    assert "911" in sms(demo, "gas leak")


def test_waitlist_decline_and_missing_sender(demo):
    sms(demo, "SETUP")
    assert not sms(demo, "No thanks")
    assert len(demo.sent) == 1
    demo.monkeypatch.setattr(demo.core, "twilio_client", None)
    assert "recorded" in sms(demo, "JOIN")
    with demo.core.get_db() as db:
        assert db.execute("SELECT state FROM intake_tasks").fetchone()[0] == "failed"


def test_website_thread_is_not_demo_permission(env):
    core = env.core
    env.monkeypatch.setattr(core, "request_validator", MagicMock())
    core.mark_sales_thread(PHONE, "Cedar", "HVAC", "", "website")
    env.monkeypatch.setattr(core, "ai_sales_reply", lambda *args: "Website sales")
    assert not sms(env, "Tell me more")


def test_combined_request_and_yes(demo):
    model(demo, issue="no heat", name="Jo", address="5 Pine St", time="Friday")
    assert "not booked" in sms(demo, "Jo, no heat at 5 Pine St, Friday")
    assert sms(demo, "SETUP") == demo_sms.OFFER
    assert "resubscribed" in sms(demo, "Yes")
    assert not demo.tw.messages.create.called

@pytest.mark.parametrize("decline", ["no thanks", "not interested", "pass", "thanks"])
def test_no_waitlist_nudge_after_decline(demo, decline):
    assert not sms(demo, "Ok")
    assert "missed calls go" in sms(demo, "Tell me more")
    assert not sms(demo, decline)
    assert not sms(demo, "OK")
    assert not demo.tw.messages.create.called


def test_details_opt_out(demo):
    assert "missed calls go" in sms(demo, "How does this work?")
    assert "unsubscribed" in sms(demo, "STOP")
    assert not sms(demo, "Okay!")
    assert not demo.tw.messages.create.called


def test_joined_owner_can_ask_again(demo):
    assert "recorded" in sms(demo, "JOIN")
    assert sms(demo, "Tell me more") == demo_sms.EXPLANATION
    assert not sms(demo, "OK")
    assert demo.tw.messages.create.call_count == 1


@pytest.mark.parametrize("objection, followup, expected", [
    ("We have a receptionist", "They cover those calls too", "stick with"),
    ("We already have something like this", "They don't answer then", "forwarded"),
    ("We use an answering service", "It goes to voicemail", "forwarded"),
    ("I need to think about it", "cost", "$397"),
    ("I need to think about it", "setup", "forwarding"),
    ("Maybe later", "DETAILS", "missed calls go"),
])
def test_caller_guide_dialogue(demo, objection, followup, expected):
    sms(demo, "Tell me more")
    first = sms(demo, objection)
    assert first and first.count("?") <= 1
    assert expected in sms(demo, followup)
    assert not demo.tw.messages.create.called


@pytest.mark.parametrize("message, expected", [
    ("We already have a marketing guy", "already get"),
    ("We have a 24/7 answering service", "stick with"),
    ("I need to speak with my partner", "share"),
    ("Are you a real person?", "AI demo"),
    ("Is a robot answering my phone?", "rings first"),
    ("Just send me some info", "missed calls go"),
    ("We have a receptionist, not interested", ""),
    ("No thanks, I need to think about it", ""),
    ("I have a receptionist but do I need a card?", "$397"),
])
def test_caller_guide_no_unrequested_alert(demo, message, expected):
    sms(demo, "Tell me more")
    reply = sms(demo, message)
    assert expected in reply if expected else not reply
    assert not demo.tw.messages.create.called


def test_partner_mention_preserves_demo_intake(demo):
    model(demo, issue="AC broken")
    reply = sms(demo, "AC broken, need to speak with my partner")
    assert "name" in reply and "ColdFront" not in reply


def test_marketing_gap_to_provider(demo):
    assert "already get" in sms(demo, "We already have a marketing team")
    assert "forwarded" in sms(demo, "Nothing")
    assert "depends on your plan" in sms(demo, "Verizon")
    assert not demo.tw.messages.create.called


def test_partner_with_explicit_contact(demo):
    sms(demo, "Tell me more")
    assert "recorded" in sms(demo, "I need to speak with my partner. Please call me.")
    assert demo.tw.messages.create.call_count == 1


def test_no_stops_marketing_questions(demo):
    sms(demo, "We have a marketing team")
    assert not sms(demo, "No")
    assert not demo.tw.messages.create.called


@pytest.mark.parametrize("message, expected", [
    ("We have a receptionist and $397 is too much", "voicemail"),
    ("We have a receptionist, how much is it?", "$397"),
    ("Our answering service misses calls after hours", "forwarded"),
    ("I have to ask my partner, what does it cost?", "$397"),
    ("We have an answering service but need a card for the trial?", "Card required"),
    ("Already booked out. We return every call.", "may not"),
    ("We have a receptionist but don't sign me up", ""),
    ("No, we already use an answering service", ""),
    ("Too expensive, don't sign me up", ""),
    ("I'll pass, even with a discount", ""),
    ("Do not add me to the waitlist, call me never", ""),
])
def test_stacked_objections(demo, message, expected):
    sms(demo, "Tell me more")
    reply = sms(demo, message)
    assert expected in reply if expected else not reply
    assert not demo.tw.messages.create.called


@pytest.mark.parametrize("message", [
    "Could you do $200 a month?", "First month half off?",
    "Can you take 250?", "How about $99/mo?", "Is it negotiable?",
    "What if I pay annually?", "Could we get 20% off?",
    "I have to ask my partner, can you lower the price?",
    "Our receptionist handles most calls. Any discount?",
])
def test_no_unapproved_deals(demo, message):
    sms(demo, "Tell me more")
    reply = sms(demo, message)
    assert "can't approve" in reply and demo_sms.OFFER in reply
    assert "http" not in reply and not demo.tw.messages.create.called


@pytest.mark.parametrize("message", ["Maybe", "IDK", "Depends", "I'm not sure", "Hmm"])
def test_uncertainty_is_not_consent(demo, message):
    sms(demo, "Tell me more")
    assert "cost" in sms(demo, message)
    assert "No rush" in sms(demo, message)
    assert not demo.tw.messages.create.called


def test_unsure_about_coverage(demo):
    sms(demo, "We have a receptionist")
    assert "after closing" in sms(demo, "Not sure")
    assert not demo.tw.messages.create.called


@pytest.mark.parametrize("answer", ["At night", "Sometimes", "Only after hours"])
def test_cost_and_coverage_followup(demo, answer):
    assert "voicemail" in sms(demo, "We have a receptionist and $397 is too much")
    assert "forwarded" in sms(demo, answer)
    assert not demo.tw.messages.create.called


@pytest.mark.parametrize("question", [
    "Is the trial free for 60 days?", "Is the monthly fee $397/month?",
    "Do I pay $0 today for the trial?",
])
def test_confirming_terms_is_not_negotiation(demo, question):
    sms(demo, "Tell me more")
    assert sms(demo, question) == demo_sms.TERMS
    assert not demo.tw.messages.create.called


def test_value_check_preserves_consent_keyword(demo):
    assert "When do calls" in sms(demo, "We have a receptionist and $397 is too much")
    assert "resubscribed" in sms(demo, "YES")
    assert not demo.tw.messages.create.called


def test_value_check_no_gap(demo):
    sms(demo, "We have a receptionist and $397 is too much")
    assert "stick with" in sms(demo, "Never")
    assert not demo.tw.messages.create.called


@pytest.mark.parametrize("question", ["HUH", "???", "Wait what?", "What did I join?",
                                       "Did I get charged?", "I’m confused", "What's next?"])
def test_waitlist_clarification_stays_private(demo, question):
    assert PHONE != demo.core.FORWARD_TO
    assert "missed calls go" in sms(demo, "How does this work")
    confirmation = sms(demo, "JOIN")
    alert = demo.tw.messages.create.call_args.kwargs
    assert alert["to"] == demo.core.FORWARD_TO
    assert "ColdFront owner alert" in alert["body"] and PHONE in alert["body"]
    assert "recorded" in confirmation
    answer = sms(demo, question)
    assert "waitlist" in answer and "haven't started" in answer
    for reply in (confirmation, answer):
        assert all(x not in reply for x in (PHONE, "owner alert", "Verify contact", "http", "No checkout"))
    assert "already recorded" in sms(demo, "JOIN")
    assert demo.tw.messages.create.call_count == 1


def test_owner_self_test_gets_one_labeled_alert(demo):
    demo.monkeypatch.setattr(demo.core, "FORWARD_TO", PHONE)
    demo.monkeypatch.setitem(demo.core.DEFAULT_CLIENT, "forward_to", PHONE)
    sms(demo, "How does this work")
    assert "recorded" in sms(demo, "JOIN")
    assert "waitlist" in sms(demo, "HUH")
    demo.tw.messages.create.assert_called_once()
    alert = demo.tw.messages.create.call_args.kwargs
    assert alert["to"] == PHONE and alert["body"].startswith("ColdFront owner alert")


def test_owner_value_path(demo):
    first = sms(demo, "How does this work?")
    assert "press 1" in first and "JOIN" not in first
    assert "leave a message" in sms(demo, "They go to voicemail")
    assert "per week" in sms(demo, "Most don't leave anything")
    assert "40 missed calls in four weeks" in sms(demo, "Probably 10")
    assert "$397" in sms(demo, "Price?")
    answer = sms(demo, "$500")
    assert "$1,000" in answer and "before expenses" in answer and "example" in answer
    lead = sms(demo, "Show me")
    assert "Fictional lead for Cedar HVAC" in lead and "calls to confirm" in lead
    assert "JOIN" not in lead and not demo.tw.messages.create.called
    assert demo_sms.TERMS == sms(demo, "PRICE")
    assert "recorded" in sms(demo, "JOIN")
    assert demo.tw.messages.create.call_count == 1
    assert "$500" not in demo.tw.messages.create.call_args.kwargs["body"]


@pytest.mark.parametrize("message", ["PRICE", "I'm ready to sign up", "How do I get started?", "Sign me up"])
def test_owner_skips_discovery_without_enrollment(demo, message):
    reply = sms(demo, message)
    assert "60 days free" in reply and "Card required" in reply and "JOIN" in reply
    assert "http" not in reply and not demo.tw.messages.create.called


@pytest.mark.parametrize("volume,expected", [
    ("about 8 a week", "32 missed"), ("20 per month", "20 missed in a month"),
    ("1", "4 missed"), ("10-20", "rough weekly"), ("zero", "covered"),
    ("not sure", "Fictional lead"), ("skip", "Fictional lead"),
])
def test_discovery_handles_units_and_skips(demo, volume, expected):
    sms(demo, "How does this work")
    sms(demo, "Voicemail")
    sms(demo, "Most don't")
    assert expected in sms(demo, volume)
    assert not demo.tw.messages.create.called


def test_keep_the_roles_separate(demo):
    sms(demo, "How does this work")
    sms(demo, "We miss 10 a week")
    model(demo, issue="AC broke", time="tomorrow")
    reply = sms(demo, "AC broke, can you come tomorrow?")
    assert "name" in reply and "confirm availability" in reply and "$" not in reply
    model(demo, name="Jo")
    assert "address" in sms(demo, "Jo")
    model(demo, address="14 Oak St")
    reply = sms(demo, "14 Oak St")
    assert "AC broke" in reply and "tomorrow" in reply and "not booked" in reply
    assert "_sales" not in reply and "10 a week" not in reply


def test_decline_beats_discovery(demo):
    sms(demo, "How does this work")
    assert not sms(demo, "No thanks, they just hang up")
    assert not demo.tw.messages.create.called


def test_no_estimate_from_profit_or_unknowns(demo):
    sms(demo, "How does this work")
    assert "invoice" in sms(demo, "10 per week")
    assert "invoice total" in sms(demo, "$250 after costs")
    assert "Fictional lead" in sms(demo, "rather not")
    assert not demo.tw.messages.create.called


def test_new_call_forgets_sales_numbers(demo):
    sms(demo, "How does this work")
    sms(demo, "10 per week")
    start(demo, "CA-next")
    row = sms_queue.current(demo.core, demo.core.TWILIO_NUMBER, PHONE)
    assert row["facts"] == "{}" and row["phase"] == "intake"
    model(demo, issue="no heat")
    assert "name" in sms(demo, "no heat")


def test_discovery_stop_does_not_offer_or_alert(demo):
    sms(demo, "How does this work")
    sms(demo, "voicemail")
    assert "unsubscribed" in sms(demo, "STOP")
    assert not sms(demo, "SAMPLE")
    assert not sms(demo, "JOIN")
    assert not demo.tw.messages.create.called


@pytest.mark.parametrize("body", ["10 a week, $500", "We miss 10 a week and $500 per job",
                                  "10 per week at $500", "8 monthly, our average invoice is $500"])
def test_owners_volunteer_numbers_together(demo, body):
    sms(demo, "Tell me more")
    reply = sms(demo, body)
    assert "$1,000" in reply and "gross revenue" in reply and "SAMPLE" in reply
    assert not demo.tw.messages.create.called


def test_no_assumed_period(demo):
    sms(demo, "How does this work?")
    answer = sms(demo, "We miss 10 calls")
    assert "per week?" in answer and "40" not in answer


@pytest.mark.parametrize("message", ["PRICE", "SAMPLE", "JOIN", "How does this work?"])
def test_sales_shortcuts_never_sell_on_client_numbers(demo, message):
    line = "+15550000777"
    demo.core.upsert_client(line, "Client Shop", "HVAC", "+15550000888")
    model(demo, intent="owner_details")
    answer = sms(demo, message, to=line)
    assert all(word not in answer for word in ("ColdFront", "$397", "waitlist", "Fictional lead", "missed calls go"))
    assert not demo.tw.messages.create.called


def test_jumping_to_join_still_requires_no_survey(demo):
    assert "recorded" in sms(demo, "JOIN")
    assert "JOIN" not in sms(demo, "SAMPLE")
    assert "already recorded" in sms(demo, "JOIN")
    assert demo.tw.messages.create.call_count == 1
