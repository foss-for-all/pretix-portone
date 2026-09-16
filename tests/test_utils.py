from pretix_portone.utils import easy_pay_params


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
