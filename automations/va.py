"""Ideas 2 and 8: the VA's call log, the secret-shopper email line, and VA pay.

Idea 2: the VA calls each lead once during the shop's work hours and logs
whether a person answered. That log gives each lead a factual opening line
for the cold email ("We called your line Tuesday at 2:14 PM and it went to
voicemail."). If a person answered, there's no line, so the email falls back
to the normal opener. Nothing here places calls; the VA does.

Idea 8: weekly pay = hours x rate + $2 per demo try that Twilio's call log
confirms reached the demo line + $25 per lead the VA talked to who became a
paying client within 60 days. Nothing pays anyone; it's a summary Krish pays from.
"""

import csv
import datetime
import io
from zoneinfo import ZoneInfo

from flask import Response, request

from . import base

ANSWERED = {
    "person": "A person answered",
    "voicemail": "Went to voicemail",
    "no_answer": "Rang out, no voicemail",
    "ivr": "Phone menu, no person",
    "busy": "Busy signal",
    "disconnected": "Disconnected / wrong number",
}
OUTCOMES = {
    "no_answer": "No conversation",
    "gatekeeper": "Spoke to staff, not owner",
    "not_interested": "Not interested",
    "callback": "Call back later",
    "demo_tried": "Called the demo line while I was on",
    "interested": "Interested / wants info",
    "dnc": "Do not call",
    "wrong_number": "Wrong number",
}
TIMEZONES = ["America/New_York", "America/Chicago", "America/Denver", "America/Phoenix", "America/Los_Angeles"]
MISSED = {"voicemail", "no_answer", "ivr", "busy"}

DEMO_MATCH_EXACT_WINDOW = datetime.timedelta(hours=2)
DEMO_MATCH_BEFORE = datetime.timedelta(minutes=10)
DEMO_MATCH_AFTER = datetime.timedelta(minutes=30)
CLIENT_BONUS_WINDOW_DAYS = 60


