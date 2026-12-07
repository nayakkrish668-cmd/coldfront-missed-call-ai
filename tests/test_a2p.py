"""Unit tests for a2p.py with Twilio fully mocked. No network, no fees.
Runs with only the standard library + pytest."""

import json
import sqlite3
from unittest.mock import MagicMock, Mock

import pytest

import a2p

CLIENT = "+14045550100"
GOOD_FORM = {
    "legal_name": "Peach State Plumbing LLC",
    "business_type": "Limited Liability Corporation",
    "ein": "12-3456789",
    "industry": "CONSTRUCTION",
    "website_url": "peachstateplumbing.example",
    "street": "100 Main St",
    "street2": "",
    "city": "Statesboro",
    "state": "ga",
    "postal_code": "30458",
    "rep_first_name": "Pat",
    "rep_last_name": "Lee",
    "rep_email": "pat@peachstateplumbing.example",
    "rep_phone": "(912) 555-0101",
    "rep_title": "Owner",
    "rep_position": "CEO",
    "confirm": "1",
}


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "test.db"

    def connect():
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        return conn

    s = a2p.RegistrationStore(connect)
    s.init()
    return s


def make_twilio():
    tw = MagicMock()
    th = tw.trusthub.v1
    th.customer_profiles.create.return_value = Mock(sid="BU_PROFILE")
    th.customer_profiles.return_value.customer_profiles_evaluations.create.return_value = Mock(
        status="compliant", results=[])
    th.end_users.create.side_effect = [Mock(sid="IT_BIZ"), Mock(sid="IT_REP"), Mock(sid="IT_A2P")]
    tw.addresses.create.return_value = Mock(sid="AD1")
    th.supporting_documents.create.return_value = Mock(sid="RD1")
    th.trust_products.create.return_value = Mock(sid="BU_TRUST")
    th.trust_products.return_value.trust_products_evaluations.create.return_value = Mock(
        status="compliant", results=[])
    msg = tw.messaging.v1
    msg.brand_registrations.list.return_value = []
    msg.brand_registrations.create.return_value = Mock(sid="BN1", status="PENDING")
    msg.brand_registrations.return_value.fetch.return_value = Mock(status="PENDING", errors=[], failure_reason=None)
    msg.services.create.return_value = Mock(sid="MG_CLIENT")
    msg.services.return_value.us_app_to_person.list.return_value = []
    msg.services.return_value.us_app_to_person.return_value.fetch.return_value = Mock(
        campaign_status="IN_PROGRESS", errors=[])
    tw.request.return_value = Mock(status_code=201, text=json.dumps({"sid": "QE1", "campaign_status": "PENDING"}))
    tw.incoming_phone_numbers.list.return_value = [Mock(sid="PN1")]
    return tw


def campaign_builder(reg):
    return a2p.build_campaign(
        business="Peach State Plumbing", trade="plumbing",
        opt_in_prompt="Press 1 and we'll text you right now.",
        first_text="Hey! Sorry we missed your call at Peach State Plumbing. Reply STOP to opt out.",
        help_phone="(404) 555-0100",
        privacy_url="https://app.example/legal/14045550100/sms-privacy",
        terms_url="https://app.example/legal/14045550100/sms-terms",
        stop_keywords={"STOP", "CANCEL"}, help_keywords={"HELP"},
    )


def make_registrar(tw, store, **kw):
    return a2p.Registrar(
        tw, store, primary_profile_sid="BU_PRIMARY", isv_email="isv@coldfront.example",
        sms_webhook_url="https://app.example/sms", campaign_builder=campaign_builder,
        shared_messaging_service_sid="MG_SHARED", **kw,
    )


def submitted(store):
    details, errors = a2p.validate_details(GOOD_FORM)
    assert errors == []
    store.create(CLIENT, "Peach State Plumbing", "plumbing", "+19125550101")
    assert store.save_details(CLIENT, details)
    return details


# ---------------------------------------------------------------- validation

def test_validate_details_normalizes_good_form():
    d, errors = a2p.validate_details(GOOD_FORM)
    assert errors == []
    assert d["ein"] == "12-3456789"
    assert d["state"] == "GA"
    assert d["rep_phone"] == "+19125550101"
    assert d["website_url"] == "https://peachstateplumbing.example"


