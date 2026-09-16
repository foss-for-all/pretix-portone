from decimal import ROUND_HALF_UP, Decimal
from django.utils.translation import gettext_lazy as _
from portone_server_sdk import PortOneClient

# v1 scope: card, easy pay and PayPal. Virtual account, mobile and gift certificate are
# deliberately not supported yet -- virtual account in particular is fully async
# (webhook-only confirmation, mandatory escrow) and needs its own payment flow.
EASY_PAY_LABELS = {
    "KAKAOPAY": _("Kakao Pay"),
    "NAVERPAY": _("Naver Pay"),
    "TOSSPAY": _("Toss Pay"),
}

PAYPAL = "PAYPAL"

# Nice Payments V2 requires easyPay.availablePayMethods for these hub-type easy-pay providers, unlike
# Kakao Pay -- the payment window call is otherwise rejected outright with a 400 before it even renders.
# Confirmed against the real API in two steps: omitting it entirely fails with "결제 수단을 카드 또는
# 포인트 둘 중 하나로 구분해야 합니다" (must specify one of card or points), and passing both CARD and
# CHARGE together *also* fails with "카드 또는 포인트 둘 중 하나만 입력 가능합니다" (only one of the two
# may be given) -- despite the parameter being typed as a string array, exactly one element is accepted.
# CARD is used since it doesn't require the buyer to already hold a Naver/Toss points balance.
EASY_PAY_AVAILABLE_METHODS = {
    "NAVERPAY": ["CARD"],
    "TOSSPAY": ["CARD"],
}


def easy_pay_params(provider_name: str) -> dict:
    """
    Builds the `easyPay` request parameter for a given easyPayProvider value.
    """
    params = {"easyPayProvider": provider_name}
    available = EASY_PAY_AVAILABLE_METHODS.get(provider_name)
    if available:
        params["availablePayMethods"] = available
    return params


def get_client(provider) -> PortOneClient:
    """
    Build a PortOne server SDK client from a PortOne BasePaymentProvider instance.
    """
    return PortOneClient(secret=provider.settings.api_secret)


def channel_key(provider, event) -> str:
    return (
        provider.settings.live_channel_key
        if not event.testmode
        else provider.settings.test_channel_key
    )


def paypal_channel_key(provider, event) -> str:
    return (
        provider.settings.paypal_live_channel_key
        if not event.testmode
        else provider.settings.paypal_test_channel_key
    )


def paypal_configured(provider) -> bool:
    return bool(
        provider.settings.paypal_live_channel_key
        or provider.settings.paypal_test_channel_key
    )


def naverpay_channel_key(provider, event) -> str:
    """
    Channel key for a *direct* Naver Pay PortOne channel, distinct from routing NAVERPAY through a
    domestic PG hub (e.g. Nice Payments). Naver Pay's own auth step opens a nested popup inside the hub's
    iframe well after our "Pay now" button click, which browsers block as having no direct user gesture --
    confirmed against the real API. Direct integration opens a single top-level popup instead, synchronously
    within the click, which should not be subject to the same block. Only relevant if configured; falls back
    to routing through the hub channel (channel_key()) otherwise.
    """
    return (
        provider.settings.naverpay_live_channel_key
        if not event.testmode
        else provider.settings.naverpay_test_channel_key
    )


def method_choices(provider):
    """
    The payment methods this provider instance actually offers, given its current settings. PayPal only
    appears once an organizer has configured a PayPal channel key (it needs its own separate PortOne
    channel/contract, unlike the domestic PG methods below).
    """
    choices = [("CARD", _("Card"))] + [
        ("EASY_PAY:{}".format(provider_name), label)
        for provider_name, label in EASY_PAY_LABELS.items()
    ]
    if paypal_configured(provider):
        choices.append((PAYPAL, _("PayPal")))
    return choices


def parse_method(method: str):
    """
    Turns a stored method value ("CARD", "EASY_PAY:KAKAOPAY" or "PAYPAL") into (pay_method,
    easy_pay_provider). PayPal has neither -- PortOne's PayPal integration is called through a distinct
    SDK function (loadPaymentUI) and never takes a payMethod parameter at all.
    """
    if not method or method == PAYPAL:
        return None, None
    if ":" in method:
        pay_method, provider_name = method.split(":", 1)
        return pay_method, provider_name
    return method, None


def krw_to_usd_minor_units(krw_amount: Decimal, rate: Decimal) -> int:
    """
    Converts a KRW amount to USD cents (USD has a scale factor of 2 in PortOne's API) using a manually
    configured, organizer-supplied exchange rate. PortOne does not convert currency for you -- see the
    paypal_krw_usd_rate setting.
    """
    usd = (krw_amount / rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return int((usd * 100).to_integral_value(rounding=ROUND_HALF_UP))


def paypal_stc_fields(order, event):
    """
    PayPal's Seller Protection (STC) fields for the "event/ticket sales" industry, which PayPal's own
    integration guide says PortOne merchants in this category are strongly required to send. Only includes
    fields we can actually source from pretix data -- never invents sender_account_id/country_code/
    create_date, which we have no reliable source for (they're all optional on PayPal's side).
    """
    fields = {
        "sender_email": order.email,
        # Tickets are delivered electronically (PDF/download), never physically.
        "dg_delivery_method": "email",
        "cd_string_one": (
            event.date_from.date().isoformat() if event.date_from else None
        ),
        "cd_int_one": str(order.positions.count()),
    }
    invoice_address = getattr(order, "invoice_address", None)
    if invoice_address and invoice_address.name_parts:
        name = invoice_address.name
        if name:
            # Crude first/last split for PayPal's Western-style fields -- fine for this best-effort,
            # optional fraud-scoring data, but not a real name-parsing solution.
            parts = name.split(" ", 1)
            fields["sender_first_name"] = parts[0]
            if len(parts) > 1:
                fields["sender_last_name"] = parts[1]
    return [{"key": k, "value": v} for k, v in fields.items() if v]
