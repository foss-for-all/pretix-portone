import pytest
from decimal import Decimal

from pretix_portone.payment import PortOne
from pretix_portone.utils import (
    PAYPAL,
    easy_pay_params,
    krw_to_usd_minor_units,
    method_choices,
    naverpay_channel_key,
    parse_method,
    paypal_channel_key,
    paypal_configured,
    paypal_stc_fields,
)


def test_easy_pay_params_naverpay_and_tosspay_require_available_pay_methods():
    # Confirmed against the real PortOne API, in two steps: omitting availablePayMethods entirely gets
    # a 400 ("카드 또는 포인트 둘 중 하나로 구분해야 합니다"), and passing both CARD and CHARGE together
    # *also* 400s ("카드 또는 포인트 둘 중 하나만 입력 가능합니다") -- exactly one element is required.
    for provider in ("NAVERPAY", "TOSSPAY"):
        params = easy_pay_params(provider)
        assert params["easyPayProvider"] == provider
        assert params["availablePayMethods"] == ["CARD"]


def test_easy_pay_params_kakaopay_has_no_available_pay_methods():
    # Kakao Pay doesn't need or accept this parameter -- unlike Naver Pay/Toss Pay it isn't a
    # card-or-points hub, so we must not send it.
    params = easy_pay_params("KAKAOPAY")
    assert params == {"easyPayProvider": "KAKAOPAY"}


@pytest.mark.parametrize(
    "krw,rate,expected_cents",
    [
        (
            Decimal("15000"),
            Decimal("1500"),
            1000,
        ),  # 15000 / 1500 = $10.00 -> 1000 cents
        (
            Decimal("10000"),
            Decimal("1300"),
            769,
        ),  # 7.6923... -> rounds to $7.69 -> 769 cents
        (Decimal("1"), Decimal("1300"), 0),  # rounds down to $0.00
    ],
)
def test_krw_to_usd_minor_units(krw, rate, expected_cents):
    assert krw_to_usd_minor_units(krw, rate) == expected_cents


def test_parse_method_paypal_has_no_pay_method_or_easy_pay_provider():
    # PortOne's PayPal integration is called through loadPaymentUI() and never takes a payMethod
    # parameter -- unlike CARD/EASY_PAY which go through requestPayment().
    assert parse_method(PAYPAL) == (None, None)


def test_parse_method_card_and_easy_pay_unchanged():
    assert parse_method("CARD") == ("CARD", None)
    assert parse_method("EASY_PAY:KAKAOPAY") == ("EASY_PAY", "KAKAOPAY")
    assert parse_method(None) == (None, None)


@pytest.mark.django_db
def test_method_choices_excludes_paypal_when_not_configured(env):
    event, order = env
    prov = PortOne(event)
    keys = [key for key, _label in method_choices(prov)]
    assert PAYPAL not in keys
    assert paypal_configured(prov) is False


@pytest.mark.django_db
def test_method_choices_includes_paypal_when_configured(env):
    event, order = env
    event.settings.set("payment_portone_paypal_test_channel_key", "paypal-channel-test")
    event.settings.set("payment_portone_paypal_krw_usd_rate", "1400")
    prov = PortOne(event)
    keys = [key for key, _label in method_choices(prov)]
    assert PAYPAL in keys
    assert paypal_configured(prov) is True


@pytest.mark.django_db
def test_paypal_channel_key_selects_by_testmode(env):
    event, order = env
    event.settings.set("payment_portone_paypal_test_channel_key", "paypal-channel-test")
    event.settings.set("payment_portone_paypal_live_channel_key", "paypal-channel-live")
    prov = PortOne(event)

    event.testmode = True
    event.save()
    assert paypal_channel_key(prov, event) == "paypal-channel-test"

    event.testmode = False
    event.save()
    assert paypal_channel_key(prov, event) == "paypal-channel-live"


@pytest.mark.django_db
def test_naverpay_channel_key_selects_by_testmode(env):
    event, order = env
    event.settings.set(
        "payment_portone_naverpay_test_channel_key", "naverpay-channel-test"
    )
    event.settings.set(
        "payment_portone_naverpay_live_channel_key", "naverpay-channel-live"
    )
    prov = PortOne(event)

    event.testmode = True
    event.save()
    assert naverpay_channel_key(prov, event) == "naverpay-channel-test"

    event.testmode = False
    event.save()
    assert naverpay_channel_key(prov, event) == "naverpay-channel-live"


@pytest.mark.django_db
def test_naverpay_channel_key_empty_when_not_configured(env):
    event, order = env
    prov = PortOne(event)
    assert not naverpay_channel_key(prov, event)


@pytest.mark.django_db
def test_paypal_stc_fields_only_includes_sourceable_data(env):
    event, order = env
    fields = paypal_stc_fields(order, event)
    keys = {f["key"] for f in fields}

    # We can source these from pretix data...
    assert "sender_email" in keys
    assert "dg_delivery_method" in keys
    assert "cd_string_one" in keys
    assert "cd_int_one" in keys
    # ...but we must never invent data we don't actually have.
    assert "sender_account_id" not in keys
    assert "sender_country_code" not in keys
    assert "sender_create_date" not in keys
    # No invoice address was set on the order fixture, so no name fields either.
    assert "sender_first_name" not in keys
    assert "sender_last_name" not in keys

    values = {f["key"]: f["value"] for f in fields}
    assert values["sender_email"] == order.email
    assert values["dg_delivery_method"] == "email"
