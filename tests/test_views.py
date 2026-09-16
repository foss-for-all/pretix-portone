import json
import pytest
import re
from portone_server_sdk import webhook as portone_webhook
from portone_server_sdk.errors import UnknownError
from pretix.base.models import Order, OrderPayment, Quota
from pretix.base.services.locking import LockTimeoutException
from pretix.multidomain.urlreverse import eventreverse
from types import SimpleNamespace
from unittest.mock import Mock

from pretix_portone.views import CheckoutView, ReturnView, WebhookView, _apply_locked
from tests.portone_factories import (
    cancelled_payment,
    failed_payment,
    paid_payment,
    partial_cancelled_payment,
    requested_cancellation,
    succeeded_cancellation,
)


def make_return_request(factory, event):
    req = factory.get("/")
    req.event = event
    req.organizer = event.organizer
    return req


def make_return_view(order, payment, request):
    view = ReturnView()
    view.kwargs = {"order": order.code, "payment": payment.pk, "hash": "unused"}
    view.request = request  # redirect_to_order() reads self.request, not get()'s arg
    view.order = order
    view.payment = payment  # overrides the cached_property
    return view


def portone_order_url(url_name, event, order, payment, hash_):
    return eventreverse(
        event,
        f"plugins:pretix_portone:{url_name}",
        kwargs={"order": order.code, "payment": payment.pk, "hash": hash_},
    )


def portone_webhook_url(event):
    return eventreverse(event, "plugins:pretix_portone:webhook")


def make_payment(order, amount=None, state=OrderPayment.PAYMENT_STATE_CREATED):
    payment = order.payments.create(
        provider="portone", amount=amount or order.total, state=state
    )
    payment.info_data = {"portone_payment_id": payment.full_id}
    payment.save(update_fields=["info"])
    return payment


@pytest.mark.django_db
def test_apply_locked_confirms_on_matching_paid_payment(env):
    event, order = env
    payment = make_payment(order)

    result = _apply_locked(
        payment, paid_payment(payment.full_id, int(order.total)), event
    )

    assert result is True
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


@pytest.mark.django_db
def test_apply_locked_rejects_amount_mismatch(env):
    event, order = env
    payment = make_payment(order)

    result = _apply_locked(
        payment, paid_payment(payment.full_id, int(order.total) + 1), event
    )

    assert result is False
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_FAILED


@pytest.mark.django_db
def test_apply_locked_rejects_channel_mismatch(env):
    event, order = env
    assert event.testmode is False
    payment = make_payment(order)

    # A TEST-channel payment must never confirm a live-mode order.
    result = _apply_locked(
        payment,
        paid_payment(payment.full_id, int(order.total), channel_type="TEST"),
        event,
    )

    assert result is False
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_FAILED


@pytest.mark.django_db
def test_apply_locked_confirms_paypal_payment_against_usd_expected_amount(env):
    # Regression test for the currency-aware verification fix: a PayPal payment is charged in USD
    # cents, not KRW. If we naively compared against int(payment.amount) (the raw KRW total), this would
    # either always fail or, worse, coincidentally match a different amount and silently confirm the
    # wrong charge. expected_amount/expected_currency (stored by execute_payment) must be what's compared.
    event, order = env
    payment = make_payment(order)
    payment.info_data = {
        **payment.info_data,
        "method": "PAYPAL",
        "expected_amount": 769,  # order.total (10000 KRW) converted to USD cents at some rate
        "expected_currency": "USD",
    }
    payment.save(update_fields=["info"])

    result = _apply_locked(
        payment, paid_payment(payment.full_id, 769, currency="USD"), event
    )

    assert result is True
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


