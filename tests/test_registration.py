import logging
from types import SimpleNamespace

from automations import onboarding, registration

OWNER = "+14045550111"
CLIENT = "+14045550222"
EIN = "12-3456789"

FORM = {"legal_name": "Peach HVAC LLC", "ein": EIN, "business_type": "Limited Liability Corporation",
        "website": "peachhvac.com", "street": "1 Main St", "city": "Atlanta", "state": "GA", "postal_code": "30301",
        "first_name": "Pat", "last_name": "Lee", "title": "Owner", "email": "pat@peachhvac.com",
        "phone": "4045550111", "authorized": "1"}


def setup(env):
    env.monkeypatch.setenv("AUTO_REGISTRATION_ENABLED", "1")
    env.monkeypatch.setenv("TWILIO_PRIMARY_CUSTOMER_PROFILE_SID", "BUprimary")
    env.core.upsert_client(CLIENT, "Peach HVAC", "HVAC", OWNER)
    onboarding.on_client_provisioned(OWNER, CLIENT, "+14045550333", "Peach HVAC")
    link = next(m.body for m in env.sent if "/register/" in m.body)
    return link.split("/register/")[1].split()[0]


def test_no_form_and_no_text_when_flag_off(env):
    env.core.upsert_client(CLIENT, "Peach HVAC", "HVAC", OWNER)
    onboarding.on_client_provisioned(OWNER, CLIENT, "", "Peach HVAC")
    assert not any("/register/" in m.body for m in env.sent)
    with env.core.app.test_request_context():
        assert registration.handle_form("anything", "GET", {})[1] == 404


def test_form_submits_to_twilio_and_never_stores_ein(env, caplog):
    token = setup(env)
    env.tw.trusthub.v1.customer_profiles.create.return_value.sid = "BUsecondary"
    env.tw.trusthub.v1.trust_products.create.return_value.sid = "BUa2p"
    caplog.set_level(logging.DEBUG)
    resp = env.client.post(f"/register/{token}", data=FORM)
    assert resp.status_code == 200, resp.get_data(as_text=True)
    attrs = [c.kwargs["attributes"] for c in env.tw.trusthub.v1.end_users.create.call_args_list]
    assert attrs[0]["business_registration_number"] == "123456789"
    row = registration.get_row(CLIENT)
    assert row["status"] == registration.ST_PROFILES and row["customer_profile_sid"] == "BUsecondary"
    raw = open(env.core.DB_PATH, "rb").read()
    assert b"123456789" not in raw and EIN.encode() not in raw
    assert "123456789" not in caplog.text
    # Link is single use.
    assert "Already submitted" in env.client.post(f"/register/{token}", data=FORM).get_data(as_text=True)


def test_bad_ein_is_rejected_without_calling_twilio(env):
    token = setup(env)
    resp = env.client.post(f"/register/{token}", data={**FORM, "ein": "123"})
    assert resp.status_code == 400 and "9 digits" in resp.get_data(as_text=True)
    assert "123" not in resp.get_data(as_text=True).split("EIN (9 digits)")[1][:200]
    env.tw.trusthub.v1.customer_profiles.create.assert_not_called()


def test_polling_walks_brand_campaign_and_moves_number(env):
    setup(env)
    registration._upsert(CLIENT, status=registration.ST_PROFILES, customer_profile_sid="BUs", trust_product_sid="BUt")
    tw = env.tw
    tw.trusthub.v1.customer_profiles.return_value.fetch.return_value.status = "twilio-approved"
    tw.trusthub.v1.trust_products.return_value.fetch.return_value.status = "twilio-approved"
    tw.messaging.v1.brand_registrations.create.return_value.sid = "BNx"
    registration.run_jobs(None)
    assert registration.get_row(CLIENT)["status"] == registration.ST_BRAND
    assert tw.messaging.v1.brand_registrations.create.call_args.kwargs["customer_profile_bundle_sid"] == "BUs"

    tw.messaging.v1.brand_registrations.return_value.fetch.return_value.status = "APPROVED"
    tw.messaging.v1.services.create.return_value.sid = "MGclient"
    tw.messaging.v1.services.return_value.us_app_to_person.create.return_value.sid = "QEx"
    registration.run_jobs(None)
    row = registration.get_row(CLIENT)
    assert row["status"] == registration.ST_CAMPAIGN and row["messaging_service_sid"] == "MGclient"
    fields = tw.messaging.v1.services.return_value.us_app_to_person.create.call_args.kwargs
    assert fields["us_app_to_person_usecase"] == "LOW_VOLUME" and "Press 1" in fields["message_flow"]

    tw.messaging.v1.services.return_value.us_app_to_person.return_value.fetch.return_value.campaign_status = "VERIFIED"
    tw.incoming_phone_numbers.list.return_value = [SimpleNamespace(sid="PNclient")]
    registration.run_jobs(None)
    assert registration.get_row(CLIENT)["status"] == registration.ST_DONE
    tw.messaging.v1.services.return_value.phone_numbers.create.assert_called_with(phone_number_sid="PNclient")
    assert any("approved" in m.body for m in env.sent if m.to == OWNER)


def test_rejection_alerts_krish(env):
    setup(env)
    registration._upsert(CLIENT, status=registration.ST_PROFILES, customer_profile_sid="BUs", trust_product_sid="BUt")
    env.tw.trusthub.v1.customer_profiles.return_value.fetch.return_value.status = "twilio-rejected"
    env.tw.trusthub.v1.trust_products.return_value.fetch.return_value.status = "in-review"
    registration.run_jobs(None)
    assert registration.get_row(CLIENT)["status"] == registration.ST_REJECTED
    assert any("rejected" in m.body for m in env.sent if m.to == env.core.FORWARD_TO)
