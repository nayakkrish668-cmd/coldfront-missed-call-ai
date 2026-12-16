"""Demo line answers as the caller's own shop. All shops and numbers here
are made up (555 numbers); no real lead data belongs in this public repo."""

from unittest.mock import MagicMock

import pytest

DEMO_LINE = "+15550000001"  # TWILIO_NUMBER in conftest, no clients row
CALLER = "+15555550142"


@pytest.fixture
def voice(env):
    validator = MagicMock()
    validator.validate.return_value = True
    env.monkeypatch.setattr(env.core, "request_validator", validator)
    env.monkeypatch.setenv("DEMO_NAME_MATCH_ENABLED", "1")
    return env


def add_scored(core, business, phone):
    with core.get_db() as conn:
        conn.execute(
            "INSERT INTO scored_leads (run_id, rank, score, business, phone) VALUES (1, 1, 80, ?, ?)",
            (business, phone),
        )
        conn.commit()


def call(env, path="/voice", **form):
    data = {"From": CALLER, "To": DEMO_LINE, "CallSid": "CA-test"}
    data.update(form)
    return env.client.post(path, data=data).get_data(as_text=True)


def test_caller_id_match_greets_scored_shop_by_name(voice):
    add_scored(voice.core, "Maple Ridge Cooling", "(555) 555-0142")
    xml = call(voice)
    assert "Thanks for calling Maple Ridge Cooling" in xml
    assert "/voice/demo-name" not in xml


def test_caller_id_match_also_checks_outreach_leads(voice):
    from automations import outreach
    assert outreach.add_lead("Birchwood Heating", phone="555-555-0142", email="owner@example.com")
    assert "Thanks for calling Birchwood Heating" in call(voice)


def test_matched_caller_gets_text_in_their_shop_name_right_away(voice):
    add_scored(voice.core, "Maple Ridge Cooling", "555.555.0142")
    xml = call(voice, "/voice/opt-in", Digits="1")
    assert "we just texted you" in xml
    assert len(voice.sent) == 1
    assert voice.sent[0].to == CALLER
    assert "Sorry we missed your call at Maple Ridge Cooling" in voice.sent[0].body
    assert voice.sent[0].body.startswith("[ColdFront Studio demo]")


def test_no_match_asks_for_business_name(voice):
    xml = call(voice)
    assert voice.core.DEMO_ASK_NAME_PROMPT in xml
    assert "/voice/demo-name" in xml
    assert "Press 1" not in xml


def test_spoken_name_plays_demo_as_that_shop(voice):
    xml = call(voice, "/voice/demo-name", SpeechResult="It's Oak Valley Air.")
    assert "Got it." in xml
    assert "Thanks for calling Oak Valley Air. Press 1" in xml
    assert voice.core.get_demo_override(CALLER)["business"] == "Oak Valley Air"
    # The text and the AI chat use the same name.
    call(voice, "/voice/opt-in", Digits="1")
    assert "Sorry we missed your call at Oak Valley Air" in voice.sent[0].body
    assert voice.core.resolve_client(DEMO_LINE, CALLER)["business_name"] == "Oak Valley Air"


@pytest.mark.parametrize("heard", ["", "um I don't know", "no", "uh"])
def test_skip_or_unclear_falls_back_to_sample_name(voice, heard):
    xml = call(voice, "/voice/demo-name", SpeechResult=heard)
    assert f"Thanks for calling {voice.core.BUSINESS_NAME}" in xml
    assert "Got it." not in xml
    assert voice.core.get_demo_override(CALLER) is None


def test_key_press_skips_the_question_but_is_not_consent(voice):
    xml = call(voice, "/voice/demo-name", Digits="1")
    assert f"Thanks for calling {voice.core.BUSINESS_NAME}. Press 1" in xml
    assert not voice.core.has_consent(CALLER)
    assert voice.sent == []


def test_registered_override_wins_over_lead_list(voice):
    add_scored(voice.core, "Maple Ridge Cooling", "(555) 555-0142")
    voice.core.mark_demo_override(CALLER, "Cedar Point HVAC", "HVAC")
    assert "Thanks for calling Cedar Point HVAC" in call(voice)


def test_flag_off_keeps_todays_behavior(voice):
    voice.monkeypatch.setenv("DEMO_NAME_MATCH_ENABLED", "0")
    add_scored(voice.core, "Maple Ridge Cooling", "(555) 555-0142")
    xml = call(voice)
    assert f"Thanks for calling {voice.core.BUSINESS_NAME}" in xml
    assert "/voice/demo-name" not in xml


def test_real_client_line_never_asks_for_a_name(voice):
    voice.core.upsert_client("+15550000777", "Client Shop Co", "HVAC", "+15550000888")
    xml = call(voice, To="+15550000777")
    assert "Thanks for calling Client Shop Co" in xml
    assert "/voice/demo-name" not in xml


@pytest.mark.parametrize("heard, expected", [
    ("It's Peachtree Comfort Air.", "Peachtree Comfort Air"),
    ("um this is smith heating and air", "Smith Heating And Air"),
    ("My business name is Blue Sky Mechanical", "Blue Sky Mechanical"),
    ("we're called ACME HVAC", "ACME HVAC"),
    ("Sure, Johnson Brothers Plumbing & Air", "Johnson Brothers Plumbing & Air"),
    ("I don't know", None),
    ("skip", None),
    ("1234", None),
    ("this is a really long sentence that is clearly not the name of any business at all", None),
])
def test_clean_spoken_business_name(env, heard, expected):
    assert env.core.clean_spoken_business_name(heard) == expected