def test_validate_details_reports_every_problem():
    bad = dict(GOOD_FORM, ein="123", state="Georgia", rep_email="nope", business_type="", confirm="")
    _, errors = a2p.validate_details(bad)
    text = " ".join(errors)
    assert "EIN" in text and "state" in text and "email" in text and "business type" in text
    assert "confirm" in text


# ---------------------------------------------------------------- holding texts

def test_texts_held_until_approved(store):
    assert store.outbound_allowed(CLIENT)  # no registration: untouched (legacy clients, demo line)
    store.create(CLIENT, "Peach State Plumbing")
    assert not store.outbound_allowed(CLIENT)
    for status in (a2p.DETAILS_RECEIVED, a2p.BRAND_PENDING, a2p.CAMPAIGN_PENDING, a2p.NEEDS_ATTENTION):
        store.update(CLIENT, status=status)
        assert not store.outbound_allowed(CLIENT)
    store.update(CLIENT, status=a2p.APPROVED)
    assert store.outbound_allowed(CLIENT)


# ---------------------------------------------------------------- full flow

def test_happy_path_end_to_end(store):
    tw = make_twilio()
    reg = make_registrar(tw, store)
    submitted(store)

    assert reg.advance(CLIENT) == (a2p.DETAILS_RECEIVED, a2p.BRAND_PENDING)
    th = tw.trusthub.v1
    th.customer_profiles.create.assert_called_once_with(
        friendly_name="Peach State Plumbing LLC Secondary Customer Profile",
        email="isv@coldfront.example", policy_sid=a2p.SECONDARY_PROFILE_POLICY_SID)
    biz = th.end_users.create.call_args_list[0].kwargs
    assert biz["type"] == "customer_profile_business_information"
    assert biz["attributes"]["business_registration_number"] == "12-3456789"
    assert biz["attributes"]["business_identity"] == "direct_customer"
    assert th.end_users.create.call_args_list[1].kwargs["type"] == "authorized_representative_1"
    assigned = [c.kwargs["object_sid"] for c in
                th.customer_profiles.return_value.customer_profiles_entity_assignments.create.call_args_list]
    assert assigned == ["IT_BIZ", "IT_REP", "RD1", "BU_PRIMARY"]
    th.customer_profiles.return_value.update.assert_called_once_with(status="pending-review")
    th.trust_products.create.assert_called_once()
    tp_assigned = [c.kwargs["object_sid"] for c in
                   th.trust_products.return_value.trust_products_entity_assignments.create.call_args_list]
    assert tp_assigned == ["IT_A2P", "BU_PROFILE"]
    tw.messaging.v1.brand_registrations.create.assert_called_once_with(
        customer_profile_bundle_sid="BU_PROFILE", a2p_profile_bundle_sid="BU_TRUST", skip_automatic_sec_vet=True)

    saved = store.get(CLIENT)
    assert saved["details"]["ein"] == "XX-XXX6789"  # full EIN not kept once it's with Twilio
    assert saved["sids"]["brand"] == "BN1"

    # Brand still pending: nothing else happens, nothing is held up.
    assert reg.advance(CLIENT) == (a2p.BRAND_PENDING, a2p.BRAND_PENDING)
    tw.messaging.v1.services.create.assert_not_called()

    # Brand approved: dedicated Messaging Service + campaign.
    tw.messaging.v1.brand_registrations.return_value.fetch.return_value = Mock(status="APPROVED", errors=[])
    assert reg.advance(CLIENT) == (a2p.BRAND_PENDING, a2p.CAMPAIGN_PENDING)
    svc = tw.messaging.v1.services.create.call_args.kwargs
    assert svc["inbound_request_url"] == "https://app.example/sms"
    assert svc["use_inbound_webhook_on_number"] is True
    method, url = tw.request.call_args.args
    data = tw.request.call_args.kwargs["data"]
    assert (method, url) == ("POST", "https://messaging.twilio.com/v1/Services/MG_CLIENT/Compliance/Usa2p")
    assert data["BrandRegistrationSid"] == "BN1"
    assert data["UsAppToPersonUsecase"] == "LOW_VOLUME"
    assert data["PrivacyPolicyUrl"].endswith("/sms-privacy")
    assert data["TermsAndConditionsUrl"].endswith("/sms-terms")
    assert "press 1" in data["MessageFlow"].lower()
    assert 2 <= len(data["MessageSamples"]) <= 5
    assert not store.outbound_allowed(CLIENT)

    # Campaign in review, then verified: number moves into the client's service.
    assert reg.advance(CLIENT) == (a2p.CAMPAIGN_PENDING, a2p.CAMPAIGN_PENDING)
    tw.messaging.v1.services.return_value.us_app_to_person.return_value.fetch.return_value = Mock(
        campaign_status="VERIFIED", errors=[])
    assert reg.advance(CLIENT) == (a2p.CAMPAIGN_PENDING, a2p.APPROVED)
    tw.messaging.v1.services.return_value.phone_numbers.return_value.delete.assert_called_once()
    tw.messaging.v1.services.return_value.phone_numbers.create.assert_called_once_with(phone_number_sid="PN1")
    assert store.outbound_allowed(CLIENT)
    assert store.get(CLIENT)["approved_at"]

    # Paid steps ran exactly once across the whole flow.
    assert tw.messaging.v1.brand_registrations.create.call_count == 1
    assert tw.request.call_count == 1


