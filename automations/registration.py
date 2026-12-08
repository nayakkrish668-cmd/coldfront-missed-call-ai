"""Idea 1, part two: each client's own texting registration (Twilio ISV flow).

Behind AUTO_REGISTRATION_ENABLED (default off) because every submission
costs Twilio fees and files the CLIENT's business details with carriers.

Flow:
  1. After their number is bought, the client gets a one-time link to a
     short form. THEY fill it in and tick the authorization box themselves.
  2. On submit, the app creates their Secondary Customer Profile and A2P
     Trust Product in Twilio Trust Hub and submits both for review.
     The EIN goes straight into Twilio's end-user record. It is never written
     to our database or logs.
  3. run_jobs() polls Twilio: profiles approved -> brand registration;
     brand approved -> their own Messaging Service + LOW_VOLUME campaign;
     campaign verified -> their ColdFront number moves to that service.
  Krish gets a text at each approval or rejection.

Needs env: TWILIO_PRIMARY_CUSTOMER_PROFILE_SID (ColdFront's own approved
primary profile, BU...), ISV_EMAIL (where Twilio sends status mail).
"""

import secrets

from . import base

# Twilio ISV policy SIDs (Twilio docs, "ISV API onboarding", Dec 2026).
SECONDARY_PROFILE_POLICY = "RNdfbf3fae0e1107f8aded0e7cead80bf5"
A2P_TRUST_PRODUCT_POLICY = "RNb0d4771c2c98518d916a3d4cd70a8f8b"

ST_FORM_SENT = "form_sent"
ST_PROFILES = "profiles_submitted"
ST_BRAND = "brand_pending"
ST_CAMPAIGN = "campaign_pending"
ST_DONE = "done"
ST_REJECTED = "rejected"
ST_ERROR = "error"

BUSINESS_TYPES = ["Limited Liability Corporation", "Corporation", "Partnership", "Sole Proprietorship",
                  "Co-operative", "Non-profit Corporation"]
REGISTRATION_ID_TYPES = {"EIN": "USA: Employer Identification Number (EIN)"}
US_STATES = ("AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY "
             "NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY").split()