def init_db():
    with base.db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS va_calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                va_name TEXT NOT NULL,
                business TEXT NOT NULL,
                phone TEXT NOT NULL,
                metro TEXT,
                timezone TEXT NOT NULL,
                called_at TEXT NOT NULL,
                answered TEXT NOT NULL,
                outcome TEXT NOT NULL,
                demo_caller_phone TEXT,
                email_captured TEXT,
                notes TEXT,
                created_at TEXT NOT NULL
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_va_calls_phone ON va_calls (phone)")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS va_hours (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                va_name TEXT NOT NULL,
                work_date TEXT NOT NULL,
                hours REAL NOT NULL,
                created_at TEXT NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS paid_signups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone TEXT,
                business TEXT,
                email TEXT,
                checkout_session_id TEXT UNIQUE,
                referral_code TEXT,
                created_at TEXT NOT NULL
            )"""
        )
        conn.commit()


# ---------------------------------------------------------------- logging calls

def log_call(va_name: str, business: str, phone: str, called_at_utc: datetime.datetime, answered: str,
             outcome: str, timezone: str = "America/New_York", metro: str = "", demo_caller_phone: str = "",
             email_captured: str = "", notes: str = "") -> int:
    core = base.core
    e164 = core._normalize_us_phone(phone)
    if not e164:
        raise ValueError("phone")
    if answered not in ANSWERED or outcome not in OUTCOMES or timezone not in TIMEZONES:
        raise ValueError("choice")
    demo = core._normalize_us_phone(demo_caller_phone) if demo_caller_phone else ""
    with base.db() as conn:
        cur = conn.execute(
            "INSERT INTO va_calls (va_name, business, phone, metro, timezone, called_at, answered, outcome, "
            "demo_caller_phone, email_captured, notes, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (va_name, business.strip()[:200], e164, metro.strip()[:80], timezone, base.iso(called_at_utc), answered,
             outcome, demo or "", email_captured.strip()[:200], notes.strip()[:1000], base.iso(base.utcnow())),
        )
        conn.commit()
        return cur.lastrowid


def calls(since: datetime.datetime | None = None, until: datetime.datetime | None = None) -> list[dict]:
    q, args = "SELECT * FROM va_calls WHERE 1=1", []
    if since:
        q, args = q + " AND called_at >= ?", args + [base.iso(since)]
    if until:
        q, args = q + " AND called_at < ?", args + [base.iso(until)]
    with base.db() as conn:
        return [dict(r) for r in conn.execute(q + " ORDER BY called_at", args).fetchall()]


def first_call_by_phone() -> dict[str, dict]:
    out = {}
    for row in calls():
        out.setdefault(row["phone"], row)
    return out


def secret_shopper_line(call: dict | None, now: datetime.datetime | None = None) -> str:
    """The email's opening line from the VA's FIRST call to this shop. Only
    for calls during work hours (weekday 8 AM to 5 PM shop time) that didn't
    reach a person; otherwise empty, so the email uses its normal opener."""
    if not call or call.get("answered") not in MISSED:
        return ""
    now = now or base.utcnow()
    tz = ZoneInfo(call.get("timezone") or "America/New_York")
    local = base.parse_iso(call["called_at"]).astimezone(tz)
    if local.weekday() >= 5 or not (8 <= local.hour < 17):
        return ""
    age_days = (now.astimezone(tz).date() - local.date()).days
    if age_days > 21 or age_days < 0:
        return ""
    clock = local.strftime("%-I:%M %p")
    if age_days == 0:
        when = f"today at {clock}"
    elif age_days == 1:
        when = f"yesterday at {clock}"
    elif age_days <= 6:
        when = f"{local.strftime('%A')} at {clock}"
    else:
        when = f"on {local.strftime('%B %-d')} at {clock}"
    result = {
        "voicemail": "it went to voicemail",
        "no_answer": "it rang out with nobody picking up",
        "ivr": "we got the phone menu but never reached a person",
        "busy": "the line was busy",
    }[call["answered"]]
    return f"We called your line {when} and {result}."


def secret_shopper_line_for(phone: str, now: datetime.datetime | None = None) -> str:
    e164 = base.core._normalize_us_phone(phone or "")
    if not e164:
        return ""
    with base.db() as conn:
        row = conn.execute("SELECT * FROM va_calls WHERE phone = ? ORDER BY called_at LIMIT 1", (e164,)).fetchone()
    return secret_shopper_line(dict(row) if row else None, now)


def do_not_contact_phones() -> set[str]:
    with base.db() as conn:
        return {r["phone"] for r in conn.execute(
            "SELECT DISTINCT phone FROM va_calls WHERE outcome IN ('dnc', 'wrong_number') OR answered = 'disconnected'")}


# ---------------------------------------------------------------- signups (for $25 bonus and referrals)

def record_signup(phone: str, business: str, email: str, checkout_session_id: str, referral_code: str = "") -> bool:
    with base.db() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO paid_signups (phone, business, email, checkout_session_id, referral_code, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (phone or "", business or "", (email or "").lower(), checkout_session_id or None, referral_code or "",
             base.iso(base.utcnow())),
        )
        conn.commit()
        return cur.rowcount > 0


def _norm_name(s: str) -> str:
    return "".join(ch for ch in (s or "").lower() if ch.isalnum()).removesuffix("llc").removesuffix("inc")


# ---------------------------------------------------------------- pay

def demo_line_calls(start: datetime.datetime, end: datetime.datetime) -> list[dict] | None:
    """Inbound calls to the demo line from Twilio's own call log. None if it
    can't be read (no client or DEMO_LINE_NUMBER), so the page says so."""
    core = base.core
    demo_number = core._normalize_us_phone(base.env("DEMO_LINE_NUMBER"))
    if not core.twilio_client or not demo_number:
        return None
    records = core.twilio_client.calls.list(to=demo_number, start_time_after=start - DEMO_MATCH_BEFORE,
                                            start_time_before=end + DEMO_MATCH_AFTER, limit=1000)
    out = []
    for r in records:
        started = r.start_time or r.date_created
        if started is None:
            continue
        if started.tzinfo is None:
            started = started.replace(tzinfo=datetime.timezone.utc)
        out.append({"sid": r.sid, "from": core._normalize_us_phone(getattr(r, "from_", "") or "") or "",
                    "start": started, "duration": int(r.duration or 0)})
    return out