def test_standard_brand_gets_secondary_vetting(store):
    tw = make_twilio()
    submitted(store)
    make_registrar(tw, store, low_volume_brand=False).advance(CLIENT)
    assert "skip_automatic_sec_vet" not in tw.messaging.v1.brand_registrations.create.call_args.kwargs


def test_resumes_after_error_without_recreating(store):
    tw = make_twilio()
    tw.trusthub.v1.end_users.create.side_effect = [Mock(sid="IT_BIZ"), RuntimeError("Twilio 500")]
    submitted(store)
    reg = make_registrar(tw, store)
    assert reg.advance(CLIENT) == (a2p.DETAILS_RECEIVED, a2p.DETAILS_RECEIVED)
    saved = store.get(CLIENT)
    assert saved["attempts"] == 1 and "Twilio 500" in saved["last_error"]
    assert set(saved["sids"]) == {"profile", "business_info"}

    tw.trusthub.v1.end_users.create.side_effect = [Mock(sid="IT_REP"), Mock(sid="IT_A2P")]
    assert reg.advance(CLIENT)[1] == a2p.BRAND_PENDING
    tw.trusthub.v1.customer_profiles.create.assert_called_once()  # profile not created twice


def test_gives_up_after_repeated_errors(store):
    tw = make_twilio()
    tw.trusthub.v1.customer_profiles.create.side_effect = RuntimeError("down")
    submitted(store)
    reg = make_registrar(tw, store)
    for _ in range(a2p.MAX_STEP_ATTEMPTS - 1):
        assert reg.advance(CLIENT)[1] == a2p.DETAILS_RECEIVED
    assert reg.advance(CLIENT)[1] == a2p.NEEDS_ATTENTION
    assert not store.outbound_allowed(CLIENT)


def test_noncompliant_profile_stops_before_any_fee(store):
    tw = make_twilio()
    tw.trusthub.v1.customer_profiles.return_value.customer_profiles_evaluations.create.return_value = Mock(
        status="noncompliant",
        results=[{"friendly_name": "Business Information", "passed": False, "failure_reason": "Invalid",
                  "fields": [{"friendly_name": "Website", "passed": False, "failure_reason": "unreachable"}]}])
    submitted(store)
    assert make_registrar(tw, store).advance(CLIENT)[1] == a2p.NEEDS_ATTENTION
    tw.messaging.v1.brand_registrations.create.assert_not_called()
    assert "Website: unreachable" in store.get(CLIENT)["last_error"]
    # No brand yet, so the client can fix and resubmit the form.
    details, _ = a2p.validate_details(GOOD_FORM)
    assert store.save_details(CLIENT, details)
    assert store.get(CLIENT)["sids"] == {}


def test_existing_brand_is_adopted_not_rebought(store):
    tw = make_twilio()
    tw.messaging.v1.brand_registrations.list.return_value = [
        Mock(sid="BN_OTHER", customer_profile_bundle_sid="BU_SOMEONE_ELSE"),
        Mock(sid="BN_MINE", customer_profile_bundle_sid="BU_PROFILE"),
    ]
    submitted(store)
    make_registrar(tw, store).advance(CLIENT)
    tw.messaging.v1.brand_registrations.create.assert_not_called()
    assert store.get(CLIENT)["sids"]["brand"] == "BN_MINE"


