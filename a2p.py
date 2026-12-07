"""
Per-client A2P 10DLC registration (Twilio's ISV flow)
------------------------------------------------------
Carriers only deliver a client's texts if THAT client's business is
registered as its own Brand with its own Campaign. ColdFront's own
Primary Customer Profile / Brand only covers ColdFront's own messaging
(the demo line and onboarding texts), never a client's missed-call texts.

For every new client this module:
  1. creates a Secondary Customer Profile with the client's business
     details, address and authorized representative, assigns it to
     ColdFront's Primary Customer Profile and submits it for review;
  2. creates an A2P TrustProduct (messaging profile) and submits it;
  3. creates a BrandRegistration                   <-- Twilio charges here
  4. waits until the brand is APPROVED, then creates a dedicated
     Messaging Service and a Campaign (UsAppToPerson) <-- and here
  5. waits until the campaign is VERIFIED, then puts the client's number
     into that Messaging Service.

Until step 5 finishes, the app holds every outbound text from that
client's number (see `RegistrationStore.outbound_allowed`).

Steps follow https://www.twilio.com/docs/messaging/compliance/a2p-10dlc/onboarding-isv-api

This module deliberately has no third-party imports: the Twilio client is
passed in, so the whole flow can be unit tested with a mock.
"""

import datetime
import json
import re
import time
from contextlib import closing

# ---- Twilio constants from the ISV API guide (do not change) -------------
SECONDARY_PROFILE_POLICY_SID = "RNdfbf3fae0e1107f8aded0e7cead80bf5"
A2P_TRUST_PRODUCT_POLICY_SID = "RNb0d4771c2c98518d916a3d4cd70a8f8b"

# ---- Registration statuses (our own, stored in client_registrations) -----
AWAITING_DETAILS = "awaiting_details"   # number bought, waiting on the client's form
DETAILS_RECEIVED = "details_received"   # form in, Twilio submission not finished yet
BRAND_PENDING = "brand_pending"         # brand submitted, waiting on TCR
CAMPAIGN_PENDING = "campaign_pending"   # campaign submitted, waiting on vetting
APPROVED = "approved"                   # campaign verified + number attached: texts flow
NEEDS_ATTENTION = "needs_attention"     # rejected or repeatedly erroring: Krish has to look
CANCELED = "canceled"                   # client churned; campaign + service torn down

# Everything that is not APPROVED holds the client's outbound texts, except
# CANCELED (the number is being released anyway).
HOLDING_STATUSES = {AWAITING_DETAILS, DETAILS_RECEIVED, BRAND_PENDING, CAMPAIGN_PENDING, NEEDS_ATTENTION}

STATUS_LABELS = {
    AWAITING_DETAILS: "Waiting on client's form",
    DETAILS_RECEIVED: "Submitting to Twilio",
    BRAND_PENDING: "Brand in review",
    CAMPAIGN_PENDING: "Campaign in review",
    APPROVED: "Approved, texting live",
    NEEDS_ATTENTION: "Needs attention",
    CANCELED: "Canceled",
}

MAX_STEP_ATTEMPTS = 3
LOCK_SECONDS = 180

# ---- Form choices (Twilio Trust Hub values) ------------------------------
BUSINESS_TYPES = [
    "Limited Liability Corporation",
    "Corporation",
    "Sole Proprietorship",
    "Partnership",
    "Co-operative",
    "Non-profit Corporation",
]
BUSINESS_INDUSTRIES = [
    "CONSTRUCTION",
    "PROFESSIONAL_SERVICES",
    "REAL_ESTATE",
    "ENERGY",
    "AUTOMOTIVE",
    "RETAIL",
]
JOB_POSITIONS = ["Director", "GM", "VP", "CEO", "CFO", "General Counsel", "Other"]
US_STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA",
    "KS", "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM",
    "NY", "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA",
    "WV", "WI", "WY", "PR",
}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")
_URL_RE = re.compile(r"^https?://[^\s/]+\.[^\s/]+", re.IGNORECASE)


