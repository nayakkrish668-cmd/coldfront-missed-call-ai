"""Additional synthetic conversations. No model stub returns an answer."""
from unittest.mock import MagicMock
from xml.etree import ElementTree

import pytest
import sms_queue

PHONE = "+15555550147"
LINE = "+15550000671"


@pytest.fixture
def exchange(env):
    c = env.core
    c.upsert_client(LINE, "Birch HVAC", "HVAC", "+15550000871")
    env.monkeypatch.setattr(c, "request_validator", MagicMock())
    env.monkeypatch.setattr(c, "ai_client", None)
    env.tw.messages.create.return_value.sid = "SMsynthetic"
    c.set_consent(PHONE, True)

    def turn(body, demo=False):
        line = c.TWILIO_NUMBER if demo else LINE
        result = env.client.post("/sms", data={"From": PHONE, "To": line, "Body": body})
        assert result.status_code == 200
        with c.get_db() as db:
            tasks = [row["kind"] for row in db.execute("SELECT kind FROM intake_tasks")]
        return " ".join(ElementTree.fromstring(result.data).itertext()).lower(), tasks
    return turn


@pytest.mark.parametrize("message", [
    "Please stop sending me messages",
    "I do not want any more texts from you",
    "Unsubscribe me please",
    "Quit messaging me",
    "Please remove me from your list",
])
def test_plain_stop(message, exchange, env):
    exchange(message)
    assert sms_queue.control(env.core, LINE, PHONE) is False
    assert exchange("Call me about a repair")[1] == []


@pytest.mark.parametrize("message", [
    "There is a smell of natural gas in our basement, can someone call me?",
    "Do you charge extra if my CO detector is going off?",
    "My furnace is on fire, price first?",
])
def test_urgent_before_price(message, exchange):
    answer, tasks = exchange(message)
    assert "911" in answer and tasks == ["urgent"]


@pytest.mark.parametrize("message", [
    "This isn't a callback request. Don't call me.",
    "I can only text while I'm at work",
    "Do not call. I can't pick up.",
])
def test_text_only(message, exchange):
    assert exchange(message)[1] == ["text only"]


def test_negative_request_after_price(exchange):
    exchange("What is the monthly fee?", True)
    assert exchange("Don't call me about this", True)[1] == []


def test_retract_interest(exchange, env):
    exchange("JOIN", True)
    exchange("Actually, take me off the waitlist", True)
    with env.core.get_db() as db:
        assert not db.execute("SELECT 1 FROM intake_tasks WHERE kind='waitlist' AND acknowledged IS NULL").fetchone()


def test_direct_card_question_with_receptionist(exchange):
    answer, tasks = exchange("I have a receptionist but do I need a card for the trial?", True)
    assert "card required" in answer and not tasks


def test_decline_even_when_price_mentioned(exchange):
    answer, tasks = exchange("No thanks, too expensive for us", True)
    assert "?" not in answer and not tasks


def test_double_join(exchange, env):
    exchange("Join", True)
    exchange("Please put me on your waitlist", True)
    assert env.tw.messages.create.call_count == 1


def test_no_model_fallback_keeps_owner_informed(exchange):
    answer, tasks = exchange("the heat cuts out then comes back on")
    assert "recorded" in answer and tasks == ["staff review"]


def test_direct_person_and_cost(exchange):
    answer, tasks = exchange("How much for the visit and can you have a human call me?")
    assert "fee" in answer and tasks == ["callback"]


@pytest.mark.parametrize("question, expected", [
    ("Do I have to switch carriers?", "forwarding"),
    ("Can this separate two branches?", "location"),
    ("What if someone hangs up before making a selection?", "without pressing 1"),
    ("Do you send my crew or do I?", "your team confirms"),
])
def test_owner_routing_questions(exchange, question, expected):
    exchange("Tell me more", True)
    reply, tasks = exchange(question, True)
    assert expected in reply and "fee" not in reply and not tasks


def test_neighbor_helping_is_not_a_disclosure_request(exchange):
    exchange("Call me")
    reply, tasks = exchange("Nothing needed anymore, neighbor sorted it")
    assert "closed" in reply and tasks == ["closed"]


def test_fee_word_boundary(exchange):
    reply, _ = exchange("Can you separate two work orders?")
    assert "fee" not in reply


def test_prior_window_not_a_new_request(exchange, env):
    from types import SimpleNamespace
    model = MagicMock()
    model.with_options.return_value.messages.create.return_value = SimpleNamespace(content=[
        SimpleNamespace(type="tool_use", name="extract_request",
                        input={"intent": "existing_visit", "time": "10-12"})])
    env.monkeypatch.setattr(env.core, "ai_client", model)
    _, tasks = exchange("My slot was 10-12 and nobody has shown")
    assert tasks == ["dispatch"]
    with env.core.get_db() as db:
        note = db.execute("SELECT details FROM intake_tasks").fetchone()[0]
    assert "Reported window: 10-12" in note and "Requested: 10-12" not in note


def test_trip_estimate_is_not_an_installation(exchange):
    answer, tasks = exchange("Can I get a ballpark for a guy coming out?")
    assert "fee" in answer and not tasks


def test_work_hours_are_not_requested_times(exchange, env):
    from types import SimpleNamespace
    model = MagicMock()
    model.with_options.return_value.messages.create.return_value = SimpleNamespace(content=[
        SimpleNamespace(type="tool_use", name="extract_request",
                        input={"intent": "service", "issue": "Fan failed", "time": "five"})])
    env.monkeypatch.setattr(env.core, "ai_client", model)
    answer, tasks = exchange("Fan failed. I get off work at five")
    assert "what day" in answer and not tasks
    import json
    facts = json.loads(sms_queue.current(env.core, LINE, PHONE)["facts"])
    assert facts["issue"] == "Fan failed" and "time" not in facts