@pytest.mark.django_db
def test_apply_locked_rejects_paypal_payment_checked_against_raw_krw_amount(env):
    # Proves the bug the fix above addresses: if verification were still comparing against the raw KRW
    # total (int(payment.amount) == 10000) instead of the stored USD-cents expected_amount, a real
    # PortOne response for the correct USD charge (769 cents) would be wrongly rejected as a mismatch --
    # or a maliciously/accidentally KRW-denominated 10000 "USD cents" response would wrongly be accepted.
    # This test locks in that the KRW figure is never the comparison basis once expected_amount is set.
    event, order = env
    payment = make_payment(order)
    payment.info_data = {
        **payment.info_data,
        "method": "PAYPAL",
        "expected_amount": 769,
        "expected_currency": "USD",
    }
    payment.save(update_fields=["info"])

    # A response carrying the raw KRW figure (10000) as if it were the amount, in USD -- this must be
    # rejected, proving we are not comparing against int(payment.amount) (which would accept it).
    result = _apply_locked(
        payment, paid_payment(payment.full_id, int(order.total), currency="USD"), event
    )

    assert result is False
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_FAILED


@pytest.mark.django_db
def test_apply_locked_rejects_currency_mismatch_even_with_matching_amount(env):
    # A response with the right minor-units amount but the wrong currency (e.g. KRW 769 instead of USD
    # 769 cents) must still be rejected -- amount alone is not sufficient.
    event, order = env
    payment = make_payment(order)
    payment.info_data = {
        **payment.info_data,
        "method": "PAYPAL",
        "expected_amount": 769,
        "expected_currency": "USD",
    }
    payment.save(update_fields=["info"])

    result = _apply_locked(
        payment, paid_payment(payment.full_id, 769, currency="KRW"), event
    )

    assert result is False
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_FAILED


@pytest.mark.django_db
def test_apply_locked_is_idempotent_when_already_confirmed(env):
    event, order = env
    payment = make_payment(order, state=OrderPayment.PAYMENT_STATE_CONFIRMED)

    # Simulate: return view already confirmed it, webhook arrives afterwards with the same data.
    result = _apply_locked(
        payment, paid_payment(payment.full_id, int(order.total)), event
    )

    assert result is True
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


@pytest.mark.django_db
@pytest.mark.parametrize(
    "factory_fn", [failed_payment, cancelled_payment, partial_cancelled_payment]
)
def test_apply_locked_fails_payment_on_terminal_non_paid_status(env, factory_fn):
    event, order = env
    payment = make_payment(order)

    result = _apply_locked(
        payment, factory_fn(payment.full_id, int(order.total)), event
    )

    assert result is False
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_FAILED


@pytest.mark.django_db
def test_apply_locked_records_external_refund_for_confirmed_cancelled_payment(env):
    # An organizer cancelled/refunded the charge directly in the PortOne dashboard after pretix had
    # already marked the payment CONFIRMED. This must not be silently ignored: pretix needs a matching
    # OrderRefund or it keeps believing the order is still fully paid.
    event, order = env
    payment = make_payment(order, state=OrderPayment.PAYMENT_STATE_CONFIRMED)

    result = _apply_locked(
        payment,
        cancelled_payment(
            payment.full_id,
            int(order.total),
            cancellations=[succeeded_cancellation("cancel_1", int(order.total))],
        ),
        event,
    )

    assert result is False
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
    refunds = list(payment.refunds.all())
    assert len(refunds) == 1
    assert refunds[0].amount == order.total
    assert refunds[0].info_data["cancellationId"] == "cancel_1"
    assert refunds[0].source == refunds[0].REFUND_SOURCE_EXTERNAL


@pytest.mark.django_db
def test_apply_locked_records_external_refund_for_partial_cancellation(env):
    event, order = env
    payment = make_payment(order, state=OrderPayment.PAYMENT_STATE_CONFIRMED)
    half = int(order.total) // 2

    result = _apply_locked(
        payment,
        partial_cancelled_payment(
            payment.full_id,
            int(order.total),
            cancellations=[succeeded_cancellation("cancel_1", half)],
        ),
        event,
    )

    assert result is False
    refunds = list(payment.refunds.all())
    assert len(refunds) == 1
    assert refunds[0].amount == half
    assert refunds[0].info_data["cancellationId"] == "cancel_1"