class EvaluationError(Exception):
    """Twilio's compliance evaluation said the submitted details are not
    compliant. Retrying won't help; the details have to change."""


class RegistrationRejected(Exception):
    """The brand or campaign came back FAILED/SUSPENDED."""


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


def _iso(dt: datetime.datetime | None = None) -> str:
    return (dt or _now()).isoformat()


def _clean(value, max_len: int = 120) -> str:
    text = "".join(ch for ch in str(value or "") if ch == " " or (ch.isprintable() and ch not in "\r\n\t"))
    return text.strip()[:max_len]


def normalize_us_phone(raw: str) -> str | None:
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return None


def mask_ein(ein: str) -> str:
    digits = re.sub(r"\D", "", ein or "")
    return f"XX-XXX{digits[-4:]}" if len(digits) >= 4 else ""


# ---------------------------------------------------------------------------
# Form validation
# ---------------------------------------------------------------------------
def validate_details(form) -> tuple[dict, list[str]]:
    """Checks the client's registration form. Returns (details, errors);
    details is only usable when errors is empty."""
    get = lambda k, n=120: _clean(form.get(k, ""), n)  # noqa: E731
    errors: list[str] = []
    d = {
        "legal_name": get("legal_name"),
        "business_type": get("business_type", 60),
        "ein": re.sub(r"\D", "", form.get("ein", "") or ""),
        "industry": get("industry", 40) or "CONSTRUCTION",
        "website_url": get("website_url", 200),
        "street": get("street"),
        "street2": get("street2"),
        "city": get("city", 80),
        "state": get("state", 2).upper(),
        "postal_code": get("postal_code", 10),
        "rep_first_name": get("rep_first_name", 60),
        "rep_last_name": get("rep_last_name", 60),
        "rep_email": get("rep_email", 120),
        "rep_phone": normalize_us_phone(form.get("rep_phone", "")) or "",
        "rep_title": get("rep_title", 60),
        "rep_position": get("rep_position", 40),
    }
    if len(d["legal_name"]) < 2:
        errors.append("Enter your legal business name exactly as it appears on your IRS EIN letter.")
    if d["business_type"] not in BUSINESS_TYPES:
        errors.append("Pick your business type.")
    if len(d["ein"]) != 9:
        errors.append("Your EIN should be 9 digits (like 12-3456789).")
    else:
        d["ein"] = f"{d['ein'][:2]}-{d['ein'][2:]}"
    if d["industry"] not in BUSINESS_INDUSTRIES:
        errors.append("Pick your industry.")
    if d["website_url"] and not d["website_url"].lower().startswith(("http://", "https://")):
        d["website_url"] = "https://" + d["website_url"]
    if not _URL_RE.match(d["website_url"]):
        errors.append("Enter your business website (carriers require one), like https://yourbusiness.com.")
    if not d["street"] or not d["city"]:
        errors.append("Enter your business street address and city.")
    if d["state"] not in US_STATES:
        errors.append("Enter your state as two letters, like GA.")
    if not re.fullmatch(r"\d{5}(-\d{4})?", d["postal_code"]):
        errors.append("Enter a 5-digit ZIP code.")
    if not d["rep_first_name"] or not d["rep_last_name"]:
        errors.append("Enter the first and last name of the person authorized to register the business.")
    if not _EMAIL_RE.match(d["rep_email"]):
        errors.append("Enter a valid email for the authorized person.")
    if not d["rep_phone"]:
        errors.append("Enter a valid US phone number for the authorized person.")
    if not d["rep_title"]:
        errors.append("Enter the authorized person's title (for example Owner).")
    if d["rep_position"] not in JOB_POSITIONS:
        errors.append("Pick the authorized person's position.")
    if not form.get("confirm"):
        errors.append("Check the box to confirm these details match your IRS records.")
    return d, errors


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS client_registrations (
    client_number TEXT PRIMARY KEY,
    business_name TEXT,
    business_trade TEXT,
    contact_phone TEXT,
    status TEXT NOT NULL,
    details TEXT,
    sids TEXT NOT NULL DEFAULT '{}',
    brand_status TEXT,
    campaign_status TEXT,
    last_error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    lock_until REAL,
    alerted TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    details_submitted_at TEXT,
    status_changed_at TEXT,
    approved_at TEXT
)
"""

_UPDATABLE = {
    "business_name", "business_trade", "contact_phone", "status", "details", "sids", "brand_status",
    "campaign_status", "last_error", "attempts", "alerted", "details_submitted_at", "approved_at",
}


class RegistrationStore:
    def __init__(self, connect):
        self._connect = connect

    def init(self):
        with closing(self._connect()) as conn:
            conn.execute(SCHEMA)
            conn.commit()

    @staticmethod
    def _decode(row) -> dict | None:
        if row is None:
            return None
        reg = dict(row)
        reg["sids"] = json.loads(reg.get("sids") or "{}")
        reg["details"] = json.loads(reg["details"]) if reg.get("details") else None
        return reg

    def get(self, client_number: str) -> dict | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM client_registrations WHERE client_number = ?", (client_number,)
            ).fetchone()
        return self._decode(row)

    def list(self, statuses: set[str] | None = None) -> list[dict]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM client_registrations ORDER BY created_at DESC").fetchall()
        regs = [self._decode(r) for r in rows]
        return [r for r in regs if statuses is None or r["status"] in statuses]

    def create(self, client_number: str, business_name: str, business_trade: str = "", contact_phone: str = ""):
        now = _iso()
        with closing(self._connect()) as conn:
            conn.execute(
                "INSERT OR IGNORE INTO client_registrations (client_number, business_name, business_trade, "
                "contact_phone, status, created_at, updated_at, status_changed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (client_number, business_name, business_trade, contact_phone, AWAITING_DETAILS, now, now, now),
            )
            conn.commit()

    def update(self, client_number: str, **fields):
        fields = {k: v for k, v in fields.items() if k in _UPDATABLE}
        if not fields:
            return
        for key in ("sids", "details"):
            if key in fields and not isinstance(fields[key], (str, type(None))):
                fields[key] = json.dumps(fields[key])
        now = _iso()
        fields["updated_at"] = now
        if "status" in fields:
            fields["status_changed_at"] = now
        sets = ", ".join(f"{k} = ?" for k in fields)
        with closing(self._connect()) as conn:
            conn.execute(
                f"UPDATE client_registrations SET {sets} WHERE client_number = ?",
                (*fields.values(), client_number),
            )
            conn.commit()

    def save_details(self, client_number: str, details: dict) -> bool:
        """Stores the client's form and queues it for submission. Refused
        once a brand exists for this client (a second brand means a second
        fee); before that a resubmission starts the profile over."""
        reg = self.get(client_number)
        if not reg or reg["status"] not in (AWAITING_DETAILS, NEEDS_ATTENTION) or reg["sids"].get("brand"):
            return False
        self.update(
            client_number, details=details, sids={}, status=DETAILS_RECEIVED, attempts=0,
            last_error=None, alerted=None, details_submitted_at=_iso(),
        )
        return True

    def claim(self, client_number: str, seconds: int = LOCK_SECONDS) -> bool:
        """Short lease so two workers/threads never run the same
        registration's Twilio steps at once (that could buy two brands)."""
        now = time.time()
        with closing(self._connect()) as conn:
            cur = conn.execute(
                "UPDATE client_registrations SET lock_until = ? WHERE client_number = ? "
                "AND (lock_until IS NULL OR lock_until < ?)",
                (now + seconds, client_number, now),
            )
            conn.commit()
            return cur.rowcount == 1

    def release(self, client_number: str):
        with closing(self._connect()) as conn:
            conn.execute("UPDATE client_registrations SET lock_until = NULL WHERE client_number = ?", (client_number,))
            conn.commit()

    def outbound_allowed(self, from_number: str) -> bool:
        """False while a registration for this number exists and isn't
        approved. Numbers with no registration row (the demo line, and
        clients set up before per-client registration) are unaffected."""
        if not from_number:
            return True
        reg = self.get(from_number)
        return reg is None or reg["status"] not in HOLDING_STATUSES


