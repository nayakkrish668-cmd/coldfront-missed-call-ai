"""Idea 4: lead pulls and the daily send, run on the server instead of the Mac.

Lead pull (OUTREACH_LEAD_PULL_ENABLED): every weekday at 7 AM Eastern, Google
Places text search finds shops for each trade in OUTREACH_TRADES (default HVAC
and plumbing) in each metro in OUTREACH_METROS, skips
any already pulled, and looks for a contact email on the shop's own website
(home page and contact page only). Shops with a phone go on the VA's call
list at /va/call-list.

Daily send (OUTREACH_SEND_ENABLED): every weekday at 8 AM Eastern, up to
OUTREACH_DAILY_CAP leads with an email are added to the Instantly campaign
INSTANTLY_CAMPAIGN_ID (HVAC) or INSTANTLY_CAMPAIGN_ID_<TRADE> (e.g.
INSTANTLY_CAMPAIGN_ID_PLUMBING), which does the sending, follow-ups,
unsubscribe link and inbox rotation. A trade with no campaign of its own
waits, so plumbers never get the HVAC emails. Each lead carries the custom
variables secret_shopper_line, city and trade. A lead waits up to
OUTREACH_VA_WAIT_DAYS (default 3) for the VA's call before going without one.
Anyone on the unsubscribe list or marked do-not-call/wrong number is skipped.
"""

import csv
import datetime
import html
import io
import re
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

from flask import request

from . import base, va

ET = ZoneInfo("America/New_York")
DEFAULT_METROS = "Atlanta, GA; Jacksonville, FL; Tampa, FL; Orlando, FL; Charlotte, NC"
# trade tag = Places search phrase, separated by semicolons.
DEFAULT_TRADES = "hvac=HVAC contractor; plumbing=plumber"
DEFAULT_TRADE = "hvac"
ADMIN_LINK = " · <a href='/admin/outreach'>Outreach</a>"
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
JUNK_EMAIL = ("example.", "sentry", "wixpress", "domain.com", "email.com", "yourdomain", "godaddy", "@2x", ".png",
              ".jpg", ".webp", ".gif", "noreply", "no-reply", "squarespace", "wordpress")