def match_demo_tries(tries: list[dict], twilio_calls: list[dict]) -> dict[int, dict]:
    """Pair each 'demo_tried' log with one real call to the demo line.
    Exact caller-number match within 2h first; then any unclaimed call from
    10 min before to 30 min after the VA's call. Krish's own cell never counts."""
    core = base.core
    own = core._normalize_us_phone(core.FORWARD_TO or "")
    pool = [c for c in twilio_calls if c["from"] != own]
    used, matched = set(), {}
    for t in tries:
        at = base.parse_iso(t["called_at"])
        want = {t.get("demo_caller_phone"), t.get("phone")} - {"", None}
        for c in pool:
            if c["sid"] not in used and c["from"] in want and abs(c["start"] - at) <= DEMO_MATCH_EXACT_WINDOW:
                used.add(c["sid"]); matched[t["id"]] = c
                break
    for t in tries:
        if t["id"] in matched:
            continue
        at = base.parse_iso(t["called_at"])
        for c in sorted(pool, key=lambda c: abs(c["start"] - at)):
            if c["sid"] not in used and at - DEMO_MATCH_BEFORE <= c["start"] <= at + DEMO_MATCH_AFTER:
                used.add(c["sid"]); matched[t["id"]] = c
                break
    return matched


def client_bonuses(start: datetime.datetime, end: datetime.datetime) -> list[dict]:
    """Paid signups this week that match a lead the VA reached in the 60 days before."""
    with base.db() as conn:
        signups = [dict(r) for r in conn.execute(
            "SELECT * FROM paid_signups WHERE created_at >= ? AND created_at < ?", (base.iso(start), base.iso(end)))]
    log = calls(since=start - datetime.timedelta(days=CLIENT_BONUS_WINDOW_DAYS), until=end)
    out = []
    for s in signups:
        signed = base.parse_iso(s["created_at"])
        for c in reversed(log):
            if base.parse_iso(c["called_at"]) > signed:
                continue
            same_phone = s["phone"] and c["phone"] == s["phone"]
            same_name = _norm_name(s["business"]) and _norm_name(s["business"]) == _norm_name(c["business"])
            same_email = s["email"] and s["email"] == (c.get("email_captured") or "").lower()
            if same_phone or same_name or same_email:
                out.append({"signup": s, "call": c})
                break
    return out


def week_bounds(monday: datetime.date) -> tuple[datetime.datetime, datetime.datetime]:
    tz = ZoneInfo("America/New_York")
    start = datetime.datetime.combine(monday, datetime.time(0), tz)
    return start.astimezone(datetime.timezone.utc), (start + datetime.timedelta(days=7)).astimezone(datetime.timezone.utc)


def pay_summary(monday: datetime.date) -> dict:
    start, end = week_bounds(monday)
    rate = float(base.env("VA_HOURLY_RATE", "6") or 6)
    demo_bonus = float(base.env("VA_DEMO_BONUS", "2") or 2)
    client_bonus = float(base.env("VA_CLIENT_BONUS", "25") or 25)
    with base.db() as conn:
        hours = conn.execute("SELECT COALESCE(SUM(hours), 0) AS h FROM va_hours WHERE work_date >= ? AND work_date < ?",
                             (monday.isoformat(), (monday + datetime.timedelta(days=7)).isoformat())).fetchone()["h"]
    week_calls = calls(start, end)
    tries = [c for c in week_calls if c["outcome"] == "demo_tried"]
    try:
        twilio_calls = demo_line_calls(start, end)
    except Exception as exc:  # noqa: BLE001 - show the page anyway
        base.core.log_event("va_pay_twilio_failed", error=str(exc)[:200])
        twilio_calls = None
    matched = match_demo_tries(tries, twilio_calls) if twilio_calls is not None else {}
    clients = client_bonuses(start, end)
    total = hours * rate + len(matched) * demo_bonus + len(clients) * client_bonus
    return {
        "monday": monday, "hours": hours, "rate": rate, "calls": len(week_calls),
        "reached_person": sum(1 for c in week_calls if c["answered"] == "person"),
        "tries": tries, "matched": matched, "twilio_ok": twilio_calls is not None,
        "demo_bonus": demo_bonus, "clients": clients, "client_bonus": client_bonus, "total": round(total, 2),
    }