# ---------------------------------------------------------------------------
# Campaign wording and the hosted SMS privacy/terms pages
# ---------------------------------------------------------------------------
def build_campaign(business: str, trade: str, opt_in_prompt: str, first_text: str, help_phone: str,
                   privacy_url: str, terms_url: str, stop_keywords, help_keywords) -> dict:
    """The fields TCR vets. Must describe exactly how a caller agrees to be
    texted (pressing 1 on the call) and include real sample messages."""
    business = business or "the business"
    trade = trade or "home services"
    return {
        "description": (
            f"{business} is a {trade} business. It sends one-to-one conversational text messages to people "
            f"who called {business} and whose call was not answered, only after the caller pressed 1 during "
            "the call to agree to receive a text. The messages follow up on the caller's service request, "
            "answer their questions, help schedule an appointment and remind them of an appointment they booked."
        ),
        "message_flow": (
            f"End users opt in by calling {business}'s phone line. When the call is not answered, an automated "
            f"voice prompt says: \"{opt_in_prompt}\" Only callers who press 1 are texted; callers who do not "
            f"press 1 are never texted. The first text names {business} and says \"Reply STOP to opt out.\" "
            "Replying STOP, UNSUBSCRIBE, CANCEL, END or QUIT stops all messages; HELP returns contact "
            f"information. SMS privacy policy: {privacy_url} . SMS terms: {terms_url} ."
        ),
        "message_samples": [
            first_text,
            f"Thanks for the details. We can have someone out tomorrow between 9 and 11 AM. "
            f"What's the address for the visit? - {business}",
            f"Reminder from {business}: your appointment is tomorrow at 10:00 AM. Reply C to confirm. "
            "Reply STOP to opt out.",
        ],
        "opt_out_message": (
            f"You've been unsubscribed from {business} text messages and won't receive any more. "
            "Reply START to resubscribe."
        ),
        "opt_out_keywords": sorted(stop_keywords),
        "help_message": (
            f"{business}: text us here for help with your service request, or call {help_phone}. "
            "Reply STOP to opt out. Msg & data rates may apply."
        ),
        "help_keywords": sorted(help_keywords),
        "privacy_policy_url": privacy_url,
        "terms_and_conditions_url": terms_url,
    }