@pytest.mark.django_db
def test_apply_locked_converts_paypal_cancellation_amount_from_usd_cents(env):
    # Mirrors execute_refund's proportional scaling in reverse: a PayPal charge was recorded in USD
    # cents (expected_amount), but the OrderRefund must be created with a KRW amount matching pretix's
    # own bookkeeping (payment.amount), not the raw USD-cents figure PortOne reports.
    event, order = env
    payment = make_payment(order, state=OrderPayment.PAYMENT_STATE_CONFIRMED)
    payment.info_data = {
        **payment.info_data,
        "method": "PAYPAL",
        "expected_amount": 769,
        "expected_currency": "USD",
    }
    payment.save(update_fields=["info"])

    result = _apply_locked(
        payment,
        cancelled_payment(
            payment.full_id,
            769,
            cancellations=[succeeded_cancellation("cancel_1", 769)],
        ),
        event,
    )

    assert result is False
    refunds = list(payment.refunds.all())
    assert len(refunds) == 1
    # Full cancellation (769/769 == 1) must map back to the full pretix-side (KRW) payment amount.
    assert refunds[0].amount == order.total


@pytest.mark.django_db
def test_apply_locked_skips_already_recorded_cancellation(env):
    # execute_refund (pretix-initiated refund) already created this OrderRefund and recorded its
    # cancellationId -- a webhook reporting the same cancellation must not create a duplicate.
    event, order = env
    payment = make_payment(order, state=OrderPayment.PAYMENT_STATE_CONFIRMED)
    payment.create_external_refund(
        amount=order.total, info='{"cancellationId": "cancel_1"}'
    )
    assert payment.refunds.count() == 1

    result = _apply_locked(
        payment,
        cancelled_payment(
            payment.full_id,
            int(order.total),
            cancellations=[succeeded_cancellation("cancel_1", int(order.total))],
        ),
        event,
    )

    assert result is False
    assert payment.refunds.count() == 1


@pytest.mark.django_db
def test_apply_locked_ignores_non_succeeded_cancellations(env):
    # A RequestedPaymentCancellation is not final yet -- no money has actually moved, so no refund
    # should be recorded until a later webhook reports it as succeeded (or failed).
    event, order = env
    payment = make_payment(order, state=OrderPayment.PAYMENT_STATE_CONFIRMED)

    result = _apply_locked(
        payment,
        cancelled_payment(
            payment.full_id,
            int(order.total),
            cancellations=[requested_cancellation("cancel_1", int(order.total))],
        ),
        event,
    )

    assert result is False
    assert payment.refunds.count() == 0


@pytest.mark.django_db
def test_apply_locked_ignores_quota_exceeded_by_propagating(env, monkeypatch):
    event, order = env
    payment = make_payment(order)

    def raise_quota_exceeded(*args, **kwargs):
        raise Quota.QuotaExceededException("sold out")

    monkeypatch.setattr(OrderPayment, "confirm", raise_quota_exceeded)

    with pytest.raises(Quota.QuotaExceededException):
        _apply_locked(payment, paid_payment(payment.full_id, int(order.total)), event)


@pytest.mark.django_db
def test_webhook_view_rejects_invalid_signature(env, factory, monkeypatch):
    event, order = env

    def raise_invalid(*args, **kwargs):
        raise portone_webhook.WebhookVerificationError("INVALID_SIGNATURE")

    monkeypatch.setattr("pretix_portone.views.portone_webhook.verify", raise_invalid)

    req = factory.post("/", data=json.dumps({}), content_type="application/json")
    req.event = event

    resp = WebhookView.as_view()(req)

    assert resp.status_code == 400


