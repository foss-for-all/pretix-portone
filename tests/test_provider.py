import pytest
from django import forms
from pretix.base.payment import PaymentException

from pretix_portone.payment import PortOne


@pytest.mark.django_db
def test_settings_form_fields_contains_expected_keys(env):
    event, order = env
    prov = PortOne(event)
    fields = prov.settings_form_fields
    for key in (
        "store_id",
        "live_channel_key",
        "test_channel_key",
        "api_secret",
        "webhook_secret",
    ):
        assert key in fields


@pytest.mark.django_db
def test_settings_form_clean_requires_a_channel_key(env):
    event, order = env
    prov = PortOne(event)
    with pytest.raises(forms.ValidationError):
        prov.settings_form_clean(
            {
                "payment_portone_live_channel_key": "",
                "payment_portone_test_channel_key": "",
            }
        )


@pytest.mark.django_db
def test_settings_form_clean_requires_rate_when_paypal_channel_configured(env):
    event, order = env
    prov = PortOne(event)
    with pytest.raises(forms.ValidationError):
        prov.settings_form_clean(
            {
                "payment_portone_live_channel_key": "channel-key-live",
                "payment_portone_test_channel_key": "",
                "payment_portone_paypal_test_channel_key": "paypal-channel-test",
                "payment_portone_paypal_krw_usd_rate": "",
            }
        )


@pytest.mark.django_db
def test_settings_form_clean_keeps_existing_secret_when_left_blank(env):
    event, order = env
    prov = PortOne(event)
    cleaned = prov.settings_form_clean(
        {
            "payment_portone_live_channel_key": "channel-key-live",
            "payment_portone_test_channel_key": "",
            "payment_portone_api_secret": "",
            "payment_portone_webhook_secret": "",
        }
    )
    # env fixture already stored these -- an empty submission must not wipe them out.
    assert cleaned["payment_portone_api_secret"] == "secret_test"
    assert cleaned["payment_portone_webhook_secret"] == "whsec_test"


@pytest.mark.django_db
def test_payment_is_valid_session(env, factory):
    event, order = env
    prov = PortOne(event)
    req = factory.post("/")
    req.session = {}
    assert prov.payment_is_valid_session(req) is False
    req.session["payment_portone_method"] = "CARD"
    assert prov.payment_is_valid_session(req) is True


@pytest.mark.django_db
def test_checkout_prepare_stores_method_in_session(env, factory):
    event, order = env
    prov = PortOne(event)
    # "payment": "portone" is the top-level radio field pretix's real checkout template posts to select
    # this provider; "payment_portone-method" is the prefixed payment_form_fields field (Django's default
    # form prefix separator is "-", not "_").
    req = factory.post(
        "/", {"payment": "portone", "payment_portone-method": "EASY_PAY:KAKAOPAY"}
    )
    req.session = {}
    assert prov.checkout_prepare(req, {}) is True
    assert req.session["payment_portone_method"] == "EASY_PAY:KAKAOPAY"


@pytest.mark.django_db
def test_execute_payment_without_method_raises(env, factory):
    event, order = env
    prov = PortOne(event)
    payment = order.payments.create(provider="portone", amount=order.total)
    req = factory.post("/")
    req.session = {}
    with pytest.raises(PaymentException):
        prov.execute_payment(req, payment)


@pytest.mark.django_db
def test_execute_payment_builds_checkout_url_and_stores_info(env, factory):
    event, order = env
    prov = PortOne(event)
    payment = order.payments.create(provider="portone", amount=order.total)
    req = factory.post("/")
    req.session = {"payment_portone_method": "CARD"}

    url = prov.execute_payment(req, payment)

    assert "/portone/checkout/" in url
    assert str(payment.pk) in url
    payment.refresh_from_db()
    assert payment.info_data["method"] == "CARD"
    assert payment.info_data["portone_payment_id"] == payment.full_id == "FOOBAR-P-1"


@pytest.mark.django_db
def test_execute_payment_paypal_stores_usd_expected_amount(env, factory):
    event, order = env
    event.settings.set("payment_portone_paypal_test_channel_key", "paypal-channel-test")
    event.settings.set("payment_portone_paypal_krw_usd_rate", "1300")
    prov = PortOne(event)
    payment = order.payments.create(provider="portone", amount=order.total)
    req = factory.post("/")
    req.session = {"payment_portone_method": "PAYPAL"}

    prov.execute_payment(req, payment)

    payment.refresh_from_db()
    assert payment.info_data["expected_currency"] == "USD"
    # order.total is 10000 KRW; at a rate of 1300 that's $7.69 -> 769 cents.
    assert payment.info_data["expected_amount"] == 769


@pytest.mark.django_db
def test_execute_payment_paypal_without_rate_raises(env, factory):
    event, order = env
    event.settings.set("payment_portone_paypal_test_channel_key", "paypal-channel-test")
    prov = PortOne(event)
    payment = order.payments.create(provider="portone", amount=order.total)
    req = factory.post("/")
    req.session = {"payment_portone_method": "PAYPAL"}

    with pytest.raises(PaymentException):
        prov.execute_payment(req, payment)


@pytest.mark.django_db
def test_matching_id_and_api_payment_details(env):
    event, order = env
    prov = PortOne(event)
    payment = order.payments.create(provider="portone", amount=order.total)
    payment.info_data = {
        "portone_payment_id": "FOOBAR-P-1",
        "method": "CARD",
        "pgTxId": "pg_1",
    }
    payment.save(update_fields=["info"])

    assert prov.matching_id(payment) == "FOOBAR-P-1"
    details = prov.api_payment_details(payment)
    assert details["payment_id"] == "FOOBAR-P-1"
    assert details["method"] == "CARD"
    assert details["pg_tx_id"] == "pg_1"