def privacy_policy_text(business: str) -> list[str]:
    b = business or "This business"
    return [
        f"{b} uses text messaging to follow up with people who call {b} and agree, by pressing 1 during "
        "the call, to receive a text.",
        "We collect your phone number and the messages you send us so we can respond to your service "
        "request and schedule appointments. Messages may be processed by our service providers "
        "(ColdFront Studio and its telecom and AI providers) only to deliver this service.",
        "No mobile information will be shared with third parties or affiliates for marketing or "
        "promotional purposes. Text messaging originator opt-in data and consent will not be shared "
        "with any third parties.",
        "Reply STOP at any time to stop receiving texts, or HELP for help.",
    ]


def terms_text(business: str) -> list[str]:
    b = business or "This business"
    return [
        f"Program: {b} missed-call text follow-up. You only receive texts after you press 1 during a call "
        f"to {b} to agree to them.",
        "Messages are conversational replies about your service request and appointment reminders. "
        "Message frequency varies with your conversation.",
        "Message and data rates may apply.",
        "Reply STOP to cancel at any time; you'll get one confirmation and no further texts. "
        "Reply HELP for help.",
        "Carriers are not liable for delayed or undelivered messages.",
    ]


# ---------------------------------------------------------------------------
# The Twilio side
# ---------------------------------------------------------------------------
def _format_evaluation(results) -> str:
    """Pulls the human-readable failure reasons out of an evaluation."""
    reasons = []
    for item in results or []:
        if not isinstance(item, dict) or item.get("passed", True):
            continue
        fields = [
            f"{f.get('friendly_name') or f.get('object_field')}: {f.get('failure_reason')}"
            for f in item.get("fields") or [] if isinstance(f, dict) and not f.get("passed", True)
        ]
        reasons.append(f"{item.get('friendly_name') or item.get('object_type')}: "
                       f"{item.get('failure_reason') or ''} {'; '.join(fields)}".strip())
    return " | ".join(reasons)[:900] or "not compliant (no reason given)"