@pytest.mark.django_db
def test_webhook_view_confirms_known_payment(env, factory, monkeypatch):
    event, order = env
    payment = make_payment(order)
    fake_hook = SimpleNamespace(data=SimpleNamespace(payment_id=payment.full_id))
    monkeypatch.setattr(
        "pretix_portone.views.portone_webhook.verify", lambda *a, **k: fake_hook
    )

    class FakeClient:
        payment = SimpleNamespace(
            get_payment=lambda payment_id: paid_payment(payment_id, int(order.total))
        )

    monkeypatch.setattr(
        "pretix_portone.views.get_client", lambda provider: FakeClient()
    )

    req = factory.post("/", data=json.dumps({}), content_type="application/json")
    req.event = event

    resp = WebhookView.as_view()(req)

    assert resp.status_code == 200
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


@pytest.mark.django_db
def test_webhook_view_ignores_unknown_payment_id(env, factory, monkeypatch):
    event, order = env
    fake_hook = SimpleNamespace(data=SimpleNamespace(payment_id="NOSUCH-P-99"))
    monkeypatch.setattr(
        "pretix_portone.views.portone_webhook.verify", lambda *a, **k: fake_hook
    )

    req = factory.post("/", data=json.dumps({}), content_type="application/json")
    req.event = event

    resp = WebhookView.as_view()(req)

    assert resp.status_code == 200


@pytest.mark.django_db
def test_webhook_view_returns_503_on_lock_timeout(env, factory, monkeypatch):
    # So PortOne retries the delivery later instead of the event being lost.
    event, order = env
    payment = make_payment(order)
    fake_hook = SimpleNamespace(data=SimpleNamespace(payment_id=payment.full_id))
    monkeypatch.setattr(
        "pretix_portone.views.portone_webhook.verify", lambda *a, **k: fake_hook
    )
    monkeypatch.setattr("pretix_portone.views.get_client", lambda provider: Mock())

    def raise_lock_timeout(*args, **kwargs):
        raise LockTimeoutException()

    monkeypatch.setattr("pretix_portone.views.verify_and_apply", raise_lock_timeout)

    req = factory.post("/", data=json.dumps({}), content_type="application/json")
    req.event = event

    resp = WebhookView.as_view()(req)

    assert resp.status_code == 503


@pytest.mark.django_db
def test_webhook_view_returns_200_on_quota_exceeded(env, factory, monkeypatch):
    # Deliberately swallowed, not surfaced as an error status -- retrying won't make the quota
    # reappear, and the payment itself was already recorded correctly by _apply_locked.
    event, order = env
    payment = make_payment(order)
    fake_hook = SimpleNamespace(data=SimpleNamespace(payment_id=payment.full_id))
    monkeypatch.setattr(
        "pretix_portone.views.portone_webhook.verify", lambda *a, **k: fake_hook
    )
    monkeypatch.setattr("pretix_portone.views.get_client", lambda provider: Mock())

    def raise_quota_exceeded(*args, **kwargs):
        raise Quota.QuotaExceededException("sold out")

    monkeypatch.setattr("pretix_portone.views.verify_and_apply", raise_quota_exceeded)

    req = factory.post("/", data=json.dumps({}), content_type="application/json")
    req.event = event

    resp = WebhookView.as_view()(req)

    assert resp.status_code == 200


@pytest.mark.django_db
def test_checkout_view_params_use_test_channel_in_test_mode(env, factory):
    event, order = env
    event.testmode = True
    event.save()
    payment = make_payment(order)
    payment.info_data = {**payment.info_data, "method": "EASY_PAY:KAKAOPAY"}
    payment.save(update_fields=["info"])

    view = CheckoutView()
    view.kwargs = {"order": order.code, "payment": payment.pk, "hash": "unused"}
    view.order = order
    view.payment = payment  # overrides the cached_property

    req = factory.get("/")
    req.event = event
    req.organizer = event.organizer

    resp = view.get(req)

    assert resp.status_code == 200
    match = re.search(
        r'<script id="portone-params" type="application/json">(.*?)</script>',
        resp.content.decode(),
        re.DOTALL,
    )
    params = json.loads(match.group(1))

    assert (
        params["channelKey"] == "channel-key-test"
    )  # event.testmode -> test channel, not live
    assert params["payMethod"] == "EASY_PAY"
    assert params["easyPay"]["easyPayProvider"] == "KAKAOPAY"
    assert params["totalAmount"] == int(payment.amount)
    assert params["paymentId"] == payment.full_id
    assert params["forceRedirect"] is True


