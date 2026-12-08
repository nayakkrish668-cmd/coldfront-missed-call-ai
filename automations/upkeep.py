"""Ideas 5, 6 and 7: proof engine, forwarding watchdog, referral text.

Proof (always on, read-only): /admin/proof tallies each client's missed calls
caught, callers texted, leads captured and jobs booked from the event log,
and drafts a case study from those numbers when Krish presses the button.
PROOF_REVIEW_ASK_ENABLED texts every client once, around day 30, asking for
a Google review of ColdFront (COLDFRONT_REVIEW_LINK). Every client is asked,
not just happy ones, per Google's review rules.

Watchdog (WATCHDOG_ENABLED): if a call-forwarding client that normally gets
missed calls has had none for 3 days, forwarding has probably been switched
off (a carrier reset, a new phone, a changed VoIP setting). Krish gets one text.

Referrals (REFERRAL_TEXT_ENABLED): after a client's first booked job, they
get a text with their own link (the payment link plus
?client_reference_id=ref_...). When someone pays through it, Krish gets a
text saying which client to credit. The credit itself is applied by Krish
in Stripe; nothing here touches billing.
"""

import datetime
import secrets
from zoneinfo import ZoneInfo

from flask import request

from . import base, onboarding

ADMIN_LINK = " · <a href='/admin/proof'>Client proof</a>"
WATCH_QUIET_HOURS = 72
WATCH_BASELINE_DAYS = 14
WATCH_BASELINE_MIN = 2

CASE_STUDY_PROMPT = """Draft a short case study (about 150 words) for ColdFront Studio's website about one client. \
Use only the facts below; don't invent quotes, revenue, or anything not listed. Plain text, a headline, then three \
short paragraphs: the problem (missed calls), what ColdFront did, the results in numbers. Leave a line \
"[Quote from owner here]" for Krish to fill in after asking them.

Business: {business} ({trade})
Using ColdFront since: {since}
Missed calls caught: {missed}
Callers texted back: {texted}
Leads captured: {leads}
Jobs booked by text: {booked}"""


