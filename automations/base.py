"""Shared plumbing for the automations package.

app.py stays the single source of truth for the database, Twilio client,
SMS sending and admin auth. Rather than importing app.py (which would run
it twice when started as `python app.py`), app.py hands itself to
automations.init(), and every module here reaches it through `base.core`.

Every automation that texts, emails, calls, registers anything with a
carrier or spends money is behind an env flag that defaults OFF. Turning
one on is a deliberate Render env-var change, never a code deploy.
"""

import datetime
import hmac
import os
from contextlib import closing

core = None  # set by automations.init(app_module)

# Every switch, with what it does when on. All default OFF.
FLAGS = {
    "AUTO_FORWARDING_ENABLED": "Texts new clients carrier-specific forwarding steps and runs a test call to confirm forwarding before marking them live.",
    "AUTO_REGISTRATION_ENABLED": "Opens the per-client texting registration form and submits each client's brand + campaign to Twilio (ISV flow). Twilio charges registration fees.",
    "REPLY_BOT_ENABLED": "Classifies Instantly replies with AI, drafts answers, unsubscribes opt-outs and texts you the hot ones.",
    "REPLY_BOT_AUTOSEND": "Also SENDS the launch-link + Calendly reply to 'interested' replies without waiting for you.",
    "OUTREACH_LEAD_PULL_ENABLED": "Pulls new HVAC leads from Google Places every morning on the server (Places API usage is billed past the free tier).",
    "OUTREACH_SEND_ENABLED": "Sends the daily cold email batch + follow-ups from the server.",
    "PROOF_REVIEW_ASK_ENABLED": "Texts each client at day 30 asking for a Google review of ColdFront Studio.",
    "WATCHDOG_ENABLED": "Texts you when a client's forwarded calls drop to zero for 3 days.",
    "REFERRAL_TEXT_ENABLED": "Texts each client a $100-off referral link after their first saved job, and texts you when a referral pays.",
    "VA_PAY_SUMMARY_ENABLED": "Texts you the VA's weekly pay summary every Monday morning.",
    "DEMO_NAME_MATCH_ENABLED": "Demo line answers as the caller's own shop: matches caller ID to the scored lead list, otherwise asks for the business name, and uses the sample name if they skip.",
}


def flag(name: str) -> bool:
    return os.environ.get(name, "0").strip().lower() in ("1", "true", "yes", "on")


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def db():
    return closing(core.get_db())


def utcnow() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def iso(dt: datetime.datetime) -> str:
    return dt.astimezone(datetime.timezone.utc).isoformat()


def parse_iso(s: str) -> datetime.datetime:
    dt = datetime.datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)


def safe_equal(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a.encode(), b.encode())


def text_krish(body: str):
    """Alerts to Krish himself (FORWARD_TO) from the main ColdFront number."""
    if not core.FORWARD_TO:
        core.log_event("krish_alert_skipped_no_forward_to", body=body[:80])
        return
    try:
        core.send_sms(core.FORWARD_TO, body, core.TWILIO_NUMBER)
    except Exception as exc:  # noqa: BLE001 - an alert must never break the caller
        core.log_event("krish_alert_failed", error=str(exc))


def esc(s) -> str:
    return core._esc(s).replace("'", "&#39;")


def page(title: str, inner: str, back: str = "/admin/clients") -> str:
    nav = f"<nav><a href='{back}'>&larr; Back</a> · <a href='/admin/automations'>Automations</a></nav>" if back else ""
    return (f"<html><head><title>{esc(title)}</title>{core._ADMIN_CSS}</head><body>"
            f"{nav}<h1>{esc(title)}</h1>{inner}</body></html>")


def table(headers: list[str], rows: list[list]) -> str:
    head = "".join(f"<th>{esc(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><tr>{head}</tr>{body}</table>" if rows else "<p class='muted'>Nothing yet.</p>"


def http_json(method: str, url: str, body: dict | None = None, headers: dict | None = None, timeout: int = 20) -> dict:
    """Small JSON-over-HTTPS helper (the app has no requests dependency).
    Raises urllib.error.URLError / ValueError on failure."""
    import json
    import urllib.request

    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode() or "{}"
    return json.loads(raw)


def instantly(method: str, path: str, body: dict | None = None) -> dict:
    key = env("INSTANTLY_API_KEY")
    if not key:
        raise RuntimeError("INSTANTLY_API_KEY not set")
    return http_json(method, "https://api.instantly.ai" + path, body, {"Authorization": f"Bearer {key}"})


def unsubscribed_emails() -> set[str]:
    with db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS email_unsubscribes (email TEXT PRIMARY KEY, created_at TEXT NOT NULL)")
        return {r["email"] for r in conn.execute("SELECT email FROM email_unsubscribes")}


def add_unsubscribe(email: str):
    with db() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS email_unsubscribes (email TEXT PRIMARY KEY, created_at TEXT NOT NULL)")
        conn.execute("INSERT OR IGNORE INTO email_unsubscribes (email, created_at) VALUES (?, ?)",
                     ((email or "").strip().lower(), iso(utcnow())))
        conn.commit()