def init_db():
    with base.db() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS client_registration (
                client_number TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                legal_name TEXT,
                customer_profile_sid TEXT,
                trust_product_sid TEXT,
                brand_sid TEXT,
                messaging_service_sid TEXT,
                campaign_sid TEXT,
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS registration_tokens (
                token TEXT PRIMARY KEY,
                client_number TEXT NOT NULL,
                created_at TEXT NOT NULL,
                used_at TEXT
            )"""
        )
        conn.commit()


def get_row(client_number: str) -> dict | None:
    with base.db() as conn:
        row = conn.execute("SELECT * FROM client_registration WHERE client_number = ?", (client_number,)).fetchone()
        return dict(row) if row else None


def list_rows() -> list[dict]:
    with base.db() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM client_registration ORDER BY created_at DESC").fetchall()]


def _upsert(client_number: str, **fields):
    now = base.iso(base.utcnow())
    fields["updated_at"] = now
    existing = get_row(client_number)
    with base.db() as conn:
        if existing:
            sets = ", ".join(f"{k} = ?" for k in fields)
            conn.execute(f"UPDATE client_registration SET {sets} WHERE client_number = ?", (*fields.values(), client_number))
        else:
            fields.setdefault("status", ST_FORM_SENT)
            fields["client_number"] = client_number
            fields["created_at"] = now
            cols = ", ".join(fields)
            conn.execute(f"INSERT INTO client_registration ({cols}) VALUES ({', '.join('?' * len(fields))})",
                         tuple(fields.values()))
        conn.commit()


def new_token(client_number: str) -> str:
    token = secrets.token_urlsafe(24)
    with base.db() as conn:
        conn.execute("INSERT INTO registration_tokens (token, client_number, created_at) VALUES (?, ?, ?)",
                     (token, client_number, base.iso(base.utcnow())))
        conn.commit()
    return token


def _token_row(token: str) -> dict | None:
    with base.db() as conn:
        row = conn.execute("SELECT * FROM registration_tokens WHERE token = ?", (token,)).fetchone()
    if not row:
        return None
    row = dict(row)
    if (base.utcnow() - base.parse_iso(row["created_at"])).days > 30:
        return None
    return row


def maybe_send_form_link(owner_phone: str, client_number: str, business: str):
    if not base.flag("AUTO_REGISTRATION_ENABLED"):
        return
    core = base.core
    if not core.PUBLIC_BASE_URL:
        core.log_event("registration_link_skipped_no_base_url")
        return
    _upsert(client_number, status=ST_FORM_SENT)
    link = f"{core.PUBLIC_BASE_URL.rstrip('/')}/register/{new_token(client_number)}"
    try:
        core.send_sms(owner_phone,
                      "Last setup step: carriers need your business registered before we can text your callers "
                      f"under {business or 'your business name'}. It takes about 3 minutes: {link}",
                      core.TWILIO_NUMBER)
    except core.TwilioException as exc:
        core.log_event("registration_link_text_failed", error=str(exc))


def texting_status_note(client_number: str) -> str:
    if not base.flag("AUTO_REGISTRATION_ENABLED"):
        return ""
    row = get_row(client_number)
    if row and row["status"] == ST_DONE:
        return ""
    return " Texts to your callers start once carriers approve your texting registration (usually a few days)."


# ---------------------------------------------------------------- the form

FORM_FIELDS = [
    ("legal_name", "Legal business name (exactly as on your IRS paperwork)", "text"),
    ("ein", "EIN (9 digits)", "text"),
    ("business_type", "Business type", "select"),
    ("website", "Business website (or Google Business Profile link)", "url"),
    ("street", "Business street address", "text"),
    ("city", "City", "text"),
    ("state", "State", "state"),
    ("postal_code", "ZIP code", "text"),
    ("first_name", "Your first name", "text"),
    ("last_name", "Your last name", "text"),
    ("title", "Your title (like Owner)", "text"),
    ("email", "Your email", "email"),
    ("phone", "Your mobile number", "tel"),
]


def form_html(token: str, business: str, error: str = "", values: dict | None = None) -> str:
    values = values or {}
    rows = []
    for name, label, kind in FORM_FIELDS:
        val = "" if name == "ein" else base.esc(values.get(name, ""))
        if kind == "select":
            opts = "".join(f"<option{' selected' if values.get(name) == t else ''}>{base.esc(t)}</option>" for t in BUSINESS_TYPES)
            field = f"<select name='{name}' required>{opts}</select>"
        elif kind == "state":
            opts = "".join(f"<option{' selected' if values.get(name) == s else ''}>{s}</option>" for s in US_STATES)
            field = f"<select name='{name}' required>{opts}</select>"
        else:
            field = f"<input name='{name}' type='{kind}' value='{val}' required autocomplete='off'>"
        rows.append(f"<label>{base.esc(label)}<br>{field}</label><br><br>")
    err = f"<p style='color:#b00'>{base.esc(error)}</p>" if error else ""
    return (
        "<html><head><meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<title>Texting registration</title>{base.core._ADMIN_CSS}</head><body>"
        f"<h1>Texting registration for {base.esc(business)}</h1>"
        "<p>US carriers require every business that texts customers to register. ColdFront Studio files this "
        "with Twilio, our carrier partner, on your behalf. Your EIN is sent straight to Twilio and is not kept by us.</p>"
        f"{err}<form method='post'>{''.join(rows)}"
        "<label><input type='checkbox' name='authorized' value='1' required> I'm authorized to register this "
        "business, and the details above are correct.</label><br><br>"
        "<button type='submit'>Submit registration</button></form></body></html>"
    )


def handle_form(token: str, method: str, form) -> tuple[str, int]:
    if not base.flag("AUTO_REGISTRATION_ENABLED"):
        return "Not available.", 404
    tok = _token_row(token)
    if not tok:
        return "This link has expired. Text us and we'll send a new one.", 404
    client = base.core.get_client_row(tok["client_number"]) or {}
    business = client.get("business_name") or "your business"
    if tok.get("used_at"):
        return base.page("Already submitted", "<p>Thanks, your registration is in. We'll text you when it's approved.</p>", back=""), 200
    if method != "POST":
        return form_html(token, business), 200
    values = {name: (form.get(name) or "").strip() for name, _, _ in FORM_FIELDS}
    ein = "".join(ch for ch in values.pop("ein") if ch.isdigit())
    problems = validate(values, ein, form.get("authorized"))
    if problems:
        return form_html(token, business, problems, values), 400
    with base.db() as conn:
        claimed = conn.execute("UPDATE registration_tokens SET used_at = ? WHERE token = ? AND used_at IS NULL",
                               (base.iso(base.utcnow()), token)).rowcount
        conn.commit()
    if not claimed:
        return base.page("Already submitted", "<p>Thanks, your registration is in.</p>", back=""), 200
    try:
        submit_profiles(tok["client_number"], values, ein)
    except Exception as exc:  # noqa: BLE001 - message must never echo form contents
        base.core.log_event("registration_submit_failed", client=tok["client_number"], error=type(exc).__name__)
        _upsert(tok["client_number"], status=ST_ERROR, error=f"Submit failed: {type(exc).__name__}: {str(exc)[:160]}")
        base.text_krish(f"⚠️ Texting registration submit failed for {business}. See /admin/automations.")
        return base.page("Something went wrong", "<p>We couldn't submit that just now. Krish has been alerted "
                         "and will text you.</p>", back=""), 500
    finally:
        ein = ""  # noqa: F841 - drop the reference as soon as Twilio has it
    base.text_krish(f"📝 {business} submitted their texting registration. Twilio review is under way.")
    return base.page("Submitted", "<p>Thanks! Carriers usually approve within a few days. We'll text you "
                     "when your texting is live.</p>", back=""), 200


def validate(values: dict, ein: str, authorized) -> str:
    if len(ein) != 9:
        return "The EIN should be 9 digits."
    missing = [label for name, label, _ in FORM_FIELDS if name != "ein" and not values.get(name)]
    if missing:
        return "Please fill in: " + ", ".join(missing)
    if values["business_type"] not in BUSINESS_TYPES or values["state"] not in US_STATES:
        return "Please pick a business type and state from the list."
    if not base.core._normalize_us_phone(values["phone"]):
        return "Please enter a valid US mobile number."
    if not values["website"].lower().startswith(("http://", "https://")):
        values["website"] = "https://" + values["website"]
    if not authorized:
        return "Please tick the authorization box."
    return ""


# ---------------------------------------------------------------- Twilio calls

def submit_profiles(client_number: str, v: dict, ein: str):
    """Steps 1 and 2 of Twilio's ISV guide: secondary customer profile and
    A2P trust product, both submitted for review."""
    core = base.core
    tw = core.twilio_client
    primary = base.env("TWILIO_PRIMARY_CUSTOMER_PROFILE_SID")
    email = base.env("ISV_EMAIL") or v["email"]
    if not tw or not primary:
        raise RuntimeError("Twilio client or TWILIO_PRIMARY_CUSTOMER_PROFILE_SID not configured")
    th = tw.trusthub.v1
    profile = th.customer_profiles.create(friendly_name=f"{v['legal_name']} ({client_number})", email=email,
                                          policy_sid=SECONDARY_PROFILE_POLICY)
    _upsert(client_number, status=ST_PROFILES, legal_name=v["legal_name"], customer_profile_sid=profile.sid, error="")
    info = th.end_users.create(
        friendly_name=f"{v['legal_name']} business info",
        type="customer_profile_business_information",
        attributes={
            "business_name": v["legal_name"],
            "business_identity": "direct_customer",
            "business_industry": "CONSTRUCTION",
            "business_regions_of_operation": "USA_AND_CANADA",
            "business_registration_identifier": "EIN",
            "business_registration_number": ein,
            "business_type": v["business_type"],
            "website_url": v["website"],
        },
    )
    rep = th.end_users.create(
        friendly_name=f"{v['legal_name']} authorized rep",
        type="authorized_representative_1",
        attributes={
            "business_title": v["title"], "email": v["email"], "first_name": v["first_name"],
            "last_name": v["last_name"], "job_position": "Director",
            "phone_number": core._normalize_us_phone(v["phone"]),
        },
    )
    address = tw.addresses.create(customer_name=v["legal_name"], street=v["street"], city=v["city"],
                                  region=v["state"], postal_code=v["postal_code"], iso_country="US")
    doc = th.supporting_documents.create(friendly_name=f"{v['legal_name']} address",
                                         type="customer_profile_address",
                                         attributes={"address_sids": address.sid})
    cp = th.customer_profiles(profile.sid)
    for sid in (info.sid, rep.sid, doc.sid, primary):
        cp.customer_profiles_entity_assignments.create(object_sid=sid)
    cp.customer_profiles_evaluations.create(policy_sid=SECONDARY_PROFILE_POLICY)
    cp.update(status="pending-review")

    product = th.trust_products.create(friendly_name=f"{v['legal_name']} A2P", email=email,
                                       policy_sid=A2P_TRUST_PRODUCT_POLICY)
    a2p_info = th.end_users.create(friendly_name=f"{v['legal_name']} A2P info",
                                   type="us_a2p_messaging_profile_information",
                                   attributes={"company_type": "private"})
    tp = th.trust_products(product.sid)
    tp.trust_products_entity_assignments.create(object_sid=a2p_info.sid)
    tp.trust_products_entity_assignments.create(object_sid=profile.sid)
    tp.trust_products_evaluations.create(policy_sid=A2P_TRUST_PRODUCT_POLICY)
    tp.update(status="pending-review")
    _upsert(client_number, trust_product_sid=product.sid)


def campaign_fields(business: str) -> dict:
    """The LOW_VOLUME campaign each client gets. Text mirrors what /voice
    actually says (press 1 to get a text) so carriers see a true opt-in."""
    return {
        "description": (f"{business} texts callers who missed reaching the business by phone, only after the caller "
                        "presses 1 on the call to ask for a text, to follow up on their service request and book a visit."),
        "message_flow": (f"A customer calls {business}. If nobody answers, a recording says: 'Sorry we couldn't get to "
                         "the phone. Press 1 and we'll text you right now so we can help. Message and data rates may "
                         "apply.' Only callers who press 1 receive texts. Each text says Reply STOP to opt out."),
        "message_samples": [
            f"Hi, this is {business}. Sorry we missed your call! What can we help with? Reply STOP to opt out.",
            f"Thanks! {business} can come out Thursday between 9 and 11 AM. Does that work? Reply STOP to opt out.",
        ],
        "us_app_to_person_usecase": "LOW_VOLUME",
        "has_embedded_links": False,
        "has_embedded_phone": False,
        "opt_in_message": f"{business}: you're opted in to texts about your call. Msg & data rates may apply. Reply STOP to opt out, HELP for help.",
        "opt_out_message": f"{business}: you're unsubscribed and won't get more texts. Reply START to resubscribe.",
        "help_message": f"{business}: reply here or call us back for help. Reply STOP to opt out.",
        "opt_in_keywords": ["START"],
        "opt_out_keywords": ["STOP", "UNSUBSCRIBE", "CANCEL", "END", "QUIT"],
        "help_keywords": ["HELP", "INFO"],
    }


def advance(row: dict):
    """One polling step for one client. Safe to call repeatedly."""
    core = base.core
    tw = core.twilio_client
    if not tw:
        return
    number = row["client_number"]
    client = core.get_client_row(number) or {}
    business = client.get("business_name") or row.get("legal_name") or number
    if row["status"] == ST_PROFILES:
        th = tw.trusthub.v1
        cp_status = th.customer_profiles(row["customer_profile_sid"]).fetch().status
        tp_status = th.trust_products(row["trust_product_sid"]).fetch().status if row.get("trust_product_sid") else ""
        if any((st or "").endswith("rejected") for st in (cp_status, tp_status)):
            _upsert(number, status=ST_REJECTED, error=f"profile {cp_status}, trust product {tp_status}")
            base.text_krish(f"❌ Twilio rejected {business}'s business profile. Check Trust Hub for the reason.")
            return
        if cp_status == "twilio-approved" and tp_status == "twilio-approved":
            brand = tw.messaging.v1.brand_registrations.create(
                customer_profile_bundle_sid=row["customer_profile_sid"],
                a2p_profile_bundle_sid=row["trust_product_sid"],
                skip_automatic_sec_vet=True,
            )
            _upsert(number, status=ST_BRAND, brand_sid=brand.sid)
    elif row["status"] == ST_BRAND:
        brand = tw.messaging.v1.brand_registrations(row["brand_sid"]).fetch()
        if brand.status == "FAILED":
            _upsert(number, status=ST_REJECTED, error=f"brand failed: {getattr(brand, 'failure_reason', '')}"[:300])
            base.text_krish(f"❌ {business}'s texting brand was rejected. Check Twilio for the reason.")
            return
        if brand.status == "APPROVED":
            base_url = core.PUBLIC_BASE_URL.rstrip("/")
            service = tw.messaging.v1.services.create(
                friendly_name=f"{business} (ColdFront)"[:64],
                inbound_request_url=f"{base_url}/sms" if base_url else None,
                use_inbound_webhook_on_number=True,
            )
            campaign = tw.messaging.v1.services(service.sid).us_app_to_person.create(
                brand_registration_sid=row["brand_sid"], **campaign_fields(business))
            _upsert(number, status=ST_CAMPAIGN, messaging_service_sid=service.sid, campaign_sid=campaign.sid)
    elif row["status"] == ST_CAMPAIGN:
        campaign = tw.messaging.v1.services(row["messaging_service_sid"]).us_app_to_person(row["campaign_sid"]).fetch()
        status = getattr(campaign, "campaign_status", "")
        if status == "FAILED":
            _upsert(number, status=ST_REJECTED, error="campaign failed")
            base.text_krish(f"❌ {business}'s texting campaign was rejected. Check Twilio for the reason.")
        elif status == "VERIFIED":
            move_number_to_service(number, row["messaging_service_sid"])
            _upsert(number, status=ST_DONE)
            base.text_krish(f"✅ {business}'s texting registration is approved and their number is on it.")
            owner = client.get("forward_to")
            if owner:
                try:
                    core.send_sms(owner, "Good news: carriers approved your texting registration, so ColdFront now "
                                  "texts your missed callers under your business name.", core.TWILIO_NUMBER)
                except core.TwilioException as exc:
                    core.log_event("registration_done_text_failed", error=str(exc))


def move_number_to_service(client_number: str, service_sid: str):
    core = base.core
    tw = core.twilio_client
    numbers = tw.incoming_phone_numbers.list(phone_number=client_number, limit=1)
    if not numbers:
        raise RuntimeError("client number not found in Twilio account")
    pn_sid = numbers[0].sid
    if core.TWILIO_MESSAGING_SERVICE_SID:
        try:
            tw.messaging.v1.services(core.TWILIO_MESSAGING_SERVICE_SID).phone_numbers(pn_sid).delete()
        except core.TwilioException as exc:
            core.log_event("registration_detach_shared_failed", error=str(exc))
    tw.messaging.v1.services(service_sid).phone_numbers.create(phone_number_sid=pn_sid)


def run_jobs(now):
    if not base.flag("AUTO_REGISTRATION_ENABLED"):
        return
    with base.db() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM client_registration WHERE status IN (?, ?, ?)", (ST_PROFILES, ST_BRAND, ST_CAMPAIGN)).fetchall()]
    for row in rows:
        try:
            advance(row)
        except Exception as exc:  # noqa: BLE001 - one client's failure must not stop the others
            base.core.log_event("registration_advance_failed", client=row["client_number"], error=str(exc)[:200])
