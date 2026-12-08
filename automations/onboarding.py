"""Idea 1: self-serve onboarding, from Stripe payment to a verified live client.

What app.py already did: Stripe payment -> AI onboarding texts -> buys the
client a ColdFront number -> tells them to forward unanswered calls to it
and "reply with your phone company and Krish will text the steps".

What this adds (all behind AUTO_FORWARDING_ENABLED, default off):
  1. The client replies with their carrier -> they get the exact forwarding
     code for that carrier straight away (no waiting on Krish).
  2. They reply DONE -> the app calls their business line from the main
     ColdFront number. Nobody answers, the carrier forwards the call to
     their ColdFront number, and /voice recognises the test call.
  3. Test passes -> client is marked live and both sides get a text.
     Test fails -> client gets a "double-check the code" text, Krish gets
     an alert. HELP at any point hands them to Krish.
"""

import re
import threading

from . import base

STATUS_AWAITING_CARRIER = "awaiting_carrier"
STATUS_STEPS_SENT = "steps_sent"
STATUS_TESTING = "testing"
STATUS_NEEDS_HELP = "needs_help"
STATUS_LIVE = "live"

DONE_KEYWORDS = {"DONE", "TEST", "READY", "ITS ON", "IT'S ON", "SET", "FINISHED", "TEST IT", "DONE!"}
HELP_KEYWORDS = {"HELP", "HELP ME", "STUCK"}
TEST_TIMEOUT_SECONDS = 150
MAX_TESTS_PER_CLIENT = 4

# Conditional ("no answer") call forwarding codes. Verizon-network phones use
# *71 + number; GSM networks (AT&T, T-Mobile and their prepaid brands) use the
# standard **61*1<number># code. Sources: 800.com and ElevenLabs carrier code
# tables, Dec 2026. The test call catches the cases where a code doesn't work.
_VERIZON_FAMILY = ("verizon", "visible", "xfinity mobile", "spectrum mobile", "total by verizon", "straight talk")
_GSM_FAMILY = ("at&t", "att", "at and t", "t-mobile", "tmobile", "t mobile", "metro", "cricket", "mint",
               "consumer cellular", "us mobile", "boost")
_APP_PROVIDERS = ("ringcentral", "grasshopper", "ooma", "vonage", "dialpad", "nextiva", "openphone", "quo",
                  "google voice", "8x8", "zoom phone", "spectrum business", "comcast business", "xfinity business",
                  "spectrum", "comcast", "xfinity", "windstream", "frontier", "landline", "voip", "office phone",
                  "brightspeed", "centurylink", "lumen", "att business", "at&t business")

_PRETTY = {"ringcentral": "RingCentral", "openphone": "OpenPhone", "quo": "Quo", "google voice": "Google Voice",
           "8x8": "8x8", "zoom phone": "Zoom Phone", "centurylink": "CenturyLink", "att business": "AT&T Business",
           "at&t business": "AT&T Business"}