@pytest.mark.django_db
def test_checkout_view_naverpay_uses_hub_channel_by_default(env, factory):
    event, order = env
    event.testmode = True
    event.save()
    payment = make_payment(order)
    payment.info_data = {**payment.info_data, "method": "EASY_PAY:NAVERPAY"}
    payment.save(update_fields=["info"])

    view = CheckoutView()
    view.kwargs = {"order": order.code, "payment": payment.pk, "hash": "unused"}
    view.order = order
    view.payment = payment

    req = factory.get("/")
    req.event = event
    req.organizer = event.organizer

    resp = view.get(req)
    params = json.loads(
        re.search(
            r'<script id="portone-params" type="application/json">(.*?)</script>',
            resp.content.decode(),
            re.DOTALL,
        ).group(1)
    )

    # No direct Naver Pay channel configured -> routes through the domestic PG hub channel, with
    # easyPay.easyPayProvider set and no windowType override (see views.py for why: that override is
    # silently ignored on this route anyway).
    assert params["channelKey"] == "channel-key-test"
    assert params["easyPay"]["easyPayProvider"] == "NAVERPAY"
    assert "windowType" not in params


@pytest.mark.django_db
def test_checkout_view_naverpay_uses_direct_channel_when_configured(env, factory):
    event, order = env
    event.testmode = True
    event.save()
    event.settings.set(
        "payment_portone_naverpay_test_channel_key", "naverpay-channel-test"
    )
    payment = make_payment(order)
    payment.info_data = {**payment.info_data, "method": "EASY_PAY:NAVERPAY"}
    payment.save(update_fields=["info"])

    view = CheckoutView()
    view.kwargs = {"order": order.code, "payment": payment.pk, "hash": "unused"}
    view.order = order
    view.payment = payment

    req = factory.get("/")
    req.event = event
    req.organizer = event.organizer

    resp = view.get(req)
    params = json.loads(
        re.search(
            r'<script id="portone-params" type="application/json">(.*?)</script>',
            resp.content.decode(),
            re.DOTALL,
        ).group(1)
    )

    # Direct Naver Pay channel configured -> routes through it instead, with the PG-mandated windowType
    # and no easyPay wrapper (the channel itself is Naver Pay-specific).
    assert params["channelKey"] == "naverpay-channel-test"
    assert params["windowType"] == {"pc": "POPUP", "mobile": "REDIRECTION"}
    assert "easyPay" not in params


@pytest.mark.django_db
def test_checkout_view_naverpay_falls_back_when_only_live_key_set_in_testmode(
    env, factory
):
    # Only the live direct channel key is configured (e.g. a partial rollout), but the event is in test
    # mode -- naverpay_channel_key() has no live key to give for this mode, so we must fall back to the
    # hub route instead of sending PortOne an empty channelKey.
    event, order = env
    event.testmode = True
    event.save()
    event.settings.set(
        "payment_portone_naverpay_live_channel_key", "naverpay-channel-live"
    )
    payment = make_payment(order)
    payment.info_data = {**payment.info_data, "method": "EASY_PAY:NAVERPAY"}
    payment.save(update_fields=["info"])

    view = CheckoutView()
    view.kwargs = {"order": order.code, "payment": payment.pk, "hash": "unused"}
    view.order = order
    view.payment = payment

    req = factory.get("/")
    req.event = event
    req.organizer = event.organizer

    resp = view.get(req)
    params = json.loads(
        re.search(
            r'<script id="portone-params" type="application/json">(.*?)</script>',
            resp.content.decode(),
            re.DOTALL,
        ).group(1)
    )

    assert params["channelKey"] == "channel-key-test"
    assert params["easyPay"]["easyPayProvider"] == "NAVERPAY"
    assert "windowType" not in params


