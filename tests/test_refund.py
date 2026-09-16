import pytest
from decimal import Decimal
from portone_server_sdk.errors import UnknownError
from portone_server_sdk.payment import (
    CancelPaymentResponse,
    FailedPaymentCancellation,
    RequestedPaymentCancellation,
    SucceededPaymentCancellation,
)
from pretix.base.models import OrderRefund
from pretix.base.payment import PaymentException

from pretix_portone.payment import PortOne


class FakePaymentClient:
    def __init__(self, response=None, exc=None):
        self.response = response
        self.exc = exc
        self.calls = []

    def cancel_payment(self, **kwargs):
        self.calls.append(kwargs)
        if self.exc:
            raise self.exc
        return self.response


class FakeClient:
    """Mirrors PortOneClient's shape: the real SDK exposes REST calls under a .payment namespace."""

    def __init__(self, payment_client):
        self.payment = payment_client


def make_refund(order, amount, full_amount=None, expected_amount=None):
    payment = order.payments.create(
        provider="portone",
        amount=full_amount or amount,
        state="confirmed",
    )
    payment.info_data = {"portone_payment_id": payment.full_id}
    if expected_amount is not None:
        payment.info_data = {**payment.info_data, "expected_amount": expected_amount}
    payment.save(update_fields=["info"])
    return OrderRefund.objects.create(
        order=order,
        payment=payment,
        provider="portone",
        amount=amount,
        source=OrderRefund.REFUND_SOURCE_ADMIN,
        state=OrderRefund.REFUND_STATE_CREATED,
    )


@pytest.mark.django_db
def test_execute_refund_full_success_calls_done(env, monkeypatch):
    event, order = env
    refund = make_refund(order, order.total)
    fake_client = FakePaymentClient(
        response=CancelPaymentResponse(
            cancellation=SucceededPaymentCancellation(
                id="cancel_1",
                total_amount=int(order.total),
                tax_free_amount=0,
                vat_amount=0,
                reason="Refund via pretix",
                requested_at="2026-01-01T00:00:00Z",
            )
        )
    )
    monkeypatch.setattr(
        "pretix_portone.payment.get_client", lambda provider: FakeClient(fake_client)
    )

    PortOne(event).execute_refund(refund)

    assert fake_client.calls[0]["payment_id"] == refund.payment.full_id
    assert fake_client.calls[0]["amount"] is None  # full refund omits amount
    refund.refresh_from_db()
    assert refund.state == OrderRefund.REFUND_STATE_DONE
    assert refund.info_data["cancellationId"] == "cancel_1"


@pytest.mark.django_db
def test_execute_refund_partial_passes_integer_amount(env, monkeypatch):
    event, order = env
    refund = make_refund(order, 3000, full_amount=order.total)
    fake_client = FakePaymentClient(
        response=CancelPaymentResponse(
            cancellation=SucceededPaymentCancellation(
                id="cancel_2",
                total_amount=3000,
                tax_free_amount=0,
                vat_amount=0,
                reason="Refund via pretix",
                requested_at="2026-01-01T00:00:00Z",
            )
        )
    )
    monkeypatch.setattr(
        "pretix_portone.payment.get_client", lambda provider: FakeClient(fake_client)
    )

    PortOne(event).execute_refund(refund)

    assert fake_client.calls[0]["amount"] == 3000
    assert isinstance(fake_client.calls[0]["amount"], int)


@pytest.mark.django_db
def test_execute_refund_partial_scaling_rounds_half_up(env, monkeypatch):
    # expected_amount=2 scaled by refund.amount/payment.amount == 1/4 lands exactly on the 0.5 boundary.
    # Python's builtin round() on a Decimal uses the ambient decimal context (ROUND_HALF_EVEN by
    # default), which would round this down to 0. execute_refund must instead round up to 1, consistent
    # with krw_to_usd_minor_units()'s ROUND_HALF_UP policy for the original charge -- otherwise two such
    # legs of a split refund would sum to less than what was actually charged.
    event, order = env
    refund = make_refund(
        order, Decimal("1"), full_amount=Decimal("4"), expected_amount=2
    )
    fake_client = FakePaymentClient(
        response=CancelPaymentResponse(
            cancellation=SucceededPaymentCancellation(
                id="cancel_half_up",
                total_amount=1,
                tax_free_amount=0,
                vat_amount=0,
                reason="Refund via pretix",
                requested_at="2026-01-01T00:00:00Z",
            )
        )
    )
    monkeypatch.setattr(
        "pretix_portone.payment.get_client", lambda provider: FakeClient(fake_client)
    )

    PortOne(event).execute_refund(refund)

    assert fake_client.calls[0]["amount"] == 1


@pytest.mark.django_db
def test_execute_refund_failed_cancellation_raises(env, monkeypatch):
    event, order = env
    refund = make_refund(order, order.total)
    fake_client = FakePaymentClient(
        response=CancelPaymentResponse(
            cancellation=FailedPaymentCancellation(
                id="cancel_3",
                total_amount=int(order.total),
                tax_free_amount=0,
                vat_amount=0,
                reason="already cancelled",
                requested_at="2026-01-01T00:00:00Z",
            )
        )
    )
    monkeypatch.setattr(
        "pretix_portone.payment.get_client", lambda provider: FakeClient(fake_client)
    )

    with pytest.raises(PaymentException):
        PortOne(event).execute_refund(refund)

    refund.refresh_from_db()
    assert refund.state != OrderRefund.REFUND_STATE_DONE


@pytest.mark.django_db
def test_execute_refund_requested_leaves_refund_pending(env, monkeypatch):
    event, order = env
    refund = make_refund(order, order.total)
    fake_client = FakePaymentClient(
        response=CancelPaymentResponse(
            cancellation=RequestedPaymentCancellation(
                id="cancel_4",
                total_amount=int(order.total),
                tax_free_amount=0,
                vat_amount=0,
                reason="Refund via pretix",
                requested_at="2026-01-01T00:00:00Z",
            )
        )
    )
    monkeypatch.setattr(
        "pretix_portone.payment.get_client", lambda provider: FakeClient(fake_client)
    )

    PortOne(event).execute_refund(refund)

    refund.refresh_from_db()
    assert refund.state == OrderRefund.REFUND_STATE_CREATED


@pytest.mark.django_db
def test_execute_refund_portone_error_raises_payment_exception(env, monkeypatch):
    event, order = env
    refund = make_refund(order, order.total)
    fake_client = FakePaymentClient(exc=UnknownError(error={}))
    monkeypatch.setattr(
        "pretix_portone.payment.get_client", lambda provider: FakeClient(fake_client)
    )

    with pytest.raises(PaymentException):
        PortOne(event).execute_refund(refund)