def test_existing_campaign_is_adopted_not_resubmitted(store):
    tw = make_twilio()
    submitted(store)
    reg = make_registrar(tw, store)
    reg.advance(CLIENT)
    tw.messaging.v1.brand_registrations.return_value.fetch.return_value = Mock(status="APPROVED", errors=[])
    tw.messaging.v1.services.return_value.us_app_to_person.list.return_value = [Mock(sid="QE_EXISTING")]
    reg.advance(CLIENT)
    tw.request.assert_not_called()
    assert store.get(CLIENT)["sids"]["campaign"] == "QE_EXISTING"


def test_failed_brand_needs_attention_then_resume(store):
    tw = make_twilio()
    submitted(store)
    reg = make_registrar(tw, store)
    reg.advance(CLIENT)
    tw.messaging.v1.brand_registrations.return_value.fetch.return_value = Mock(
        status="FAILED", errors=[{"description": "EIN does not match legal name"}], failure_reason=None)
    assert reg.advance(CLIENT)[1] == a2p.NEEDS_ATTENTION
    assert "EIN does not match" in store.get(CLIENT)["last_error"]
    # Brand exists, so the form can't create a second (paid) one.
    details, _ = a2p.validate_details(GOOD_FORM)
    assert not store.save_details(CLIENT, details)
    # Krish fixes it in the Console and resumes.
    assert reg.resume(CLIENT) == a2p.BRAND_PENDING
    tw.messaging.v1.brand_registrations.return_value.fetch.return_value = Mock(status="APPROVED", errors=[])
    assert reg.advance(CLIENT)[1] == a2p.CAMPAIGN_PENDING
    assert tw.messaging.v1.brand_registrations.create.call_count == 1


def test_failed_campaign_needs_attention(store):
    tw = make_twilio()
    submitted(store)
    reg = make_registrar(tw, store)
    reg.advance(CLIENT)
    tw.messaging.v1.brand_registrations.return_value.fetch.return_value = Mock(status="APPROVED", errors=[])
    reg.advance(CLIENT)
    tw.messaging.v1.services.return_value.us_app_to_person.return_value.fetch.return_value = Mock(
        campaign_status="FAILED", errors=[{"description": "Opt-in not clear"}])
    assert reg.advance(CLIENT)[1] == a2p.NEEDS_ATTENTION
    assert "Opt-in not clear" in store.get(CLIENT)["last_error"]


def test_campaign_api_error_is_retried_not_fatal(store):
    tw = make_twilio()
    tw.request.return_value = Mock(status_code=400, text='{"message": "bad sample"}')
    submitted(store)
    reg = make_registrar(tw, store)
    reg.advance(CLIENT)
    tw.messaging.v1.brand_registrations.return_value.fetch.return_value = Mock(status="APPROVED", errors=[])
    assert reg.advance(CLIENT)[1] == a2p.BRAND_PENDING
    assert "bad sample" in store.get(CLIENT)["last_error"]


def test_lock_prevents_two_runs_at_once(store):
    tw = make_twilio()
    submitted(store)
    assert store.claim(CLIENT)
    assert make_registrar(tw, store).advance(CLIENT) == (a2p.DETAILS_RECEIVED, a2p.DETAILS_RECEIVED)
    tw.trusthub.v1.customer_profiles.create.assert_not_called()


def test_awaiting_details_does_nothing(store):
    tw = make_twilio()
    store.create(CLIENT, "Peach State Plumbing")
    assert make_registrar(tw, store).advance(CLIENT) == (a2p.AWAITING_DETAILS, a2p.AWAITING_DETAILS)
    assert not tw.mock_calls


def test_teardown_deletes_campaign_and_service(store):
    tw = make_twilio()
    submitted(store)
    store.update(CLIENT, status=a2p.APPROVED, sids={"messaging_service": "MG_CLIENT", "campaign": "QE1"})
    make_registrar(tw, store).teardown(CLIENT)
    tw.messaging.v1.services.return_value.us_app_to_person.return_value.delete.assert_called_once()
    tw.messaging.v1.services.return_value.delete.assert_called_once()
    assert store.get(CLIENT)["status"] == a2p.CANCELED
    assert store.outbound_allowed(CLIENT)


def test_campaign_wording_meets_twilio_minimums():
    fields = campaign_builder({})
    assert len(fields["description"]) >= 40
    assert 40 <= len(fields["message_flow"]) <= 2048
    assert all(len(s) >= 20 for s in fields["message_samples"])
    assert 20 <= len(fields["opt_out_message"]) <= 320
    assert 20 <= len(fields["help_message"]) <= 320
    assert "Peach State Plumbing" in fields["message_flow"]