def _format_errors(errors) -> str:
    out = []
    for e in errors or []:
        if isinstance(e, dict):
            out.append(str(e.get("description") or e.get("message") or e.get("error_code") or e))
        else:
            out.append(str(e))
    return "; ".join(out)[:900]


class Registrar:
    """Drives one client's registration forward a step at a time. Every
    Twilio object's SID is saved the moment it's created, so a crash or a
    Twilio error part-way through resumes where it stopped instead of
    creating (and paying for) anything twice."""

    def __init__(self, tw, store: RegistrationStore, *, primary_profile_sid: str, isv_email: str,
                 sms_webhook_url: str, campaign_builder, usecase: str = "LOW_VOLUME",
                 low_volume_brand: bool = True, shared_messaging_service_sid: str = "", log=None):
        self.tw = tw
        self.store = store
        self.primary_profile_sid = primary_profile_sid
        self.isv_email = isv_email
        self.sms_webhook_url = sms_webhook_url
        self.campaign_builder = campaign_builder
        self.usecase = usecase
        self.low_volume_brand = low_volume_brand
        self.shared_messaging_service_sid = shared_messaging_service_sid
        self.log = log or (lambda *a, **k: None)

    # ---- bookkeeping ---------------------------------------------------
    def _set_sid(self, reg: dict, key: str, value: str):
        reg["sids"][key] = value
        self.store.update(reg["client_number"], sids=reg["sids"])

    def _set(self, reg: dict, **fields):
        reg.update(fields)
        self.store.update(reg["client_number"], **fields)

    # ---- public --------------------------------------------------------
    def advance(self, client_number: str) -> tuple[str | None, str | None]:
        """Runs whatever steps can run now. Returns (old_status, new_status)."""
        reg = self.store.get(client_number)
        if not reg:
            return None, None
        old = reg["status"]
        if old not in (DETAILS_RECEIVED, BRAND_PENDING, CAMPAIGN_PENDING):
            return old, old
        if not self.store.claim(client_number):
            return old, old
        try:
            if reg["status"] == DETAILS_RECEIVED:
                self._submit_profile(reg)
                self._submit_trust_product(reg)
                self._create_brand(reg)
                self._set(reg, status=BRAND_PENDING, attempts=0, last_error=None)
            if reg["status"] == BRAND_PENDING and self._brand_approved(reg):
                self._create_campaign(reg)
                self._set(reg, status=CAMPAIGN_PENDING, attempts=0, last_error=None)
            if reg["status"] == CAMPAIGN_PENDING and self._campaign_verified(reg):
                self._attach_number(reg)
                self._set(reg, status=APPROVED, attempts=0, last_error=None, approved_at=_iso())
        except (EvaluationError, RegistrationRejected) as exc:
            self._set(reg, status=NEEDS_ATTENTION, last_error=str(exc)[:1000])
            self.log("a2p_registration_needs_attention", client=client_number, error=str(exc)[:300])
        except Exception as exc:  # noqa: BLE001 - Twilio/network hiccup: retry on the next run
            attempts = (reg.get("attempts") or 0) + 1
            fields = {"attempts": attempts, "last_error": f"{exc.__class__.__name__}: {exc}"[:1000]}
            if attempts >= MAX_STEP_ATTEMPTS:
                fields["status"] = NEEDS_ATTENTION
            self._set(reg, **fields)
            self.log("a2p_registration_step_failed", client=client_number, attempts=attempts, error=str(exc)[:300])
        finally:
            self.store.release(client_number)
        return old, reg["status"]

    def resume(self, client_number: str) -> str | None:
        """After Krish fixes something in the Twilio Console (e.g. edits
        and resubmits a failed brand), go back to checking from where the
        registration got to. Creates nothing by itself."""
        reg = self.store.get(client_number)
        if not reg or reg["status"] != NEEDS_ATTENTION:
            return reg and reg["status"]
        s = reg["sids"]
        if s.get("campaign"):
            status = CAMPAIGN_PENDING
        elif s.get("brand"):
            status = BRAND_PENDING
        else:
            return reg["status"]  # nothing submitted yet: the client resubmits the form instead
        self._set(reg, status=status, attempts=0, last_error=None, alerted=None)
        return status

    def teardown(self, client_number: str):
        """On churn: delete the campaign and Messaging Service so their
        monthly campaign fee stops. The brand has no monthly fee and is left."""
        reg = self.store.get(client_number)
        if not reg or reg["status"] == CANCELED:
            return
        ms = reg["sids"].get("messaging_service")
        campaign = reg["sids"].get("campaign")
        if ms and campaign:
            try:
                self.tw.messaging.v1.services(ms).us_app_to_person(campaign).delete()
            except Exception as exc:  # noqa: BLE001
                self.log("a2p_campaign_delete_failed", client=client_number, error=str(exc)[:300])
        if ms:
            try:
                self.tw.messaging.v1.services(ms).delete()
            except Exception as exc:  # noqa: BLE001
                self.log("a2p_service_delete_failed", client=client_number, error=str(exc)[:300])
        self._set(reg, status=CANCELED)

    # ---- step 1: Secondary Customer Profile ----------------------------
    def _submit_profile(self, reg: dict):
        d, s, th = reg["details"], reg["sids"], self.tw.trusthub.v1
        name = d["legal_name"]
        if "profile" not in s:
            bundle = th.customer_profiles.create(
                friendly_name=f"{name} Secondary Customer Profile"[:64],
                email=self.isv_email,
                policy_sid=SECONDARY_PROFILE_POLICY_SID,
            )
            self._set_sid(reg, "profile", bundle.sid)
        profile = th.customer_profiles(s["profile"])

        if "business_info" not in s:
            end_user = th.end_users.create(
                friendly_name=f"{name} business information"[:64],
                type="customer_profile_business_information",
                attributes={
                    "business_name": name,
                    "business_identity": "direct_customer",
                    "business_industry": d["industry"],
                    "business_regions_of_operation": "USA_AND_CANADA",
                    "business_registration_identifier": "EIN",
                    "business_registration_number": d["ein"],
                    "business_type": d["business_type"],
                    "website_url": d["website_url"],
                },
            )
            profile.customer_profiles_entity_assignments.create(object_sid=end_user.sid)
            self._set_sid(reg, "business_info", end_user.sid)
            # The EIN is now with Twilio; don't keep the full number around.
            d["ein"] = mask_ein(d["ein"])
            self._set(reg, details=d)

        if "representative" not in s:
            rep = th.end_users.create(
                friendly_name=f"{name} authorized representative"[:64],
                type="authorized_representative_1",
                attributes={
                    "first_name": d["rep_first_name"],
                    "last_name": d["rep_last_name"],
                    "email": d["rep_email"],
                    "phone_number": d["rep_phone"],
                    "business_title": d["rep_title"],
                    "job_position": d["rep_position"],
                },
            )
            profile.customer_profiles_entity_assignments.create(object_sid=rep.sid)
            self._set_sid(reg, "representative", rep.sid)

        if "address" not in s:
            kwargs = {
                "customer_name": name,
                "friendly_name": f"{name} address"[:64],
                "street": d["street"],
                "city": d["city"],
                "region": d["state"],
                "postal_code": d["postal_code"],
                "iso_country": "US",
            }
            if d.get("street2"):
                kwargs["street_secondary"] = d["street2"]
            address = self.tw.addresses.create(**kwargs)
            self._set_sid(reg, "address", address.sid)

        if "address_document" not in s:
            doc = th.supporting_documents.create(
                friendly_name=f"{name} address document"[:64],
                type="customer_profile_address",
                attributes={"address_sids": s["address"]},
            )
            profile.customer_profiles_entity_assignments.create(object_sid=doc.sid)
            self._set_sid(reg, "address_document", doc.sid)

        if "primary_assigned" not in s:
            profile.customer_profiles_entity_assignments.create(object_sid=self.primary_profile_sid)
            self._set_sid(reg, "primary_assigned", "1")

        if "profile_submitted" not in s:
            evaluation = profile.customer_profiles_evaluations.create(policy_sid=SECONDARY_PROFILE_POLICY_SID)
            if str(evaluation.status).lower() != "compliant":
                raise EvaluationError("Customer profile: " + _format_evaluation(evaluation.results))
            profile.update(status="pending-review")
            self._set_sid(reg, "profile_submitted", "1")

    # ---- step 2: A2P TrustProduct --------------------------------------
    def _submit_trust_product(self, reg: dict):
        d, s, th = reg["details"], reg["sids"], self.tw.trusthub.v1
        name = d["legal_name"]
        if "trust_product" not in s:
            tp = th.trust_products.create(
                friendly_name=f"{name} A2P trust product"[:64],
                email=self.isv_email,
                policy_sid=A2P_TRUST_PRODUCT_POLICY_SID,
            )
            self._set_sid(reg, "trust_product", tp.sid)
        trust_product = th.trust_products(s["trust_product"])

        if "messaging_profile_info" not in s:
            info = th.end_users.create(
                friendly_name=f"{name} messaging profile information"[:64],
                type="us_a2p_messaging_profile_information",
                attributes={"company_type": "private"},
            )
            trust_product.trust_products_entity_assignments.create(object_sid=info.sid)
            self._set_sid(reg, "messaging_profile_info", info.sid)

        if "trust_product_profile_assigned" not in s:
            trust_product.trust_products_entity_assignments.create(object_sid=s["profile"])
            self._set_sid(reg, "trust_product_profile_assigned", "1")

        if "trust_product_submitted" not in s:
            evaluation = trust_product.trust_products_evaluations.create(policy_sid=A2P_TRUST_PRODUCT_POLICY_SID)
            if str(evaluation.status).lower() != "compliant":
                raise EvaluationError("A2P trust product: " + _format_evaluation(evaluation.results))
            trust_product.update(status="pending-review")
            self._set_sid(reg, "trust_product_submitted", "1")

    # ---- step 3: Brand (FEE) -------------------------------------------
    def _create_brand(self, reg: dict):
        s = reg["sids"]
        if "brand" in s:
            return
        # A timeout after Twilio accepted the request would leave a brand we
        # never saved; look for it before creating another (and paying twice).
        for brand in self.tw.messaging.v1.brand_registrations.list(limit=200):
            if getattr(brand, "customer_profile_bundle_sid", None) == s["profile"]:
                self._set_sid(reg, "brand", brand.sid)
                return
        kwargs = {"customer_profile_bundle_sid": s["profile"], "a2p_profile_bundle_sid": s["trust_product"]}
        if self.low_volume_brand:
            kwargs["skip_automatic_sec_vet"] = True  # Low-Volume Standard: no $41.50 secondary vetting
        brand = self.tw.messaging.v1.brand_registrations.create(**kwargs)
        self._set_sid(reg, "brand", brand.sid)
        self._set(reg, brand_status=getattr(brand, "status", None))
        self.log("a2p_brand_created", client=reg["client_number"], brand=brand.sid)

    def _brand_approved(self, reg: dict) -> bool:
        brand = self.tw.messaging.v1.brand_registrations(reg["sids"]["brand"]).fetch()
        status = str(brand.status or "").upper()
        if status != (reg.get("brand_status") or "") or reg.get("attempts"):
            # A successful check also clears earlier network hiccups, so a
            # flaky poll never escalates a registration that's just waiting.
            self._set(reg, brand_status=status, attempts=0)
        if status in ("FAILED", "SUSPENDED", "DELETION_PENDING", "DELETION_FAILED"):
            reason = _format_errors(getattr(brand, "errors", None)) or getattr(brand, "failure_reason", "") or ""
            raise RegistrationRejected(f"Brand {status.lower()}: {reason}".strip(": "))
        return status == "APPROVED"

    # ---- step 4: Messaging Service + Campaign (FEE) --------------------
    def _create_campaign(self, reg: dict):
        s = reg["sids"]
        if "messaging_service" not in s:
            name = reg.get("business_name") or reg["details"]["legal_name"]
            service = self.tw.messaging.v1.services.create(
                friendly_name=f"{name} missed-call text-back"[:64],
                inbound_request_url=self.sms_webhook_url,
                inbound_method="POST",
                use_inbound_webhook_on_number=True,
            )
            self._set_sid(reg, "messaging_service", service.sid)
        ms = s["messaging_service"]
        if "campaign" in s:
            return
        existing = self.tw.messaging.v1.services(ms).us_app_to_person.list(limit=5)
        if existing:
            self._set_sid(reg, "campaign", existing[0].sid)
            return
        fields = self.campaign_builder(reg)
        data = {
            "BrandRegistrationSid": s["brand"],
            "Description": fields["description"],
            "MessageFlow": fields["message_flow"],
            "MessageSamples": fields["message_samples"],
            "UsAppToPersonUsecase": self.usecase,
            "HasEmbeddedLinks": "true",
            "HasEmbeddedPhone": "true",
            "OptOutMessage": fields["opt_out_message"],
            "OptOutKeywords": fields["opt_out_keywords"],
            "HelpMessage": fields["help_message"],
            "HelpKeywords": fields["help_keywords"],
            "PrivacyPolicyUrl": fields["privacy_policy_url"],
            "TermsAndConditionsUrl": fields["terms_and_conditions_url"],
        }
        # The installed twilio SDK's create() has no privacy/terms params,
        # which TCR now requires, so this one call goes straight to the API.
        resp = self.tw.request(
            "POST",
            f"https://messaging.twilio.com/v1/Services/{ms}/Compliance/Usa2p",
            data=data,
            headers={"X-Twilio-Api-Version": "v1.2"},
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Campaign create failed ({resp.status_code}): {resp.text[:400]}")
        payload = json.loads(resp.text)
        self._set_sid(reg, "campaign", payload["sid"])
        self._set(reg, campaign_status=payload.get("campaign_status"))
        self.log("a2p_campaign_created", client=reg["client_number"], campaign=payload["sid"])

    def _campaign_verified(self, reg: dict) -> bool:
        s = reg["sids"]
        campaign = self.tw.messaging.v1.services(s["messaging_service"]).us_app_to_person(s["campaign"]).fetch()
        status = str(campaign.campaign_status or "").upper()
        if status != (reg.get("campaign_status") or "") or reg.get("attempts"):
            self._set(reg, campaign_status=status, attempts=0)
        if status == "FAILED":
            raise RegistrationRejected(f"Campaign failed: {_format_errors(getattr(campaign, 'errors', None))}".strip(": "))
        return status == "VERIFIED"

    # ---- step 5: number into the client's own Messaging Service --------
    def _attach_number(self, reg: dict):
        s = reg["sids"]
        if "number_attached" in s:
            return
        matches = self.tw.incoming_phone_numbers.list(phone_number=reg["client_number"], limit=1)
        if not matches:
            raise RuntimeError(f"{reg['client_number']} isn't a number on this Twilio account")
        pn_sid = matches[0].sid
        if self.shared_messaging_service_sid:
            # A number can only sit in one Messaging Service.
            try:
                self.tw.messaging.v1.services(self.shared_messaging_service_sid).phone_numbers(pn_sid).delete()
            except Exception:  # noqa: BLE001 - usually "not in that service", which is fine
                pass
        self.tw.messaging.v1.services(s["messaging_service"]).phone_numbers.create(phone_number_sid=pn_sid)
        self._set_sid(reg, "number_attached", pn_sid)