def init_db():
    with base.db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS client_proof (
                client_number TEXT PRIMARY KEY,
                review_asked_at TEXT,
                case_study TEXT,
                case_study_at TEXT,
                watchdog_alerted_at TEXT
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS referral_codes (
                code TEXT PRIMARY KEY,
                client_number TEXT UNIQUE NOT NULL,
                texted_at TEXT,
                created_at TEXT NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS referrals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                code TEXT NOT NULL,
                checkout_session_id TEXT UNIQUE,
                business TEXT,
                credited INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )"""
        )
        conn.commit()


def _proof(client_number: str) -> dict:
    with base.db() as conn:
        conn.execute("INSERT OR IGNORE INTO client_proof (client_number) VALUES (?)", (client_number,))
        conn.commit()
        return dict(conn.execute("SELECT * FROM client_proof WHERE client_number = ?", (client_number,)).fetchone())


def _set_proof(client_number: str, **fields):
    _proof(client_number)
    sets = ", ".join(f"{k} = ?" for k in fields)
    with base.db() as conn:
        conn.execute(f"UPDATE client_proof SET {sets} WHERE client_number = ?", (*fields.values(), client_number))
        conn.commit()


def count_events(client_number: str, kind: str, since: datetime.datetime | None = None,
                 until: datetime.datetime | None = None) -> int:
    q, args = "SELECT COUNT(*) AS n FROM client_events WHERE client_number = ? AND kind = ?", [client_number, kind]
    if since:
        q, args = q + " AND created_at >= ?", args + [base.iso(since)]
    if until:
        q, args = q + " AND created_at < ?", args + [base.iso(until)]
    with base.db() as conn:
        return conn.execute(q, args).fetchone()["n"]


def stats(client_number: str, since: datetime.datetime | None = None) -> dict:
    return {
        "missed": count_events(client_number, "missed_call", since),
        "texted": count_events(client_number, "missed_call_texted", since),
        "leads": count_events(client_number, "lead_captured", since),
        "booked": count_events(client_number, "appt_scheduled", since),
    }


def _live_dt(client_number: str) -> datetime.datetime | None:
    s = onboarding.live_since(client_number)
    return base.parse_iso(s) if s else None


# ---------------------------------------------------------------- 5. proof

def review_ask(client: dict, now: datetime.datetime):
    link = base.env("COLDFRONT_REVIEW_LINK")
    live = _live_dt(client["twilio_number"])
    if not link or not live or not client.get("forward_to"):
        return
    if now - live < datetime.timedelta(days=30) or now - live > datetime.timedelta(days=60):
        return
    local = now.astimezone(base.core.client_tz(client))
    if local.weekday() >= 5 or not (10 <= local.hour < 17):
        return
    if _proof(client["twilio_number"]).get("review_asked_at"):
        return
    _set_proof(client["twilio_number"], review_asked_at=base.iso(now))
    s = stats(client["twilio_number"], live)
    numbers = ""
    if s["missed"]:
        numbers = (f"In your first month ColdFront caught {s['missed']} missed call{'s' if s['missed'] != 1 else ''}"
                   + (f" and booked {s['booked']} job{'s' if s['booked'] != 1 else ''}" if s["booked"] else "") + ". ")
    try:
        base.core.send_sms(client["forward_to"],
                           f"{numbers}Quick favor from Krish at ColdFront: if it's been useful, would you leave us a "
                           f"short Google review? {link} Thank you!", base.core.TWILIO_NUMBER)
    except base.core.TwilioException as exc:
        base.core.log_event("review_ask_failed", error=str(exc))


def draft_case_study(client_number: str) -> str:
    core = base.core
    client = core.get_client_row(client_number) or {}
    live = _live_dt(client_number)
    s = stats(client_number, live)
    if not core.ai_client:
        raise RuntimeError("ANTHROPIC_API_KEY not set")
    resp = core.ai_client.messages.create(model=core.CONTENT_MODEL, max_tokens=600, messages=[{
        "role": "user", "content": CASE_STUDY_PROMPT.format(
            business=client.get("business_name") or "the client", trade=client.get("business_trade") or "home services",
            since=live.strftime("%B %-d, %Y") if live else "recently", **s)}])
    text = "".join(b.text for b in resp.content if b.type == "text").strip()
    _set_proof(client_number, case_study=text, case_study_at=base.iso(base.utcnow()))
    return text


# ---------------------------------------------------------------- 6. watchdog

def watchdog(client: dict, now: datetime.datetime) -> bool:
    if client.get("routing_mode") != base.core.ROUTING_CARRIER_FORWARD:
        return False
    number = client["twilio_number"]
    live = _live_dt(number)
    if not live or now - live < datetime.timedelta(days=3):
        return False
    quiet_start = now - datetime.timedelta(hours=WATCH_QUIET_HOURS)
    if count_events(number, "missed_call", quiet_start, now):
        if _proof(number).get("watchdog_alerted_at"):
            _set_proof(number, watchdog_alerted_at=None)  # calls are back; re-arm
        return False
    baseline = count_events(number, "missed_call", quiet_start - datetime.timedelta(days=WATCH_BASELINE_DAYS), quiet_start)
    if baseline < WATCH_BASELINE_MIN or _proof(number).get("watchdog_alerted_at"):
        return False
    _set_proof(number, watchdog_alerted_at=base.iso(now))
    last = None
    with base.db() as conn:
        row = conn.execute("SELECT MAX(created_at) AS t FROM client_events WHERE client_number = ? AND kind = 'missed_call'",
                           (number,)).fetchone()
        last = row["t"] if row else None
    when = base.parse_iso(last).astimezone(ZoneInfo("America/New_York")).strftime("%a %b %-d") if last else "a while"
    base.text_krish(f"👀 {client.get('business_name') or number}: no forwarded calls for 3 days (last one {when}; "
                    f"they had {baseline} in the 2 weeks before). Their call forwarding may be off. "
                    f"Owner: {base.core._format_phone_for_display(client.get('forward_to') or '')}.")
    return True


# ---------------------------------------------------------------- 7. referrals

def referral_code(client_number: str) -> str:
    with base.db() as conn:
        row = conn.execute("SELECT code FROM referral_codes WHERE client_number = ?", (client_number,)).fetchone()
        if row:
            return row["code"]
        code = "ref_" + secrets.token_hex(4)
        conn.execute("INSERT INTO referral_codes (code, client_number, created_at) VALUES (?, ?, ?)",
                     (code, client_number, base.iso(base.utcnow())))
        conn.commit()
        return code


def referral_link(client_number: str) -> str:
    base_url = base.env("REFERRAL_LINK_BASE") or base.env("LAUNCH_OFFER_URL")
    if not base_url:
        return ""
    sep = "&" if "?" in base_url else "?"
    return f"{base_url}{sep}client_reference_id={referral_code(client_number)}"


def referral_text(client: dict, now: datetime.datetime):
    number = client["twilio_number"]
    if not client.get("forward_to") or not count_events(number, "appt_scheduled"):
        return
    link = referral_link(number)
    if not link:
        return
    with base.db() as conn:
        if conn.execute("SELECT texted_at FROM referral_codes WHERE client_number = ?", (number,)).fetchone()["texted_at"]:
            return
    local = now.astimezone(base.core.client_tz(client))
    if not (10 <= local.hour < 18):
        return
    credit = base.env("REFERRAL_CREDIT", "100")
    with base.db() as conn:
        conn.execute("UPDATE referral_codes SET texted_at = ? WHERE client_number = ?", (base.iso(now), number))
        conn.commit()
    try:
        base.core.send_sms(client["forward_to"],
                           "ColdFront just booked you a job from a missed call. Know another shop owner who misses "
                           f"calls? Send them your link and you get ${credit} off for every shop that signs up: {link}",
                           base.core.TWILIO_NUMBER)
    except base.core.TwilioException as exc:
        base.core.log_event("referral_text_failed", error=str(exc))


def on_checkout_completed(session: dict, business: str, customer_phone: str, email: str):
    code = (session.get("client_reference_id") or "").strip()
    if not code.startswith("ref_"):
        return
    with base.db() as conn:
        owner = conn.execute("SELECT client_number FROM referral_codes WHERE code = ?", (code,)).fetchone()
        if not owner:
            return
        cur = conn.execute("INSERT OR IGNORE INTO referrals (code, checkout_session_id, business, created_at) VALUES (?, ?, ?, ?)",
                           (code, session.get("id") or None, business or email, base.iso(base.utcnow())))
        conn.commit()
    if not cur.rowcount:
        return
    referrer = base.core.get_client_row(owner["client_number"]) or {}
    if base.flag("REFERRAL_TEXT_ENABLED"):
        base.text_krish(f"🤝 Referral: {business or email or 'a new shop'} signed up with "
                        f"{referrer.get('business_name') or owner['client_number']}'s link. "
                        f"Give them ${base.env('REFERRAL_CREDIT', '100')} off in Stripe, then mark it at /admin/proof.")


# ---------------------------------------------------------------- jobs and pages

def run_jobs(now):
    for client in base.core.list_clients():
        try:
            if base.flag("PROOF_REVIEW_ASK_ENABLED"):
                review_ask(client, now)
            if base.flag("WATCHDOG_ENABLED"):
                watchdog(client, now)
            if base.flag("REFERRAL_TEXT_ENABLED"):
                referral_text(client, now)
        except Exception as exc:  # noqa: BLE001 - one client must not stop the rest
            base.core.log_event("upkeep_job_failed", client=client.get("twilio_number"), error=str(exc)[:200])


def admin_proof():
    message = ""
    if request.method == "POST":
        number = request.form.get("client_number", "")
        if request.form.get("action") == "case_study" and base.core.get_client_row(number):
            try:
                draft_case_study(number)
                message = "Case study drafted."
            except Exception as exc:  # noqa: BLE001
                message = f"Couldn't draft it: {str(exc)[:120]}"
        elif request.form.get("action") == "credited":
            with base.db() as conn:
                conn.execute("UPDATE referrals SET credited = 1 WHERE id = ?", (int(request.form.get("id", "0") or 0),))
                conn.commit()
            message = "Marked as credited."
    rows, studies = [], ""
    for c in base.core.list_clients():
        n = c["twilio_number"]
        live = _live_dt(n)
        s = stats(n, live)
        p = _proof(n)
        rows.append([base.esc(c["business_name"]), base.esc(live.strftime("%b %-d") if live else ""), str(s["missed"]),
                     str(s["texted"]), str(s["leads"]), str(s["booked"]),
                     base.esc((p.get("review_asked_at") or "")[:10]),
                     f"<form method='post'><input type='hidden' name='client_number' value='{base.esc(n)}'>"
                     "<button name='action' value='case_study'>Draft case study</button></form>"])
        if p.get("case_study"):
            studies += f"<h3>{base.esc(c['business_name'])}</h3><pre style='white-space:pre-wrap'>{base.esc(p['case_study'])}</pre>"
    with base.db() as conn:
        refs = [dict(r) for r in conn.execute(
            "SELECT r.*, c.client_number FROM referrals r JOIN referral_codes c ON c.code = r.code ORDER BY r.id DESC")]
    ref_rows = [[base.esc(r["created_at"][:10]), base.esc(r["business"] or ""),
                 base.esc((base.core.get_client_row(r["client_number"]) or {}).get("business_name") or r["client_number"]),
                 "Yes" if r["credited"] else f"<form method='post'><input type='hidden' name='id' value='{r['id']}'>"
                                             "<button name='action' value='credited'>Mark credited</button></form>"]
                for r in refs]
    msg = f"<p><b>{base.esc(message)}</b></p>" if message else ""
    inner = (msg + base.table(["Client", "Live since", "Missed calls caught", "Texted back", "Leads", "Jobs booked",
                               "Review asked", ""], rows)
             + "<h2>Referrals</h2>" + base.table(["Paid", "New client", "Referred by", "Credited?"], ref_rows)
             + ("<h2>Case study drafts</h2>" + studies if studies else ""))
    return base.page("Client proof", inner)


def register_routes(app):
    app.add_url_rule("/admin/proof", "admin_proof", base.core.require_admin_auth(admin_proof), methods=["GET", "POST"])
