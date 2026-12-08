import base64
import datetime

from conftest import utc

from automations import onboarding, registration

OWNER = "+14045550111"
CLIENT = "+14045550222"
BIZ_LINE = "+14045550333"


def provision(env, flag=True):
    if flag:
        env.monkeypatch.setenv("AUTO_FORWARDING_ENABLED", "1")
    env.core.upsert_client(CLIENT, "Peach HVAC", "HVAC", OWNER, emergency_phone=BIZ_LINE)
    onboarding.on_client_provisioned(OWNER, CLIENT, BIZ_LINE, "Peach HVAC")


def test_flag_off_leaves_onboarding_to_the_ai(env):
    provision(env, flag=False)
    assert onboarding.handle_onboarding_text(OWNER, "Verizon") is None
    assert "Krish will text" in onboarding.forwarding_prompt_line("x")
    assert onboarding.get_row(CLIENT)["status"] == onboarding.STATUS_AWAITING_CARRIER


def test_carrier_reply_gets_exact_code(env):
    provision(env)
    reply = onboarding.handle_onboarding_text(OWNER, "we have verizon")
    assert "*714045550222" in reply and "DONE" in reply
    att = onboarding.forwarding_steps("AT&T", CLIENT)[1]
    assert "**61*14045550222#" in att
    voip = onboarding.forwarding_steps("RingCentral", CLIENT)[1]
    assert "RingCentral" in voip and "555-0222" in voip
    assert onboarding.get_row(CLIENT)["status"] == onboarding.STATUS_STEPS_SENT


def test_spectrum_business_is_not_treated_as_mobile(env):
    carrier, steps = onboarding.forwarding_steps("Spectrum Business landline", CLIENT)
    assert "*71" not in steps and "admin page" in steps


def test_unknown_text_falls_through(env):
    provision(env)
    assert onboarding.handle_onboarding_text(OWNER, "what does this cost again?") is None


def test_done_starts_test_call_and_forwarded_call_marks_live(env):
    provision(env)
    onboarding.handle_onboarding_text(OWNER, "Verizon")
    env.tw.calls.create.return_value.sid = "CA123"
    env.monkeypatch.setattr(onboarding.threading, "Timer", lambda *a, **k: type("T", (), {"start": lambda s: None, "daemon": True})())
    reply = onboarding.handle_onboarding_text(OWNER, "done")
    assert "Calling your business line" in reply
    kwargs = env.tw.calls.create.call_args.kwargs
    assert kwargs["to"] == BIZ_LINE and kwargs["from_"] == env.core.TWILIO_NUMBER
    # A random caller to the client number is a normal call.
    assert onboarding.handle_forwarding_test_call("+19999999999", CLIENT) is False
    assert onboarding.handle_forwarding_test_call(env.core.TWILIO_NUMBER, CLIENT) is True
    row = onboarding.get_row(CLIENT)
    assert row["status"] == onboarding.STATUS_LIVE and row["live_at"]
    assert any(m.to == OWNER and "You're live" in m.body for m in env.sent)
    assert any(m.to == env.core.FORWARD_TO and "is live" in m.body for m in env.sent)
    env.tw.calls.assert_called_with("CA123")


def test_test_timeout_asks_to_retry_and_alerts_krish(env):
    provision(env)
    onboarding.handle_onboarding_text(OWNER, "AT&T")
    env.tw.calls.create.return_value.sid = "CA9"
    env.monkeypatch.setattr(onboarding.threading, "Timer", lambda *a, **k: type("T", (), {"start": lambda s: None, "daemon": True})())
    onboarding.handle_onboarding_text(OWNER, "DONE")
    onboarding.check_test_timeout(CLIENT, now=env.core._utcnow() + datetime.timedelta(minutes=5))
    assert onboarding.get_row(CLIENT)["status"] == onboarding.STATUS_NEEDS_HELP
    assert any("didn't reach us" in m.body for m in env.sent if m.to == OWNER)
    # They can retry.
    assert "Calling" in onboarding.handle_onboarding_text(OWNER, "done")


def test_help_alerts_krish(env):
    provision(env)
    reply = onboarding.handle_onboarding_text(OWNER, "HELP")
    assert "Krish" in reply
    assert any(m.to == env.core.FORWARD_TO and "help" in m.body.lower() for m in env.sent)


def test_sms_route_uses_automation_before_ai(env):
    provision(env)
    with env.core.closing(env.core.get_db()) as conn:
        conn.execute("INSERT INTO onboarding_threads (phone, business, created_at) VALUES (?, ?, ?)",
                     (OWNER, "Peach HVAC", "2026-12-01T00:00:00"))
        conn.commit()
    env.monkeypatch.setattr(env.core, "request_validator", None)
    env.monkeypatch.setattr(env.core, "validate_twilio_request", lambda f: f)
    called = []
    env.monkeypatch.setattr(env.core, "ai_onboarding_reply", lambda *a: called.append(a) or "ai")
    env.monkeypatch.setattr(env.core, "subscription_is_inactive", lambda sid: False)
    view = env.core.app.view_functions["sms"].__wrapped__
    with env.core.app.test_request_context("/sms", method="POST", data={"From": OWNER, "To": env.core.TWILIO_NUMBER,
                                                                        "Body": "T-Mobile", "MessageSid": "SM1"}):
        resp = view()
    assert "**61*1" in resp.get_data(as_text=True) and not called


def test_registration_note_only_when_flag_on(env):
    assert registration.texting_status_note(CLIENT) == ""
    env.monkeypatch.setenv("AUTO_REGISTRATION_ENABLED", "1")
    assert "carriers approve" in registration.texting_status_note(CLIENT)


def test_admin_automations_page_lists_flags_off(env):
    auth = base64.b64encode(b"admin:admin-pass").decode()
    resp = env.client.get("/admin/automations", headers={"Authorization": f"Basic {auth}"})
    page = resp.get_data(as_text=True)
    assert resp.status_code == 200 and "AUTO_FORWARDING_ENABLED" in page and "<b>ON</b>" not in page
    assert env.client.get("/admin/automations").status_code == 401