def summary_text(s: dict) -> str:
    unverified = len(s["tries"]) - len(s["matched"])
    lines = [f"VA pay, week of {s['monday'].strftime('%b %-d')}: ${s['total']:.2f}",
             f"{s['hours']:g} hrs x ${s['rate']:g} = ${s['hours'] * s['rate']:.2f}",
             f"{len(s['matched'])} verified demo tries x ${s['demo_bonus']:g}"
             + (f" ({unverified} logged but not found in Twilio)" if unverified else ""),
             f"{len(s['clients'])} new clients x ${s['client_bonus']:g}",
             f"{s['calls']} calls logged, {s['reached_person']} reached a person."]
    if not s["twilio_ok"]:
        lines.append("Couldn't read the demo line's call log, so demo bonuses aren't counted yet.")
    return "\n".join(lines)


def last_monday(today: datetime.date) -> datetime.date:
    return today - datetime.timedelta(days=today.weekday() + 7)


def run_jobs(now):
    """Monday 9 AM ET: text Krish last week's pay summary (flag-gated)."""
    if not base.flag("VA_PAY_SUMMARY_ENABLED"):
        return
    local = now.astimezone(ZoneInfo("America/New_York"))
    if local.weekday() != 0 or local.hour < 9:
        return
    monday = last_monday(local.date())
    if not base.core.claim_request_once(f"va_pay_summary:{monday.isoformat()}"):
        return
    base.text_krish(summary_text(pay_summary(monday)))


# ---------------------------------------------------------------- routes

def require_va_auth(f):
    """Separate login for the VA (VA_USERNAME / VA_PASSWORD) so they never
    get the admin password. Same lockout as admin logins."""
    from functools import wraps

    @wraps(f)
    def decorated(*args, **kwargs):
        core = base.core
        key = "va:" + core._login_rate_limit_key()
        if core._is_locked_out(key):
            return Response("Too many failed login attempts. Try again in a few minutes.", 429)
        auth = request.authorization
        user, pw = base.env("VA_USERNAME"), base.env("VA_PASSWORD")
        if not (user and pw and auth and base.safe_equal(auth.username or "", user) and base.safe_equal(auth.password or "", pw)):
            core._record_failed_login(key)
            return Response("Login required.", 401, {"WWW-Authenticate": 'Basic realm="ColdFront VA"'})
        core._record_successful_login(key)
        return f(*args, **kwargs)

    return decorated


def _options(choices: dict | list, selected: str = "") -> str:
    items = choices.items() if isinstance(choices, dict) else [(c, c) for c in choices]
    return "".join(f"<option value='{base.esc(k)}'{' selected' if k == selected else ''}>{base.esc(v)}</option>" for k, v in items)


def _calls_table(rows: list[dict]) -> str:
    out = []
    for r in rows:
        local = base.parse_iso(r["called_at"]).astimezone(ZoneInfo(r["timezone"]))
        out.append([base.esc(local.strftime("%a %b %-d %-I:%M %p")), base.esc(r["business"]),
                    base.esc(base.core._format_phone_for_display(r["phone"])), base.esc(ANSWERED.get(r["answered"], r["answered"])),
                    base.esc(OUTCOMES.get(r["outcome"], r["outcome"])), base.esc(r.get("email_captured") or ""),
                    base.esc(r["va_name"]), base.esc(secret_shopper_line(r)), base.esc(r.get("notes") or "")])
    return base.table(["When (shop time)", "Business", "Phone", "Answered", "Outcome", "Email", "VA", "Email opener", "Notes"], out)


def _parse_local(value: str, tz_name: str) -> datetime.datetime:
    local = datetime.datetime.fromisoformat(value).replace(tzinfo=ZoneInfo(tz_name))
    return local.astimezone(datetime.timezone.utc)


def va_page():
    message = ""
    va_name = (request.authorization.username or "VA") if request.authorization else "VA"
    f = request.form
    if request.method == "POST" and f.get("action") == "hours":
        try:
            hours = float(f.get("hours", "0"))
            work_date = datetime.date.fromisoformat(f.get("work_date", ""))
            if not 0 < hours <= 16:
                raise ValueError
            with base.db() as conn:
                conn.execute("INSERT INTO va_hours (va_name, work_date, hours, created_at) VALUES (?, ?, ?, ?)",
                             (va_name, work_date.isoformat(), hours, base.iso(base.utcnow())))
                conn.commit()
            message = f"Logged {hours:g} hours for {work_date.strftime('%b %-d')}."
        except ValueError:
            message = "Hours must be a number between 0 and 16, with a date."
    elif request.method == "POST":
        tz_name = f.get("timezone", "America/New_York")
        try:
            called = _parse_local(f.get("called_at", ""), tz_name) if f.get("called_at") else base.utcnow()
            log_call(va_name, f.get("business", ""), f.get("phone", ""), called, f.get("answered", ""),
                     f.get("outcome", ""), tz_name, f.get("metro", ""), f.get("demo_caller_phone", ""),
                     f.get("email_captured", ""), f.get("notes", ""))
            message = "Saved."
        except (ValueError, KeyError) as exc:
            message = "Check the phone number and the choices." if str(exc) in ("phone", "choice") else "Check the date and time."
    tz = ZoneInfo("America/New_York")
    now_local = base.utcnow().astimezone(tz).strftime("%Y-%m-%dT%H:%M")
    recent = calls(since=base.utcnow() - datetime.timedelta(days=7))
    form = (
        f"<p><b>{base.esc(message)}</b></p>" if message else ""
    ) + (
        "<p><a href='/va/call-list'>Shops to call next</a></p>"
        "<h2>Log a call</h2><form method='post'>"
        "<label>Business<br><input name='business' required></label><br>"
        "<label>Phone you dialed<br><input name='phone' type='tel' required></label><br>"
        "<label>Metro<br><input name='metro' placeholder='Atlanta'></label><br>"
        f"<label>Shop's time zone<br><select name='timezone'>{_options(TIMEZONES)}</select></label><br>"
        f"<label>When you called (shop time; leave as now if you just called)<br><input name='called_at' type='datetime-local' value='{now_local}'></label><br>"
        f"<label>Who answered?<br><select name='answered' required>{_options(ANSWERED)}</select></label><br>"
        f"<label>Outcome<br><select name='outcome' required>{_options(OUTCOMES)}</select></label><br>"
        "<label>If they called the demo line: the number they called from (blank = the number above)<br><input name='demo_caller_phone' type='tel'></label><br>"
        "<label>Email they gave<br><input name='email_captured' type='email'></label><br>"
        "<label>Notes<br><textarea name='notes' rows='2'></textarea></label><br>"
        "<button type='submit'>Save call</button></form>"
        "<h2>Log hours</h2><form method='post'><input type='hidden' name='action' value='hours'>"
        f"<label>Date<br><input name='work_date' type='date' value='{now_local[:10]}' required></label> "
        "<label>Hours<br><input name='hours' type='number' step='0.25' min='0.25' max='16' required></label> "
        "<button type='submit'>Save hours</button></form>"
        "<h2>Your calls, last 7 days</h2>" + _calls_table(list(reversed(recent)))
    )
    return base.page("Call log", form, back="")


def admin_va_calls():
    rows = list(reversed(calls(since=base.utcnow() - datetime.timedelta(days=60))))
    links = "<p><a href='/admin/va-calls.csv'>Download all calls (CSV)</a> · <a href='/admin/secret-shopper.csv'>Secret-shopper lines for email merge (CSV)</a> · <a href='/admin/va-pay'>VA pay</a></p>"
    return base.page("VA call log (last 60 days)", links + _calls_table(rows))


def _csv_safe(value):
    """Stop spreadsheet formula injection from text the VA typed, but keep
    E.164 phone numbers (+15551234567) intact for merges."""
    if not isinstance(value, str) or not value or value[0] not in "=+-@\t\r":
        return value
    if value[0] == "+" and value[1:].isdigit():
        return value
    return "'" + value


def _csv_response(name: str, header: list[str], rows: list[list]) -> Response:
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    for r in rows:
        w.writerow([_csv_safe(c) for c in r])
    return Response(buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={name}"})


def admin_va_calls_csv():
    rows = [[r["called_at"], r["timezone"], r["business"], r["phone"], r["metro"] or "", r["answered"], r["outcome"],
             r["demo_caller_phone"] or "", r["email_captured"] or "", r["va_name"], r["notes"] or ""] for r in calls()]
    return _csv_response("va-calls.csv", ["called_at_utc", "timezone", "business", "phone", "metro", "answered", "outcome",
                                          "demo_caller_phone", "email", "va", "notes"], rows)


def admin_secret_shopper_csv():
    """One row per shop the VA called: the line to merge as {{secret_shopper_line}}
    (Instantly custom variable / send_campaign.py merge field). Blank = use the normal opener."""
    now = base.utcnow()
    rows = []
    for phone, c in first_call_by_phone().items():
        rows.append([phone, c["business"], c.get("email_captured") or "", c["answered"], secret_shopper_line(c, now)])
    return _csv_response("secret-shopper.csv", ["phone", "business", "email", "first_call_result", "secret_shopper_line"], rows)


def admin_va_pay():
    today = base.utcnow().astimezone(ZoneInfo("America/New_York")).date()
    try:
        monday = datetime.date.fromisoformat(request.args.get("week", ""))
        monday -= datetime.timedelta(days=monday.weekday())
    except ValueError:
        monday = today - datetime.timedelta(days=today.weekday())
    s = pay_summary(monday)
    prev, nxt = monday - datetime.timedelta(days=7), monday + datetime.timedelta(days=7)
    nav = f"<p><a href='?week={prev}'>&larr; {prev.strftime('%b %-d')}</a> · <a href='?week={nxt}'>{nxt.strftime('%b %-d')} &rarr;</a></p>"
    summary = "<pre>" + base.esc(summary_text(s)) + "</pre>"
    tries = []
    for t in s["tries"]:
        m = s["matched"].get(t["id"])
        local = base.parse_iso(t["called_at"]).astimezone(ZoneInfo(t["timezone"]))
        found = (f"Yes, {base.core._format_phone_for_display(m['from'])} at "
                 f"{m['start'].astimezone(ZoneInfo(t['timezone'])).strftime('%-I:%M %p')}, {m['duration']}s") if m else "Not found"
        tries.append([base.esc(local.strftime("%a %-I:%M %p")), base.esc(t["business"]), base.esc(found)])
    clients = [[base.esc(c["signup"]["business"]), base.esc(c["signup"]["created_at"][:10]), base.esc(c["call"]["called_at"][:10])]
               for c in s["clients"]]
    inner = (nav + summary + "<h2>Demo tries</h2>" + base.table(["VA call", "Business", "Reached the demo line?"], tries)
             + "<h2>New clients the VA talked to</h2>" + base.table(["Business", "Paid", "VA call"], clients))
    return base.page(f"VA pay, week of {monday.strftime('%b %-d')}", inner, back="/admin/va-calls")


def register_routes(app):
    admin = base.core.require_admin_auth
    app.add_url_rule("/va", "va_page", require_va_auth(va_page), methods=["GET", "POST"])
    app.add_url_rule("/admin/va-calls", "admin_va_calls", admin(admin_va_calls))
    app.add_url_rule("/admin/va-calls.csv", "admin_va_calls_csv", admin(admin_va_calls_csv))
    app.add_url_rule("/admin/secret-shopper.csv", "admin_secret_shopper_csv", admin(admin_secret_shopper_csv))
    app.add_url_rule("/admin/va-pay", "admin_va_pay", admin(admin_va_pay))


def on_checkout_completed(session: dict, business: str, customer_phone: str, email: str):
    ref = (session.get("client_reference_id") or "").strip()
    record_signup(customer_phone, business, email, session.get("id") or "", ref if ref.startswith("ref_") else "")