@pytest.mark.django_db
def test_checkout_view_naverpay_falls_back_when_only_test_key_set_live(env, factory):
    # Mirror case: only the test direct channel key is configured, but the event is live -- must fall
    # back to the hub route rather than sending an empty channelKey.
    event, order = env
    event.testmode = False
    event.save()
    event.settings.set(
        "payment_portone_naverpay_test_channel_key", "naverpay-channel-test"
    )
    payment = make_payment(order)
    payment.info_data = {**payment.info_data, "method": "EASY_PAY:NAVERPAY"}
    payment.save(update_fields=["info"])

    view = CheckoutView()
    view.kwargs = {"order": order.code, "payment": payment.pk, "hash": "unused"}
    view.order = order
    view.payment = payment

    req = factory.get("/")
    req.event = event
    req.organizer = event.organizer

    resp = view.get(req)
    params = json.loads(
        re.search(
            r'<script id="portone-params" type="application/json">(.*?)</script>',
            resp.content.decode(),
            re.DOTALL,
        ).group(1)
    )

    assert params["channelKey"] == "channel-key-live"
    assert params["easyPay"]["easyPayProvider"] == "NAVERPAY"
    assert "windowType" not in params


@pytest.mark.django_db
def test_checkout_view_paypal_renders_loadpaymentui_params(env, factory):
    event, order = env
    event.testmode = True
    event.save()
    event.settings.set("payment_portone_paypal_test_channel_key", "paypal-channel-test")
    event.settings.set("payment_portone_paypal_krw_usd_rate", "1300")
    payment = make_payment(order)
    payment.info_data = {
        **payment.info_data,
        "method": "PAYPAL",
        "expected_amount": 769,
        "expected_currency": "USD",
    }
    payment.save(update_fields=["info"])

    view = CheckoutView()
    view.kwargs = {"order": order.code, "payment": payment.pk, "hash": "unused"}
    view.order = order
    view.payment = payment

    req = factory.get("/")
    req.event = event
    req.organizer = event.organizer

    resp = view.get(req)

    assert resp.status_code == 200
    body = resp.content.decode()
    match = re.search(
        r'<script id="portone-params" type="application/json">(.*?)</script>',
        body,
        re.DOTALL,
    )
    params = json.loads(match.group(1))

    assert params["uiType"] == "PAYPAL_SPB"
    assert params["channelKey"] == "paypal-channel-test"
    assert params["totalAmount"] == 769
    assert params["currency"] == "USD"
    # PayPal never takes payMethod/forceRedirect -- omitting payMethod is required per PortOne's docs,
    # and forceRedirect belongs only to the requestPayment()/redirect-mode flow, not loadPaymentUI().
    assert "payMethod" not in params
    assert "forceRedirect" not in params
    assert params["bypass"]["paypal_v2"]["additional_data"]

    # checkout_paypal.js reads these directly by element id (portone-return-url's data-url attribute,
    # portone-messages' JSON) -- not exercised at all by the portone-params assertions above.
    return_url_match = re.search(r'id="portone-return-url" data-url="([^"]*)"', body)
    return_url = return_url_match.group(1)
    assert "/portone/return/" in return_url
    assert order.code in return_url
    assert str(payment.pk) in return_url

    messages_match = re.search(
        r'<script id="portone-messages" type="application/json">(.*?)</script>',
        body,
        re.DOTALL,
    )
    messages_ctx = json.loads(messages_match.group(1))
    assert messages_ctx["sdkLoadError"]
    assert messages_ctx["paymentError"]