def init_db():
    with base.db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS client_onboarding (
                client_number TEXT PRIMARY KEY,
                owner_phone TEXT NOT NULL,
                business_phone TEXT,
                business_name TEXT,
                carrier TEXT,
                status TEXT NOT NULL,
                test_call_sid TEXT,
                test_started_at TEXT,
                tests_run INTEGER NOT NULL DEFAULT 0,
                live_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_onboarding_owner ON client_onboarding (owner_phone)")
        conn.commit()


def _row_by_owner(owner_phone: str) -> dict | None:
    with base.db() as conn:
        row = conn.execute(
            "SELECT * FROM client_onboarding WHERE owner_phone = ? AND status != ? ORDER BY created_at DESC LIMIT 1",
            (owner_phone, STATUS_LIVE),
        ).fetchone()
        return dict(row) if row else None


def get_row(client_number: str) -> dict | None:
    with base.db() as conn:
        row = conn.execute("SELECT * FROM client_onboarding WHERE client_number = ?", (client_number,)).fetchone()
        return dict(row) if row else None


def list_rows() -> list[dict]:
    with base.db() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM client_onboarding ORDER BY created_at DESC").fetchall()]


def _update(client_number: str, **fields):
    fields["updated_at"] = base.iso(base.utcnow())
    sets = ", ".join(f"{k} = ?" for k in fields)
    with base.db() as conn:
        conn.execute(f"UPDATE client_onboarding SET {sets} WHERE client_number = ?", (*fields.values(), client_number))
        conn.commit()


def live_since(client_number: str) -> str | None:
    """When this client went live: the verified forwarding test if there was
    one, otherwise when the client row was created."""
    row = get_row(client_number)
    if row and row.get("live_at"):
        return row["live_at"]
    client = base.core.get_client_row(client_number)
    if not client:
        return None
    created = client.get("created_at") or ""
    return base.iso(base.parse_iso(created)) if created else None


# ---------------------------------------------------------------- hooks from app.py

def forwarding_prompt_line(display_number: str) -> str:
    """The last sentence of the "you're almost set" text after provisioning."""
    if base.flag("AUTO_FORWARDING_ENABLED"):
        return ("Reply with your phone company's name (like Verizon, AT&T or RingCentral) and I'll text you "
                "the exact steps right away, then we'll test it together.")
    return "Reply with your phone company's name and Krish will text you the exact steps."


def on_client_provisioned(owner_phone: str, client_number: str, business_phone: str | None, business: str):
    """Called by complete_onboarding once a number is bought. Always records
    the row (it powers live_since and the watchdog); only texts if flags allow."""
    now = base.iso(base.utcnow())
    with base.db() as conn:
        conn.execute(
            "INSERT INTO client_onboarding (client_number, owner_phone, business_phone, business_name, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT(client_number) DO NOTHING",
            (client_number, owner_phone, business_phone or "", business or "", STATUS_AWAITING_CARRIER, now, now),
        )
        conn.commit()
    from . import registration  # local import: registration depends on this module
    registration.maybe_send_form_link(owner_phone, client_number, business)


def handle_onboarding_text(phone: str, body: str) -> str | None:
    """Called by /sms for a customer still in onboarding. Returns the reply to
    send, or None to let the onboarding AI answer as before."""
    if not base.flag("AUTO_FORWARDING_ENABLED"):
        return None
    row = _row_by_owner(phone)
    if not row:
        return None
    normalized = re.sub(r"[^A-Z' ]", "", (body or "").upper()).strip()
    if normalized in HELP_KEYWORDS:
        _update(row["client_number"], status=STATUS_NEEDS_HELP)
        base.text_krish(f"🆘 {row['business_name'] or phone} asked for help setting up call forwarding. "
                        f"Text them at {base.core._format_phone_for_display(phone)}.")
        return "No problem. Krish will text you shortly to walk you through it."
    if normalized in DONE_KEYWORDS and row["status"] in (STATUS_STEPS_SENT, STATUS_NEEDS_HELP, STATUS_AWAITING_CARRIER):
        return start_forwarding_test(row)
    if row["status"] in (STATUS_AWAITING_CARRIER, STATUS_STEPS_SENT, STATUS_NEEDS_HELP):
        carrier, steps = forwarding_steps(body, row["client_number"])
        if steps:
            _update(row["client_number"], carrier=carrier, status=STATUS_STEPS_SENT)
            base.core.record_event(row["client_number"], "forwarding_steps_sent", "", carrier)
            return steps
    return None


def forwarding_steps(text: str, client_number: str) -> tuple[str, str | None]:
    t = (text or "").lower()
    digits = re.sub(r"\D", "", client_number)[-10:]
    display = base.core._format_phone_for_display(client_number)
    tail = " Then reply DONE and I'll call your business line to test it (don't answer that call). Reply HELP if you get stuck."
    # Business VoIP/landline names go first: "spectrum business" must not match "spectrum mobile" rules.
    if any(k in t for k in ("business", "landline", "voip", "office")) or (
        any(k in t for k in _APP_PROVIDERS) and not any(k in t for k in ("mobile", "wireless", "cell"))
    ):
        name = next((k for k in _APP_PROVIDERS if k in t), "your phone system")
        label = _PRETTY.get(name, name.title()) if name not in ("landline", "voip", "office phone") else "your phone system"
        return name, (f"For {label}: sign in to its app or admin page, find call forwarding (sometimes called "
                      f"'call handling' or 'when I don't answer') and set unanswered calls to forward to {display}. "
                      "Leave your voicemail off or set it to pick up after the forward, or the calls never reach us." + tail)
    if any(k in t for k in _VERIZON_FAMILY):
        name = next(k for k in _VERIZON_FAMILY if k in t)
        return name, (f"For {name.title()}: on the business phone, dial *71{digits} and press Call. Wait for the "
                      "confirmation tone or message, then hang up. That forwards only the calls you don't answer." + tail)
    if any(k in t for k in _GSM_FAMILY):
        name = next(k for k in _GSM_FAMILY if k in t)
        label = {"att": "AT&T", "at&t": "AT&T", "at and t": "AT&T", "tmobile": "T-Mobile", "t mobile": "T-Mobile"}.get(name, name.title())
        return name, (f"For {label}: on the business phone, dial **61*1{digits}# and press Call. You should see "
                      "'call forwarding activated' (or similar). That forwards only the calls you don't answer. "
                      "If your phone says the code failed, go to Settings > Phone > Call Forwarding instead." + tail)
    return "", None


def start_forwarding_test(row: dict) -> str:
    core = base.core
    business_phone = core._normalize_us_phone(row.get("business_phone") or "")
    if not business_phone:
        _update(row["client_number"], status=STATUS_NEEDS_HELP)
        base.text_krish(f"⚠️ Can't test forwarding for {row['business_name'] or row['client_number']}: no valid business line on file.")
        return "What's the business number customers call? Krish will set up the test with you."
    if (row.get("tests_run") or 0) >= MAX_TESTS_PER_CLIENT:
        _update(row["client_number"], status=STATUS_NEEDS_HELP)
        base.text_krish(f"⚠️ {row['business_name'] or row['client_number']} has failed {MAX_TESTS_PER_CLIENT} forwarding tests. Text them to help.")
        return "We've tried the test a few times, so Krish will text you to sort it out together."
    if not core.twilio_client or not core.TWILIO_NUMBER:
        return "Thanks! Krish will run the test call shortly."
    try:
        call = core.twilio_client.calls.create(
            to=business_phone,
            from_=core.TWILIO_NUMBER,
            # Silence, then hang up: if the carrier forwards it, /voice answers
            # the forwarded leg and ends it; if not, it rings out.
            twiml="<Response><Pause length=\"60\"/><Hangup/></Response>",
            timeout=40,
            time_limit=90,
        )
    except core.TwilioException as exc:
        core.log_event("forwarding_test_call_failed", client=row["client_number"], error=str(exc))
        _update(row["client_number"], status=STATUS_NEEDS_HELP)
        base.text_krish(f"⚠️ Forwarding test call for {row['business_name']} failed to start: {str(exc)[:120]}")
        return "I couldn't start the test call. Krish will text you to finish this."
    _update(row["client_number"], status=STATUS_TESTING, test_call_sid=call.sid,
            test_started_at=base.iso(base.utcnow()), tests_run=(row.get("tests_run") or 0) + 1)
    core.log_event("forwarding_test_started", client=row["client_number"])
    t = threading.Timer(TEST_TIMEOUT_SECONDS, check_test_timeout, args=(row["client_number"],))
    t.daemon = True
    t.start()
    return (f"Calling your business line now from {core._format_phone_for_display(core.TWILIO_NUMBER)}. "
            "Don't answer it, let it ring out. I'll text you the result in about a minute.")


def handle_forwarding_test_call(caller: str, to_number: str) -> bool:
    """Called at the top of /voice. True if this inbound call is our own test
    call arriving through the client's carrier forwarding."""
    if not to_number:
        return False
    row = get_row(to_number)
    if not row or row["status"] != STATUS_TESTING:
        return False
    core = base.core
    if not (core._same_phone(caller, core.TWILIO_NUMBER) or core._same_phone(caller, row.get("business_phone") or "")):
        return False
    started = row.get("test_started_at")
    if not started or (base.utcnow() - base.parse_iso(started)).total_seconds() > 600:
        return False
    mark_live(row)
    return True


def mark_live(row: dict):
    core = base.core
    now = base.iso(base.utcnow())
    _update(row["client_number"], status=STATUS_LIVE, live_at=now)
    core.record_event(row["client_number"], "forwarding_verified", "", "")
    if core.twilio_client and row.get("test_call_sid"):
        try:
            core.twilio_client.calls(row["test_call_sid"]).update(status="completed")
        except Exception as exc:  # noqa: BLE001 - the call ends on its own anyway
            core.log_event("forwarding_test_hangup_failed", error=str(exc))
    from . import registration
    note = registration.texting_status_note(row["client_number"])
    try:
        core.send_sms(row["owner_phone"],
                      "✅ Test passed: calls you don't answer now reach ColdFront. You're live." + note,
                      core.TWILIO_NUMBER)
    except core.TwilioException as exc:
        core.log_event("forwarding_live_text_failed", error=str(exc))
    base.text_krish(f"✅ {row['business_name'] or row['client_number']} is live: forwarding test passed "
                    f"({core._format_phone_for_display(row['client_number'])}).")


def check_test_timeout(client_number: str, now=None):
    row = get_row(client_number)
    if not row or row["status"] != STATUS_TESTING or not row.get("test_started_at"):
        return
    now = now or base.utcnow()
    if (now - base.parse_iso(row["test_started_at"])).total_seconds() < TEST_TIMEOUT_SECONDS - 5:
        return
    _update(client_number, status=STATUS_NEEDS_HELP)
    core = base.core
    core.record_event(client_number, "forwarding_test_failed", "", "")
    try:
        core.send_sms(row["owner_phone"],
                      "The test call didn't reach us yet. Check the code was accepted (you should have seen or "
                      "heard a confirmation), then reply DONE to test again. Reply HELP and Krish will help.",
                      core.TWILIO_NUMBER)
    except core.TwilioException as exc:
        core.log_event("forwarding_fail_text_failed", error=str(exc))
    base.text_krish(f"⚠️ Forwarding test didn't come through for {row['business_name'] or client_number} "
                    f"(carrier: {row.get('carrier') or 'unknown'}). They were asked to re-check and retry.")


def run_jobs(now):
    """Catch tests whose timer died with a restart."""
    with base.db() as conn:
        stale = [r["client_number"] for r in conn.execute(
            "SELECT client_number FROM client_onboarding WHERE status = ?", (STATUS_TESTING,)).fetchall()]
    for number in stale:
        check_test_timeout(number, now)
