import json
import logging
from decimal import ROUND_HALF_UP, Decimal
from django.contrib import messages
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.decorators import method_decorator
from django.utils.functional import cached_property
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from portone_server_sdk import webhook as portone_webhook
from portone_server_sdk.errors import PortOneError
from portone_server_sdk.payment import (
    CancelledPayment,
    FailedPayment,
    PaidPayment,
    PartialCancelledPayment,
    SucceededPaymentCancellation,
)
from pretix.base.models import Order, OrderPayment, Quota
from pretix.base.services.locking import LockTimeoutException
from pretix.helpers import OF_SELF
from pretix.multidomain.urlreverse import eventreverse, eventreverse_absolute

from .utils import (
    PAYPAL,
    channel_key,
    easy_pay_params,
    get_client,
    naverpay_channel_key,
    parse_method,
    paypal_channel_key,
    paypal_stc_fields,
)

logger = logging.getLogger(__name__)


def verify_and_apply(payment: OrderPayment, portone_payment, event) -> bool:
    """
    Shared verification logic used by both the return view and the webhook view.

    ``portone_payment`` must come from a fresh, direct call to the PortOne API (GET /payments/{id}) --
    never from an unverified client redirect parameter or webhook payload. Compares it against our own
    records and moves the OrderPayment into the right state. Returns True if the payment ended up confirmed.
    May raise Quota.QuotaExceededException, which callers must handle.

    Locks the OrderPayment row for the duration of the state check-and-mutate so that a return-view
    request and a webhook for the same payment can never both act on a stale state (e.g. double-confirm).
    """
    with transaction.atomic():
        payment = OrderPayment.objects.select_for_update(of=OF_SELF).get(pk=payment.pk)
        return _apply_locked(payment, portone_payment, event)


def _apply_locked(payment: OrderPayment, portone_payment, event) -> bool:
    if isinstance(portone_payment, PaidPayment):
        expected_channel_type = "TEST" if event.testmode else "LIVE"
        actual_channel_type = getattr(portone_payment.channel, "type", None)
        # expected_amount/expected_currency are stored at checkout time (execute_payment) and reflect what
        # we actually told PortOne to charge -- e.g. USD cents for PayPal, KRW for everything else. Never
        # assume KRW here: comparing a USD-cents PortOne amount against a raw KRW pretix amount would
        # either always fail, or coincidentally "match" and silently verify the wrong amount.
        expected_amount = payment.info_data.get("expected_amount")
        expected_currency = payment.info_data.get("expected_currency")
        if expected_amount is None:
            expected_amount = int(payment.amount)
        if expected_currency is None:
            expected_currency = event.currency
        amount_ok = (
            portone_payment.amount.total == expected_amount
            and portone_payment.currency == expected_currency
        )
        channel_ok = actual_channel_type == expected_channel_type

        if not amount_ok or not channel_ok:
            logger.error(
                "PortOne payment %s for OrderPayment %s failed verification (amount_ok=%s, channel_ok=%s, "
                "expected_channel=%s, actual_channel=%s, expected_amount=%s %s, actual_amount=%s %s)",
                portone_payment.id,
                payment.full_id,
                amount_ok,
                channel_ok,
                expected_channel_type,
                actual_channel_type,
                expected_amount,
                expected_currency,
                portone_payment.amount.total,
                portone_payment.currency,
            )
            if payment.state in (
                OrderPayment.PAYMENT_STATE_CREATED,
                OrderPayment.PAYMENT_STATE_PENDING,
            ):
                payment.fail(
                    log_data={
                        "portone_status": "PAID",
                        "amount_ok": amount_ok,
                        "channel_ok": channel_ok,
                    }
                )
            return False

        if payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED:
            return True

        payment.info_data = {
            **payment.info_data,
            "portone_payment_id": portone_payment.id,
            "transactionId": portone_payment.transaction_id,
            "pgTxId": getattr(portone_payment, "pg_tx_id", None),
        }
        payment.save(update_fields=["info"])

        if payment.state in (
            OrderPayment.PAYMENT_STATE_CREATED,
            OrderPayment.PAYMENT_STATE_PENDING,
            OrderPayment.PAYMENT_STATE_CANCELED,
            OrderPayment.PAYMENT_STATE_FAILED,
        ):
            payment.confirm()
        return True

    if isinstance(
        portone_payment, (FailedPayment, CancelledPayment, PartialCancelledPayment)
    ):
        if payment.state in (
            OrderPayment.PAYMENT_STATE_CREATED,
            OrderPayment.PAYMENT_STATE_PENDING,
        ):
            payment.fail(log_data={"portone_status": type(portone_payment).__name__})
        elif payment.state == OrderPayment.PAYMENT_STATE_CONFIRMED and isinstance(
            portone_payment, (CancelledPayment, PartialCancelledPayment)
        ):
            # Already marked paid, and PortOne now reports a (partial) cancellation -- most commonly an
            # organizer refunding directly through the PortOne console instead of pretix's own refund UI.
            # Record it as an OrderRefund so pretix's paid status and refund bookkeeping stay accurate.
            _record_external_cancellations(payment, portone_payment, event)
        return False

    # ReadyPayment, PayPendingPayment, VirtualAccountIssuedPayment: still in progress, or out of our v1
    # scope (virtual account). Leave the OrderPayment state as-is; a later webhook or a retried return
    # will resolve it.
    logger.info(
        "PortOne payment for OrderPayment %s is in intermediate state %s, leaving as-is",
        payment.full_id,
        type(portone_payment).__name__,
    )
    return False


def _record_external_cancellations(
    payment: OrderPayment, portone_payment, event
) -> None:
    """
    Creates an OrderRefund for every succeeded PortOne cancellation on ``portone_payment`` that isn't
    already reflected in pretix, identified by PortOne's own cancellation id. This covers both a
    cancellation initiated externally (the organizer refunding through the PortOne console) and, safely,
    one that went through pretix's own refund UI (execute_refund already recorded that cancellation id on
    its OrderRefund, so it's skipped here).
    """
    known_ids = {r.info_data.get("cancellationId") for r in payment.refunds.all()}

    expected_amount = payment.info_data.get("expected_amount")
    if expected_amount is None:
        expected_amount = int(payment.amount)

    for cancellation in portone_payment.cancellations:
        if not isinstance(cancellation, SucceededPaymentCancellation):
            # FailedPaymentCancellation moved no money; RequestedPaymentCancellation is not final yet --
            # a later webhook delivery will report it as succeeded (or failed).
            continue
        if cancellation.id in known_ids:
            continue

        # cancellation.total_amount is in whatever currency/units we told PortOne to charge (e.g. USD
        # cents for PayPal) -- the exact inverse of the proportional scaling execute_refund uses to go
        # from a pretix refund.amount to a PortOne cancel_payment amount.
        local_amount = (
            payment.amount
            * Decimal(cancellation.total_amount)
            / Decimal(expected_amount)
        ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        payment.create_external_refund(
            amount=local_amount,
            info=json.dumps(
                {
                    "cancellationId": cancellation.id,
                    "status": type(cancellation).__name__,
                },
                sort_keys=True,
            ),
        )
        logger.info(
            "Recorded external PortOne cancellation %s (%s %s) for OrderPayment %s as a refund",
            cancellation.id,
            local_amount,
            event.currency,
            payment.full_id,
        )


class PortOneOrderView:
    def dispatch(self, request, *args, **kwargs):
        url = request.resolver_match
        try:
            self.order = request.event.orders.get_with_secret_check(
                code=kwargs["order"],
                received_secret=kwargs["hash"],
                tag=f"{url.namespace}:{url.url_name}:{kwargs['payment']}",
            )
        except Order.DoesNotExist:
            raise Http404("Unknown order")
        return super().dispatch(request, *args, **kwargs)

    @cached_property
    def payment(self):
        return get_object_or_404(
            self.order.payments, pk=self.kwargs["payment"], provider="portone"
        )

    @cached_property
    def pprov(self):
        return self.payment.payment_provider

    def redirect_to_order(self):
        return redirect(
            eventreverse(
                self.request.event,
                "presale:event.order",
                kwargs={
                    "order": self.order.code,
                    "secret": self.order.secret,
                },
            )
            + ("?paid=yes" if self.order.status == Order.STATUS_PAID else "")
        )


def _checkout_messages_ctx():
    return {
        "sdkLoadError": str(
            _(
                "Could not load PortOne. Please check your internet connection and try again."
            )
        ),
        "paymentError": str(_("The payment could not be started.")),
    }


class CheckoutView(PortOneOrderView, View):
    """
    Renders a minimal page that loads PortOne's browser SDK and drives the actual payment. This exists
    because PortOne, unlike e.g. a pure redirect-based PSP, has no PG-hosted checkout URL we could redirect
    to directly -- the payment has to be initiated by client-side JS.

    Card/easy pay use requestPayment() in redirect mode (auto-launches a PG-hosted window, comes back via
    redirectUrl). PayPal is different enough (loadPaymentUI() renders a button the user must click, result
    delivered via JS callback, not a redirect) that it gets its own template/branch below.
    """

    def _return_url(self, request):
        return eventreverse_absolute(
            request.event,
            "plugins:pretix_portone:return",
            kwargs={
                "order": self.order.code,
                "payment": self.payment.pk,
                "hash": self.order.tagged_secret(
                    f"plugins:pretix_portone:return:{self.payment.pk}"
                ),
            },
        )

    def get(self, request, *args, **kwargs):
        if self.payment.state not in (
            OrderPayment.PAYMENT_STATE_CREATED,
            OrderPayment.PAYMENT_STATE_PENDING,
        ):
            return self.redirect_to_order()

        method = self.payment.info_data.get("method")
        payment_id = (
            self.payment.info_data.get("portone_payment_id") or self.payment.full_id
        )
        # Set by execute_payment for every method -- the single source of truth for what we actually told
        # PortOne to charge, in whatever currency that method uses. Falls back for payments created before
        # this field existed.
        total_amount = self.payment.info_data.get(
            "expected_amount", int(self.payment.amount)
        )
        currency = self.payment.info_data.get(
            "expected_currency", request.event.currency
        )

        if method == PAYPAL:
            return self._get_paypal(request, payment_id, total_amount, currency)
        return self._get_default(request, method, payment_id, total_amount, currency)

    def _get_default(self, request, method, payment_id, total_amount, currency):
        pay_method, easy_pay_provider = parse_method(method)
        # Naver Pay routed through a domestic PG hub (e.g. Nice Payments) renders as an iframe, and Naver's
        # own auth step opens a *nested* popup inside it well after our "Pay now" button click -- browsers
        # block that as lacking a direct user gesture (confirmed against the real API; an explicit
        # windowType override is silently ignored on this route, so it can't be fixed from here either). A
        # *direct* Naver Pay channel instead opens a single top-level popup synchronously within the click,
        # which is not subject to the same block. Use it when a direct channel key is configured for the
        # event's *current* mode -- checking live-or-test key existence in the abstract (regardless of
        # which mode is actually active) would let a partially-configured organizer (e.g. only
        # naverpay_live_channel_key set) end up with an empty channelKey while still on the direct route.
        # Falls back to the hub route otherwise, same as when no direct channel is configured at all.
        direct_naverpay_key = (
            naverpay_channel_key(self.pprov, request.event)
            if easy_pay_provider == "NAVERPAY"
            else ""
        )
        use_direct_naverpay = bool(direct_naverpay_key)
        params = {
            "storeId": self.pprov.settings.store_id,
            "channelKey": (
                direct_naverpay_key
                if use_direct_naverpay
                else channel_key(self.pprov, request.event)
            ),
            "paymentId": payment_id,
            "orderName": "{} {}".format(request.event.name, self.order.code)[:100],
            "totalAmount": total_amount,
            "currency": currency,
            "payMethod": pay_method,
            "redirectUrl": self._return_url(request),
            # Force PortOne to always hand the result back via redirectUrl instead of sometimes resolving
            # the JS Promise instead (which happens for some payment methods/devices by default). This way
            # ReturnView is the single, reliable place we handle the outcome.
            "forceRedirect": True,
        }
        if self.order.email:
            params["customer"] = {"email": self.order.email}
        if use_direct_naverpay:
            # Required for a direct Naver Pay channel -- PC only accepts POPUP, mobile only REDIRECTION,
            # anything else errors. easyPay is omitted: the channel itself is Naver Pay-specific, so
            # easyPayProvider would just be ignored per PortOne's own docs ("PG사 자체가 간편결제사이므로
            # easyPayProvider는 비워두어도 무방").
            params["windowType"] = {"pc": "POPUP", "mobile": "REDIRECTION"}
        elif easy_pay_provider:
            params["easyPay"] = easy_pay_params(easy_pay_provider)

        return render(
            request,
            "pretix_portone/checkout.html",
            {"params": params, "messages": _checkout_messages_ctx()},
        )

    def _get_paypal(self, request, payment_id, total_amount, currency):
        params = {
            "uiType": "PAYPAL_SPB",
            "storeId": self.pprov.settings.store_id,
            "channelKey": paypal_channel_key(self.pprov, request.event),
            "paymentId": payment_id,
            "orderName": "{} {}".format(request.event.name, self.order.code)[:100],
            "totalAmount": total_amount,
            "currency": currency,
            # products[] is deliberately omitted: PayPal refuses to render its button at all if
            # sum(products[].amount * products[].quantity) doesn't exactly equal totalAmount, and getting
            # that exactly right against pretix's fee/tax/discount line items is a real failure mode we're
            # not taking on for this pass. Possible future enhancement.
        }
        if self.order.email:
            params["customer"] = {"email": self.order.email}
        stc_fields = paypal_stc_fields(self.order, request.event)
        if stc_fields:
            params["bypass"] = {"paypal_v2": {"additional_data": stc_fields}}

        return render(
            request,
            "pretix_portone/checkout_paypal.html",
            {
                "params": params,
                "messages": _checkout_messages_ctx(),
                "return_url": self._return_url(request),
            },
        )


class ReturnView(PortOneOrderView, View):
    def get(self, request, *args, **kwargs):
        if self.payment.state not in (
            OrderPayment.PAYMENT_STATE_CONFIRMED,
            OrderPayment.PAYMENT_STATE_FAILED,
            OrderPayment.PAYMENT_STATE_CANCELED,
        ):
            payment_id = (
                self.payment.info_data.get("portone_payment_id") or self.payment.full_id
            )
            try:
                client = get_client(self.pprov)
                portone_payment = client.payment.get_payment(payment_id=payment_id)
                verify_and_apply(self.payment, portone_payment, request.event)
            except PortOneError:
                logger.exception("Could not verify PortOne payment %s", payment_id)
                messages.error(
                    request,
                    _(
                        "We could not confirm your payment with PortOne. Please check back in a couple of "
                        "minutes or contact the event organizer."
                    ),
                )
            except LockTimeoutException:
                messages.error(
                    request,
                    _(
                        "We received your payment but were unable to mark your ticket as paid as the server "
                        "was too busy. Please check back in a couple of minutes."
                    ),
                )
            except Quota.QuotaExceededException:
                messages.error(
                    request,
                    _(
                        "We received your payment but were unable to mark your ticket as paid as one of your "
                        "ordered products is sold out. Please contact the event organizer for further steps."
                    ),
                )
        self.order.refresh_from_db()
        return self.redirect_to_order()


@method_decorator(csrf_exempt, "dispatch")
class WebhookView(View):
    def post(self, request, *args, **kwargs):
        pprov = request.event.get_payment_providers(cached=True).get("portone")
        if not pprov or not pprov.settings.webhook_secret:
            return HttpResponse(status=404)

        raw_body = request.body.decode("utf-8")
        try:
            hook = portone_webhook.verify(
                pprov.settings.webhook_secret, raw_body, request.headers
            )
        except portone_webhook.WebhookVerificationError:
            logger.exception("PortOne webhook signature verification failed")
            return HttpResponse(status=400)

        payment_id = getattr(getattr(hook, "data", None), "payment_id", None)
        if not payment_id:
            # Not a transaction webhook we care about (e.g. a billing key event) -- we don't support
            # billing keys/recurring payments yet, so there is nothing to do.
            return HttpResponse(status=200)

        order_code, sep, local_id = payment_id.rpartition("-P-")
        if not sep or not local_id.isdigit():
            logger.warning("PortOne webhook for unrecognized paymentId %s", payment_id)
            return HttpResponse(status=200)

        try:
            payment = OrderPayment.objects.get(
                order__event=request.event,
                order__code=order_code,
                local_id=int(local_id),
                provider="portone",
            )
        except OrderPayment.DoesNotExist:
            logger.warning("PortOne webhook for unknown OrderPayment %s", payment_id)
            return HttpResponse(status=200)

        try:
            client = get_client(payment.payment_provider)
            portone_payment = client.payment.get_payment(payment_id=payment_id)
            verify_and_apply(payment, portone_payment, request.event)
        except PortOneError:
            logger.exception(
                "Could not verify PortOne payment %s from webhook", payment_id
            )
            return HttpResponse(status=502)
        except LockTimeoutException:
            return HttpResponse(status=503)
        except Quota.QuotaExceededException:
            pass

        return HttpResponse(status=200)