def init_db():
    with base.db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS outreach_leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                place_id TEXT UNIQUE,
                business TEXT NOT NULL,
                phone TEXT,
                email TEXT,
                website TEXT,
                address TEXT,
                metro TEXT,
                rating REAL,
                review_count INTEGER,
                source TEXT NOT NULL,
                status TEXT NOT NULL,
                pushed_at TEXT,
                error TEXT,
                created_at TEXT NOT NULL
            )"""
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_outreach_email ON outreach_leads (email)")
        # Added Dec 2026 for a second trade; existing rows were all HVAC.
        cols = {r[1] for r in conn.execute("PRAGMA table_info(outreach_leads)")}
        if "trade" not in cols:
            conn.execute(f"ALTER TABLE outreach_leads ADD COLUMN trade TEXT NOT NULL DEFAULT '{DEFAULT_TRADE}'")
        conn.commit()


def metros() -> list[str]:
    return [m.strip() for m in (base.env("OUTREACH_METROS") or DEFAULT_METROS).split(";") if m.strip()]


def trades() -> list[tuple[str, str]]:
    """[(tag, Places search phrase)] from OUTREACH_TRADES, e.g. "hvac=HVAC contractor; plumbing=plumber".
    The old single-trade OUTREACH_TRADE_QUERY still works when OUTREACH_TRADES is unset."""
    raw = base.env("OUTREACH_TRADES")
    if not raw and base.env("OUTREACH_TRADE_QUERY"):
        return [(DEFAULT_TRADE, base.env("OUTREACH_TRADE_QUERY"))]
    out = []
    for part in (raw or DEFAULT_TRADES).split(";"):
        tag, _, query = part.partition("=")
        tag = re.sub(r"[^a-z0-9_]", "", tag.strip().lower())
        if tag:
            out.append((tag, query.strip() or tag))
    return out


def campaign_for(trade: str) -> str:
    """Each trade sends from its own Instantly campaign so the wording fits. INSTANTLY_CAMPAIGN_ID stays
    the HVAC one; another trade with no INSTANTLY_CAMPAIGN_ID_<TRADE> gets no campaign and waits."""
    own = base.env(f"INSTANTLY_CAMPAIGN_ID_{trade.upper()}")
    if own:
        return own
    return base.env("INSTANTLY_CAMPAIGN_ID") if trade == DEFAULT_TRADE else ""


# ---------------------------------------------------------------- lead pull

def places_search(query: str, page_token: str = "") -> dict:
    key = base.core.GOOGLE_PLACES_API_KEY
    if not key:
        raise RuntimeError("GOOGLE_PLACES_API_KEY not set")
    body = {"textQuery": query, "pageSize": 20}
    if page_token:
        body["pageToken"] = page_token
    return base.http_json("POST", "https://places.googleapis.com/v1/places:searchText", body, {
        "X-Goog-Api-Key": key,
        "X-Goog-FieldMask": ("places.id,places.displayName,places.nationalPhoneNumber,places.websiteUri,"
                             "places.formattedAddress,places.rating,places.userRatingCount,places.businessStatus,nextPageToken"),
    })


def find_email(website: str) -> str:
    """The shop's own published contact email, from its home or contact page."""
    if not website or not website.startswith(("http://", "https://")):
        return ""
    host = urllib.parse.urlparse(website).hostname or ""
    root = website.split("#")[0].rstrip("/")
    found: list[str] = []
    for url in (root, root + "/contact", root + "/contact-us"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; ColdFrontBot/1.0)"})
            with urllib.request.urlopen(req, timeout=10) as r:
                if "html" not in (r.headers.get("Content-Type") or ""):
                    continue
                page = html.unescape(r.read(500_000).decode("utf-8", "ignore"))
        except (urllib.error.URLError, ValueError, TimeoutError, OSError):
            continue
        for e in EMAIL_RE.findall(page):
            e = e.lower().strip(".")
            if not any(j in e for j in JUNK_EMAIL) and e not in found:
                found.append(e)
        if found:
            break
    # Prefer an address on the shop's own domain.
    domain = host.removeprefix("www.")
    own = [e for e in found if domain and e.endswith("@" + domain)]
    return (own or found or [""])[0]


def add_lead(business, phone="", email="", website="", address="", metro="", place_id=None, rating=None,
             review_count=None, source="places", trade=DEFAULT_TRADE) -> bool:
    phone_e164 = base.core._normalize_us_phone(phone or "") or ""
    email = (email or "").strip().lower()
    trade = re.sub(r"[^a-z0-9_]", "", (trade or DEFAULT_TRADE).lower()) or DEFAULT_TRADE
    with base.db() as conn:
        if email and conn.execute("SELECT 1 FROM outreach_leads WHERE email = ?", (email,)).fetchone():
            return False
        if phone_e164 and conn.execute("SELECT 1 FROM outreach_leads WHERE phone = ?", (phone_e164,)).fetchone():
            return False
        cur = conn.execute(
            "INSERT OR IGNORE INTO outreach_leads (place_id, business, phone, email, website, address, metro, rating, "
            "review_count, source, status, created_at, trade) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (place_id, business[:200], phone_e164, email, website or "", address or "", metro or "", rating,
             review_count, source, "ready" if email else "no_email", base.iso(base.utcnow()), trade),
        )
        conn.commit()
        return cur.rowcount > 0