@pytest.mark.django_db
def test_return_view_confirms_and_redirects_on_paid_payment(env, factory, monkeypatch):
    event, order = env
    payment = make_payment(order)

    class FakeClient:
        payment = SimpleNamespace(
            get_payment=lambda payment_id: paid_payment(payment_id, int(order.total))
        )

    monkeypatch.setattr(
        "pretix_portone.views.get_client", lambda provider: FakeClient()
    )

    req = make_return_request(factory, event)
    view = make_return_view(order, payment, req)
    resp = view.get(req)

    assert resp.status_code == 302
    assert resp.url.endswith("?paid=yes")
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED


@pytest.mark.django_db
def test_return_view_redirects_without_500_on_portone_error(env, factory, monkeypatch):
    event, order = env
    payment = make_payment(order)

    class FakeClient:
        payment = SimpleNamespace(get_payment=Mock(side_effect=UnknownError(error={})))

    monkeypatch.setattr(
        "pretix_portone.views.get_client", lambda provider: FakeClient()
    )

    req = make_return_request(factory, event)
    view = make_return_view(order, payment, req)
    resp = view.get(req)

    assert resp.status_code == 302
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CREATED


@pytest.mark.django_db
def test_return_view_redirects_without_500_on_lock_timeout(env, factory, monkeypatch):
    event, order = env
    payment = make_payment(order)

    monkeypatch.setattr("pretix_portone.views.get_client", lambda provider: Mock())

    def raise_lock_timeout(*args, **kwargs):
        raise LockTimeoutException()

    monkeypatch.setattr("pretix_portone.views.verify_and_apply", raise_lock_timeout)

    req = make_return_request(factory, event)
    view = make_return_view(order, payment, req)
    resp = view.get(req)

    assert resp.status_code == 302


@pytest.mark.django_db
def test_return_view_redirects_without_500_on_quota_exceeded(env, factory, monkeypatch):
    event, order = env
    payment = make_payment(order)

    monkeypatch.setattr("pretix_portone.views.get_client", lambda provider: Mock())

    def raise_quota_exceeded(*args, **kwargs):
        raise Quota.QuotaExceededException("sold out")

    monkeypatch.setattr("pretix_portone.views.verify_and_apply", raise_quota_exceeded)

    req = make_return_request(factory, event)
    view = make_return_view(order, payment, req)
    resp = view.get(req)

    assert resp.status_code == 302


@pytest.mark.django_db
def test_return_view_skips_reverification_when_already_confirmed(
    env, factory, monkeypatch
):
    event, order = env
    payment = make_payment(order, state=OrderPayment.PAYMENT_STATE_CONFIRMED)
    order.status = Order.STATUS_PAID
    order.save(update_fields=["status"])

    get_client_mock = Mock()
    monkeypatch.setattr("pretix_portone.views.get_client", get_client_mock)

    req = make_return_request(factory, event)
    view = make_return_view(order, payment, req)
    resp = view.get(req)

    get_client_mock.assert_not_called()
    assert resp.status_code == 302


# The tests above call CheckoutView/ReturnView directly, bypassing PortOneOrderView.dispatch() and thus
# the get_with_secret_check() hash/permission check entirely -- appropriate for exercising get()'s own
# logic in isolation, but it means none of them would notice if that check were weakened or removed. The
# tests below drive the real URLconf (pretix_portone/urls.py, resolved through pretix's own
# maindomain_urlconf) with Django's test client, so dispatch() and the hash check actually run.


@pytest.mark.django_db
def test_checkout_view_dispatch_accepts_valid_hash(client, env):
    event, order = env
    payment = make_payment(order)
    payment.info_data = {**payment.info_data, "method": "EASY_PAY:KAKAOPAY"}
    payment.save(update_fields=["info"])
    hash_ = order.tagged_secret(f"plugins:pretix_portone:checkout:{payment.pk}")

    resp = client.get(portone_order_url("checkout", event, order, payment, hash_))

    assert resp.status_code == 200
    assert b"portone-params" in resp.content


