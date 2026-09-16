"""
Helpers to build minimal-but-valid instances of the portone_server_sdk payment dataclasses, so tests can
exercise our isinstance()-based status handling without going through real (de)serialization.
"""

from portone_server_sdk.common import Customer, SelectedChannel
from portone_server_sdk.payment import (
    CancelledPayment,
    FailedPayment,
    PaidPayment,
    PartialCancelledPayment,
    PaymentAmount,
    PaymentOrigin,
    RequestedPaymentCancellation,
    SucceededPaymentCancellation,
)

DEFAULT_ORIGIN = PaymentOrigin(platform_type="API", ip_address="127.0.0.1")
DEFAULT_CUSTOMER = Customer()


def channel(channel_type="LIVE"):
    return SelectedChannel(
        type=channel_type, pg_provider="TOSSPAYMENTS", pg_merchant_id="merchant_test"
    )


def amount(total):
    return PaymentAmount(
        total=total,
        tax_free=0,
        discount=0,
        paid=total,
        cancelled=0,
        cancelled_tax_free=0,
    )


def paid_payment(
    payment_id, total, channel_type="LIVE", transaction_id="txn_1", currency="KRW"
):
    return PaidPayment(
        id=payment_id,
        transaction_id=transaction_id,
        merchant_id="merchant_test",
        store_id="store_test",
        channel=channel(channel_type),
        version="V2",
        requested_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
        status_changed_at="2026-01-01T00:00:00Z",
        order_name="Test order",
        amount=amount(total),
        currency=currency,
        customer=DEFAULT_CUSTOMER,
        origin=DEFAULT_ORIGIN,
        paid_at="2026-01-01T00:00:00Z",
        disputes=[],
    )


def failed_payment(payment_id, total, transaction_id="txn_1"):
    from portone_server_sdk.payment import PaymentFailure

    return FailedPayment(
        id=payment_id,
        transaction_id=transaction_id,
        merchant_id="merchant_test",
        store_id="store_test",
        version="V2",
        requested_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
        status_changed_at="2026-01-01T00:00:00Z",
        order_name="Test order",
        amount=amount(total),
        currency="KRW",
        customer=DEFAULT_CUSTOMER,
        origin=DEFAULT_ORIGIN,
        failed_at="2026-01-01T00:00:00Z",
        failure=PaymentFailure(reason="card declined"),
    )


def succeeded_cancellation(cancellation_id, total_amount, reason="Refund via pretix"):
    return SucceededPaymentCancellation(
        id=cancellation_id,
        total_amount=total_amount,
        tax_free_amount=0,
        vat_amount=0,
        reason=reason,
        requested_at="2026-01-01T00:00:00Z",
    )


def requested_cancellation(cancellation_id, total_amount, reason="Refund via pretix"):
    return RequestedPaymentCancellation(
        id=cancellation_id,
        total_amount=total_amount,
        tax_free_amount=0,
        vat_amount=0,
        reason=reason,
        requested_at="2026-01-01T00:00:00Z",
    )


def cancelled_payment(payment_id, total, transaction_id="txn_1", cancellations=None):
    return CancelledPayment(
        id=payment_id,
        transaction_id=transaction_id,
        merchant_id="merchant_test",
        store_id="store_test",
        channel=channel(),
        version="V2",
        requested_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
        status_changed_at="2026-01-01T00:00:00Z",
        order_name="Test order",
        amount=amount(total),
        currency="KRW",
        customer=DEFAULT_CUSTOMER,
        origin=DEFAULT_ORIGIN,
        cancellations=cancellations if cancellations is not None else [],
        cancelled_at="2026-01-01T00:00:00Z",
    )


def partial_cancelled_payment(
    payment_id, total, transaction_id="txn_1", cancellations=None
):
    return PartialCancelledPayment(
        id=payment_id,
        transaction_id=transaction_id,
        merchant_id="merchant_test",
        store_id="store_test",
        channel=channel(),
        version="V2",
        requested_at="2026-01-01T00:00:00Z",
        updated_at="2026-01-01T00:00:00Z",
        status_changed_at="2026-01-01T00:00:00Z",
        order_name="Test order",
        amount=amount(total),
        currency="KRW",
        customer=DEFAULT_CUSTOMER,
        origin=DEFAULT_ORIGIN,
        cancellations=cancellations if cancellations is not None else [],
        cancelled_at="2026-01-01T00:00:00Z",
    )
