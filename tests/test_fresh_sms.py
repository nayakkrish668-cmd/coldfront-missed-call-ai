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