def pull_leads(limit: int | None = None) -> int:
    """The day's limit is split evenly across trades (a trade's unused share is not carried over)."""
    limit = limit or int(base.env("OUTREACH_PULL_PER_DAY", "60") or 60)
    trade_list = trades()
    share = max(1, limit // max(1, len(trade_list)))
    added = 0
    for tag, query in trade_list:
        added += _pull_trade(tag, query, min(share, limit - added))
        if added >= limit:
            break
    return added


def _pull_trade(tag: str, query: str, limit: int) -> int:
    added = 0
    for metro in metros():
        token = ""
        for _ in range(3):  # up to 60 results per metro per trade per day
            data = places_search(f"{query} in {metro}", token)
            for p in data.get("places") or []:
                if added >= limit:
                    return added
                if p.get("businessStatus", "OPERATIONAL") != "OPERATIONAL":
                    continue
                with base.db() as conn:
                    if conn.execute("SELECT 1 FROM outreach_leads WHERE place_id = ?", (p["id"],)).fetchone():
                        continue
                website = p.get("websiteUri") or ""
                if add_lead((p.get("displayName") or {}).get("text") or "", p.get("nationalPhoneNumber") or "",
                            find_email(website), website, p.get("formattedAddress") or "", metro, p["id"],
                            p.get("rating"), p.get("userRatingCount"), trade=tag):
                    added += 1
            token = data.get("nextPageToken") or ""
            if not token:
                break
    return added


# ---------------------------------------------------------------- daily push to Instantly

def leads_due(now: datetime.datetime, trade: str | None = None) -> list[dict]:
    wait = datetime.timedelta(days=int(base.env("OUTREACH_VA_WAIT_DAYS", "3") or 3))
    cap = int(base.env("OUTREACH_DAILY_CAP", "30") or 30)
    called = va.first_call_by_phone()
    blocked_phones = va.do_not_contact_phones()
    unsub = base.unsubscribed_emails()
    with base.db() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM outreach_leads WHERE status = 'ready' ORDER BY id")]
    due = []
    for r in rows:
        if trade is not None and r["trade"] != trade:
            continue
        if r["email"] in unsub or (r["phone"] and r["phone"] in blocked_phones):
            continue
        first = called.get(r["phone"])
        if first and first["outcome"] in ("not_interested",):
            continue
        waited = now - base.parse_iso(r["created_at"]) >= wait
        if first and now - base.parse_iso(first["called_at"]) < datetime.timedelta(hours=1):
            continue  # let the call land before the email does
        if first or waited or not r["phone"]:
            due.append(r)
        if len(due) >= cap:
            break
    return due


def push_due(now: datetime.datetime) -> int:
    """Daily cap is shared across trades: each trade that has a campaign gets an even slice."""
    ready = [(t, campaign_for(t)) for t, _ in trades() if campaign_for(t)]
    if not ready:
        raise RuntimeError("INSTANTLY_CAMPAIGN_ID not set")
    cap = int(base.env("OUTREACH_DAILY_CAP", "30") or 30)
    share = max(1, cap // max(1, len(ready)))
    uploaded = 0
    for tag, campaign in ready:
        uploaded += _push_trade(now, tag, campaign, leads_due(now, tag)[:share])
    return uploaded


def _push_trade(now: datetime.datetime, trade: str, campaign: str, due: list[dict]) -> int:
    if not due:
        return 0
    leads = []
    for r in due:
        city = (r["metro"] or "").split(",")[0]
        leads.append({
            "email": r["email"], "company_name": r["business"], "phone": r["phone"] or None,
            "website": r["website"] or None,
            "custom_variables": {"secret_shopper_line": va.secret_shopper_line_for(r["phone"], now), "city": city,
                                 "trade": trade},
        })
    result = base.instantly("POST", "/api/v2/leads/add", {
        "campaign_id": campaign, "leads": leads, "skip_if_in_workspace": True,
        "idempotency_key": f"coldfront-{trade}-{now.astimezone(ET).date().isoformat()}-{due[0]['id']}",
    })
    stamp = base.iso(now)
    with base.db() as conn:
        conn.executemany("UPDATE outreach_leads SET status = 'pushed', pushed_at = ? WHERE id = ?",
                         [(stamp, r["id"]) for r in due])
        conn.commit()
    base.core.log_event("outreach_pushed", trade=trade, count=len(due), uploaded=result.get("leads_uploaded"))
    return int(result.get("leads_uploaded") or 0)


def run_jobs(now):
    local = now.astimezone(ET)
    if local.weekday() >= 5:
        return
    day = local.date().isoformat()
    if (base.flag("OUTREACH_LEAD_PULL_ENABLED") and local.hour >= 7
            and base.core.claim_request_once(f"outreach_pull:{day}")):
        try:
            n = pull_leads()
            base.core.log_event("outreach_pulled", count=n)
        except Exception as exc:  # noqa: BLE001
            base.text_krish(f"⚠️ Lead pull failed today: {str(exc)[:120]}")
    if (base.flag("OUTREACH_SEND_ENABLED") and local.hour >= 8
            and base.core.claim_request_once(f"outreach_send:{day}")):
        try:
            push_due(now)
        except Exception as exc:  # noqa: BLE001
            base.text_krish(f"⚠️ Daily email batch failed today: {str(exc)[:120]}")


# ---------------------------------------------------------------- routes

def call_list() -> list[dict]:
    called = va.first_call_by_phone()
    with base.db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM outreach_leads WHERE phone != '' AND status IN ('ready', 'no_email') ORDER BY id")]
    return [r for r in rows if r["phone"] not in called][:100]


def va_call_list():
    rows = [[base.esc(r["business"]), base.esc(base.core._format_phone_for_display(r["phone"])), base.esc(r["metro"]),
             f"<a href='{base.esc(r['website'])}' rel='noreferrer' target='_blank'>site</a>" if r["website"].startswith("http") else ""]
            for r in call_list()]
    return base.page("Shops to call", "<p>Call each shop once, Monday to Friday, 8 AM to 5 PM their time. "
                     "Log every call on <a href='/va'>the call log</a>.</p>"
                     + base.table(["Business", "Phone", "Metro", "Website"], rows), back="/va")


def admin_outreach():
    message = ""
    if request.method == "POST" and request.files.get("csv"):
        text = request.files["csv"].read().decode("utf-8", "ignore")
        added = 0
        for row in csv.DictReader(io.StringIO(text)):
            row = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
            if row.get("business") or row.get("company_name"):
                added += add_lead(row.get("business") or row.get("company_name"), row.get("phone", ""),
                                  row.get("email", ""), row.get("website", ""), "", row.get("metro", ""), source="csv",
                                  trade=row.get("trade") or DEFAULT_TRADE)
        message = f"Imported {added} new leads."
    with base.db() as conn:
        counts = {r["status"]: r["n"] for r in conn.execute("SELECT status, COUNT(*) AS n FROM outreach_leads GROUP BY status")}
        by_trade = {r["trade"]: r["n"] for r in conn.execute(
            "SELECT trade, COUNT(*) AS n FROM outreach_leads WHERE status = 'ready' GROUP BY trade")}
        recent = [dict(r) for r in conn.execute("SELECT * FROM outreach_leads ORDER BY id DESC LIMIT 50")]
    due = [r for t, _ in trades() if campaign_for(t) for r in leads_due(base.utcnow(), t)]
    waiting = [t for t, _ in trades() if not campaign_for(t)]
    summary = (f"<p>Ready to email: {counts.get('ready', 0)} · already sent to Instantly: {counts.get('pushed', 0)} · "
               f"no email found: {counts.get('no_email', 0)} · next batch would send {len(due)}.</p>"
               + "<p>Ready by trade: " + (" · ".join(f"{base.esc(t)} {n}" for t, n in sorted(by_trade.items())) or "none")
               + "</p>"
               + (f"<p class='muted'>No Instantly campaign yet for: {base.esc(', '.join(waiting))} "
                  "(set INSTANTLY_CAMPAIGN_ID_&lt;TRADE&gt;). Those leads wait.</p>" if waiting else ""))
    upload = ("<h2>Import leads (CSV)</h2><form method='post' enctype='multipart/form-data'>"
              "<input type='file' name='csv' accept='.csv'> <button>Import</button></form>"
              "<p class='muted'>Columns: business, phone, email, website, metro, trade (optional, default hvac).</p>")
    rows = [[base.esc(r["business"]), base.esc(r["trade"]), base.esc(r["email"] or ""), base.esc(r["phone"] or ""),
             base.esc(r["metro"] or ""), base.esc(r["status"]), base.esc(va.secret_shopper_line_for(r["phone"]))]
            for r in recent]
    msg = f"<p><b>{base.esc(message)}</b></p>" if message else ""
    return base.page("Outreach", msg + summary + upload + "<h2>Latest leads</h2>"
                     + base.table(["Business", "Trade", "Email", "Phone", "Metro", "Status", "Opener"], rows))


def register_routes(app):
    admin = base.core.require_admin_auth
    app.add_url_rule("/admin/outreach", "admin_outreach", admin(admin_outreach), methods=["GET", "POST"])
    app.add_url_rule("/va/call-list", "va_call_list", va.require_va_auth(va_call_list))
