from django.utils.translation import gettext_lazy as _
from portone_server_sdk import PortOneClient

# v1 scope: card and easy pay only. Virtual account, mobile and gift certificate are
# deliberately not supported yet -- virtual account in particular is fully async
# (webhook-only confirmation, mandatory escrow) and needs its own payment flow.
EASY_PAY_LABELS = {
    "KAKAOPAY": _("Kakao Pay"),
    "NAVERPAY": _("Naver Pay"),
    "TOSSPAY": _("Toss Pay"),
}

METHOD_CHOICES = [("CARD", _("Card"))] + [
    ("EASY_PAY:{}".format(provider), label)
    for provider, label in EASY_PAY_LABELS.items()
]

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


def parse_method(method: str):
    """
    Turns a stored method value ("CARD" or "EASY_PAY:KAKAOPAY") into (pay_method, easy_pay_provider).
    """
    if not method:
        return None, None
    if ":" in method:
        pay_method, provider = method.split(":", 1)
        return pay_method, provider
    return method, None