@pytest.mark.django_db
def test_checkout_view_dispatch_rejects_tampered_hash(client, env):
    event, order = env
    payment = make_payment(order)
    hash_ = order.tagged_secret(f"plugins:pretix_portone:checkout:{payment.pk}")
    tampered = ("0" if hash_[0] != "0" else "1") + hash_[1:]

    resp = client.get(portone_order_url("checkout", event, order, payment, tampered))

    assert resp.status_code == 404


@pytest.mark.django_db
def test_checkout_view_dispatch_rejects_hash_for_different_payment(client, env):
    # A hash that's a valid tagged_secret, just for a different payment's tag -- must not authorize
    # access to this payment's checkout page.
    event, order = env
    payment = make_payment(order)
    other_payment = make_payment(order)
    wrong_hash = order.tagged_secret(
        f"plugins:pretix_portone:checkout:{other_payment.pk}"
    )

    resp = client.get(portone_order_url("checkout", event, order, payment, wrong_hash))

    assert resp.status_code == 404


@pytest.mark.django_db
def test_return_view_dispatch_accepts_valid_hash(client, env):
    event, order = env
    payment = make_payment(order, state=OrderPayment.PAYMENT_STATE_CONFIRMED)
    order.status = Order.STATUS_PAID
    order.save(update_fields=["status"])
    hash_ = order.tagged_secret(f"plugins:pretix_portone:return:{payment.pk}")

    resp = client.get(portone_order_url("return", event, order, payment, hash_))

    assert resp.status_code == 302
    assert resp.url.endswith("?paid=yes")


@pytest.mark.django_db
def test_return_view_dispatch_rejects_tampered_hash(client, env):
    event, order = env
    payment = make_payment(order, state=OrderPayment.PAYMENT_STATE_CONFIRMED)
    hash_ = order.tagged_secret(f"plugins:pretix_portone:return:{payment.pk}")
    tampered = ("0" if hash_[0] != "0" else "1") + hash_[1:]

    resp = client.get(portone_order_url("return", event, order, payment, tampered))

    assert resp.status_code == 404


@pytest.mark.django_db
def test_return_view_dispatch_rejects_hash_for_different_payment(client, env):
    event, order = env
    payment = make_payment(order, state=OrderPayment.PAYMENT_STATE_CONFIRMED)
    other_payment = make_payment(order, state=OrderPayment.PAYMENT_STATE_CONFIRMED)
    wrong_hash = order.tagged_secret(
        f"plugins:pretix_portone:return:{other_payment.pk}"
    )

    resp = client.get(portone_order_url("return", event, order, payment, wrong_hash))

    assert resp.status_code == 404


@pytest.mark.django_db
def test_webhook_view_dispatch_via_real_url(client, env, monkeypatch):
    # WebhookView has no secret-hash check (PortOne signs the payload itself), but its URLconf wiring
    # (namespace, require_live=False) is otherwise untested by the direct-as_view() webhook tests above.
    event, order = env
    payment = make_payment(order)
    fake_hook = SimpleNamespace(data=SimpleNamespace(payment_id=payment.full_id))
    monkeypatch.setattr(
        "pretix_portone.views.portone_webhook.verify", lambda *a, **k: fake_hook
    )

    class FakeClient:
        payment = SimpleNamespace(
            get_payment=lambda payment_id: paid_payment(payment_id, int(order.total))
        )

    monkeypatch.setattr(
        "pretix_portone.views.get_client", lambda provider: FakeClient()
    )

    resp = client.post(
        portone_webhook_url(event), data=json.dumps({}), content_type="application/json"
    )

    assert resp.status_code == 200
    payment.refresh_from_db()
    assert payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED
