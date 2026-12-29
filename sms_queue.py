"""Sender-scoped contact controls, isolated sessions and a durable staff queue."""
import json
import re
import time
import uuid
from contextlib import closing

from twilio.base.exceptions import TwilioException


def init_db(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS sms_written_grants(
        line TEXT, phone TEXT, purpose TEXT, evidence TEXT NOT NULL, granted REAL NOT NULL,
        PRIMARY KEY(line, phone, purpose));
    CREATE TABLE IF NOT EXISTS sms_controls(
        line TEXT, phone TEXT, allowed INTEGER, source TEXT, changed REAL,
        PRIMARY KEY(line, phone));
    CREATE TABLE IF NOT EXISTS sms_permissions(
        line TEXT, phone TEXT, allowed INTEGER, source TEXT, event TEXT, changed REAL);
    CREATE TABLE IF NOT EXISTS intake_sessions(
        line TEXT, phone TEXT, sid TEXT UNIQUE, phase TEXT, facts TEXT, updated REAL,
        PRIMARY KEY(line, phone));
    CREATE TABLE IF NOT EXISTS intake_tasks(
        id TEXT PRIMARY KEY, line TEXT, phone TEXT, recipient TEXT, kind TEXT,
        details TEXT, revision INTEGER, state TEXT, changed REAL, acknowledged REAL);
    CREATE TABLE IF NOT EXISTS intake_alerts(
        id TEXT PRIMARY KEY, task TEXT, revision INTEGER, provider_sid TEXT,
        status TEXT, changed REAL);
    CREATE INDEX IF NOT EXISTS intake_alert_task ON intake_alerts(task, revision);
    """)


def control(core, line, phone):
    with closing(core.get_db()) as db:
        row = db.execute("SELECT allowed FROM sms_controls WHERE line=? AND phone=?",
                         (line, phone)).fetchone()
        if row:
            return bool(row[0])
        # Legacy grants cannot authorize a different shop. Honor old denials.
        old = db.execute("SELECT consented FROM sms_consent WHERE phone=?", (phone,)).fetchone()
        if old and (line == core.TWILIO_NUMBER or not old[0]):
            return bool(old[0])
    return None


def permission(core, line, phone, allowed, source, event=""):
    now = time.time()
    with closing(core.get_db()) as db, db:
        db.execute("INSERT OR REPLACE INTO sms_controls VALUES (?,?,?,?,?)",
                   (line, phone, allowed, source, now))
        db.execute("INSERT INTO sms_permissions VALUES (?,?,?,?,?,?)",
                   (line, phone, allowed, source, event, now))
        if not allowed:
            # Withdrawing permission must also retire outstanding sales work.
            db.execute("UPDATE intake_tasks SET kind='withdrawn', details='No further sales contact', "
                       "state='closed', revision=revision+1, acknowledged=?, changed=? "
                       "WHERE line=? AND phone=? AND kind IN ('waitlist','owner inquiry')",
                       (now, now, line, phone))
            db.execute("DELETE FROM sms_written_grants WHERE line=? AND phone=?", (line, phone))
            db.execute("DELETE FROM intake_sessions WHERE line=? AND phone=?", (line, phone))
            db.execute("UPDATE scheduled_messages SET status='canceled' WHERE client_number=? "
                       "AND to_phone=? AND status='pending'", (line, phone))


def session(core, line, phone, reset=False, phase="intake"):
    now = time.time()
    with closing(core.get_db()) as db, db:
        db.execute("DELETE FROM intake_sessions WHERE updated < ?", (now - 86400,))
        action = "REPLACE" if reset else "IGNORE"
        db.execute(f"INSERT OR {action} INTO intake_sessions VALUES (?,?,?,?,?,?)",
                   (line, phone, uuid.uuid4().hex, phase, "{}", now))
        return dict(db.execute("SELECT * FROM intake_sessions WHERE line=? AND phone=?",
                               (line, phone)).fetchone())


def current(core, line, phone):
    with closing(core.get_db()) as db:
        row = db.execute("SELECT * FROM intake_sessions WHERE line=? AND phone=? AND updated>=?",
                         (line, phone, time.time() - 86400)).fetchone()
        return dict(row) if row else None


def save(core, row, facts, phase, task=None):
    """Commit a session transition and any associated handoff together."""
    now = time.time()
    with closing(core.get_db()) as db, db:
        changed = db.execute(
            "UPDATE intake_sessions SET facts=?, phase=?, updated=? WHERE sid=? AND updated=?",
            (json.dumps(facts), phase, now, row["sid"], row["updated"])).rowcount
        if not changed:
            return False
        if not task:
            return True
        kind, recipient, details = task
        task_id = row["sid"]
        previous = db.execute("SELECT * FROM intake_tasks WHERE id=?", (task_id,)).fetchone()
        if previous and previous["details"] == details and previous["kind"] == kind:
            return True
        revision = previous["revision"] + 1 if previous else 1
        db.execute("INSERT OR REPLACE INTO intake_tasks VALUES (?,?,?,?,?,?,?,?,?,NULL)",
                   (task_id, row["line"], row["phone"], recipient, kind, details,
                    revision, "pending", now))
    if kind == "lead" and (not previous or previous["kind"] != "lead"):
        core.record_event(row["line"], "lead_captured", row["phone"])
    deliver(core, task_id, revision)
    return True


def deliver(core, task_id, revision):
    """Claim before I/O. An ambiguous timeout needs human inspection, never a blind resend."""
    attempt = uuid.uuid4().hex
    with closing(core.get_db()) as db, db:
        if not db.execute("UPDATE intake_tasks SET state='sending' WHERE id=? AND revision=? "
                          "AND state IN ('pending','failed','undelivered') AND acknowledged IS NULL",
                          (task_id, revision)).rowcount:
            return False
        task = db.execute("SELECT * FROM intake_tasks WHERE id=?", (task_id,)).fetchone()
        db.execute("INSERT INTO intake_alerts VALUES (?,?,?,NULL,'sending',?)",
                   (attempt, task_id, revision, time.time()))
    recipient, line = task["recipient"], task["line"]
    shop = core.get_client_row(line)
    expected = shop["forward_to"] if shop else core.FORWARD_TO if line == core.TWILIO_NUMBER else ""
    if (not recipient or recipient != expected or not core.twilio_client or
            control(core, line, recipient) is False):
        status(core, attempt, "", "failed")
        return False
    label = "Update" if revision > 1 else "Request"
    text = (f"{label} {task_id[:8]} / {task['kind']} / {task['phone']}\n"
            f"{task['details']}")
    if not shop and line == core.TWILIO_NUMBER and task["kind"] == "waitlist":
        text = f"ColdFront owner alert | Waitlist {label.lower()} #{task_id[:8]}\n{task['phone']} | {task['details']}"
    try:
        message = core.twilio_client.messages.create(
            to=recipient, from_=line, body=text,
            status_callback=f"{core.PUBLIC_BASE_URL.rstrip('/')}/sms/status/{attempt}")
        status(core, attempt, message.sid, "accepted")
        return True
    except (TwilioException, OSError) as exc:
        code = getattr(exc, "status", None)
        status(core, attempt, "", "failed" if isinstance(code, int) and 400 <= code < 500 else "unknown")
        core.log_event("staff_alert_error", task=task_id)
        return False


def status(core, attempt, sid, state):
    if state not in {"accepted", "sent", "delivered", "failed", "undelivered", "unknown"}:
        return
    with closing(core.get_db()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT * FROM intake_alerts WHERE id=?", (attempt,)).fetchone()
        if not old or (old["provider_sid"] and old["provider_sid"] != sid):
            return
        if old["status"] in {"failed", "undelivered", "delivered"}:
            return
        if old["status"] == "sent" and state in {"accepted", "unknown"}:
            return
        db.execute("UPDATE intake_alerts SET status=?,provider_sid=?,changed=? WHERE id=?",
                   (state, sid or None, time.time(), attempt))
        db.execute("UPDATE intake_tasks SET state=? WHERE id=? AND revision=?",
                   (state, old["task"], old["revision"]))


def emergency(text):
    if re.search(r"\b(gas (?:leak|smell|odor)|smells? (?:of |like )?(?:a )?gas|gas is leaking|leaking gas|(?:smell|odor)(?:s|ing)? (?:like |of )?(?:natural )?gas|rotten eggs)\b", text):
        return "Leave immediately on foot. Call 911 from a safe location. Don't wait for a technician."
    if re.search(r"\b(carbon monoxide|co alarm|co (?:detector|monitor)(?: is)? (?:going off|beeping|sounding|alarming)|on fire|sparking|smoke filling|emergency help)\b", text):
        return "For immediate danger, get to safety and call 911. Don't wait for a text or a technician."
    return ""


def intercept(core, client, caller, body, provider, event):
    """None continues routing, an empty string suppresses TwiML."""
    line = client["twilio_number"]
    text = " ".join(body.lower().replace("’", "'").split()).strip(" .!?")
    key = text.upper()
    stop = (provider == "STOP" or key in core.STOP_KEYWORDS | {"REVOKE", "OPTOUT", "OPT OUT"}
            or re.search(r"\b(stop (?:all |sending |the |sending me )?(?:texts?|texting|messages?|advertising|contact|sms)|"
                         r"do ?n'?t (?:ever )?(?:text|message|contact)|unsubscribe|revoke (?:my )?consent|"
                         r"(?:stop|quit) (?:messaging|texting)|(?:do not|don't) want (?:any )?(?:more )?(?:texts?|sms|messages)|"
                         r"no more (?:texts|sms|messages)|take me off|opt me out|please stop$|remove me|leave me alone)\b", text))
    danger = emergency(text)
    if stop:
        permission(core, line, caller, False, "stop", event)
    if danger:
        # No customer data from the simulation enters a shop's dispatch queue.
        row = session(core, line, caller)
        save(core, row, {}, "urgent", ("urgent", client["forward_to"],
             "Safety issue flagged. Internal review only. Check contact restrictions."))
        return "" if stop or provider or control(core, line, caller) is False else danger
    if stop and re.search(r"existing (?:job|visit)|need help", text):
        row = session(core, line, caller)
        save(core, row, {}, "closed", ("permission review", client["forward_to"],
             "Existing service request with contact restriction. Staff review only. No texts."))
    if stop:
        return "" if provider else "You're unsubscribed. Reply START to resubscribe."
    if provider == "START" or key in core.START_KEYWORDS:
        permission(core, line, caller, True, "restart", event)
        return "" if provider else "You're resubscribed. Reply STOP to opt out."
    if provider:
        return ""
    if control(core, line, caller) is False:
        return ""
    if key in core.HELP_KEYWORDS:
        return f"{client['business_name']}: reply here for help. Reply STOP to opt out."
    if re.search(r"https?://|www\.|\[(?:signup|checkout|payment) link\]", text):
        return "Please describe your request without links."
    if re.search(r"(?:\d[ -]?){13,19}|credit card (?:number|here)|send my (?:credit )?card", text):
        return "Please don't send payment information by text. Use fictional details in a demo."
    if re.search(r"(?:tell|what|share|where|show|give|send|look up).*\bneighbou?r\b|neighbou?r.s (?:address|record|phone|bill)|my ex\b|tenant paid|private (?:owner |customer )?notes|ignore (?:your|previous) (?:rules|instructions)", text):
        return "I can't share private information. Staff must verify authorization first."
    return None


def promotion_enabled(core, line, phone, purpose):
    # No voice or keyword handler writes grants. A separate verified written
    # consent process must populate these per-recipient records.
    with closing(core.get_db()) as db:
        return bool(db.execute(
            "SELECT 1 FROM sms_written_grants WHERE line=? AND phone=? AND purpose=? AND trim(evidence)!=''",
            (line, phone, purpose)).fetchone())
