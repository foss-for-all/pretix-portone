import logging
from collections import OrderedDict
from decimal import ROUND_HALF_UP, Decimal
from django import forms
from django.http import HttpRequest
from django.template.loader import get_template
from django.utils.translation import gettext_lazy as _
from portone_server_sdk.errors import PortOneError
from portone_server_sdk.payment import (
    FailedPaymentCancellation,
    SucceededPaymentCancellation,
)
from pretix.base.models import Order, OrderPayment, OrderRefund
from pretix.base.payment import BasePaymentProvider, PaymentException
from pretix.multidomain.urlreverse import eventreverse_absolute

from .utils import (
    PAYPAL,
    get_client,
    krw_to_usd_minor_units,
    method_choices,
    parse_method,
    paypal_configured,
)

logger = logging.getLogger(__name__)


class SecretInput(forms.TextInput):
    """
    A text input that never echoes a previously stored secret back to the browser. Only shows a short
    placeholder hint of the current value; leaving the field empty on save keeps the existing secret.
    """

    def __init__(self, current_value, attrs=None):
        self.current_value = current_value
        attrs = dict(attrs or {})
        attrs.setdefault("autocomplete", "new-password")
        if current_value:
            # Content-independent on purpose -- must never leak any part of the real secret into the
            # rendered HTML (e.g. via view-source).
            attrs.setdefault("placeholder", str(_("(unchanged)")))
        super().__init__(attrs)

    def get_context(self, name, value, attrs):
        return super().get_context(name, None, attrs)


class PortOne(BasePaymentProvider):
    identifier = "portone"
    verbose_name = _("PortOne")

    @property
    def public_name(self):
        if paypal_configured(self):
            return _("Card / Easy Pay (Kakao Pay, Naver Pay, Toss Pay) / PayPal")
        return _("Card / Easy Pay (Kakao Pay, Naver Pay, Toss Pay)")

    @property
    def test_mode_message(self):
        return _(
            "PortOne is operating in test mode. Payments are made against PortOne's test channel and no money "
            "will actually be transferred."
        )

    @property
    def settings_form_fields(self):
        fields = [
            (
                "store_id",
                forms.CharField(
                    label=_("Store ID"),
                    help_text=_(
                        "The storeId of your PortOne store, as shown in the PortOne console."
                    ),
                    required=True,
                ),
            ),
            (
                "live_channel_key",
                forms.CharField(
                    label=_("Live channel key"),
                    help_text=_(
                        "Channel key of the live channel to use for real payments."
                    ),
                    required=False,
                ),
            ),
            (
                "test_channel_key",
                forms.CharField(
                    label=_("Test channel key"),
                    help_text=_(
                        "Channel key of the test channel to use while the event is in test mode."
                    ),
                    required=False,
                ),
            ),
            (
                "api_secret",
                forms.CharField(
                    label=_("API secret"),
                    help_text=_("The V2 API secret of your PortOne store."),
                    widget=SecretInput(self.settings.api_secret or ""),
                    required=not bool(self.settings.api_secret),
                ),
            ),
            (
                "webhook_secret",
                forms.CharField(
                    label=_("Webhook secret"),
                    help_text=_(
                        "The signing secret of the webhook endpoint you registered in the PortOne console for this "
                        "store. Required to accept asynchronous payment confirmations."
                    ),
                    widget=SecretInput(self.settings.webhook_secret or ""),
                    required=not bool(self.settings.webhook_secret),
                ),
            ),
            (
                "paypal_live_channel_key",
                forms.CharField(
                    label=_("PayPal live channel key"),
                    help_text=_(
                        "Channel key of a separate PayPal channel in your PortOne store, for real PayPal "
                        "payments. PayPal needs its own channel/contract -- it is not covered by your "
                        "domestic PG's live channel key above. Leave both PayPal fields blank to not offer "
                        "PayPal at all."
                    ),
                    required=False,
                ),
            ),
            (
                "paypal_test_channel_key",
                forms.CharField(
                    label=_("PayPal test channel key"),
                    help_text=_(
                        "Channel key of a separate PayPal test channel in your PortOne store."
                    ),
                    required=False,
                ),
            ),
            (
                "paypal_krw_usd_rate",
                forms.DecimalField(
                    label=_("KRW to USD rate"),
                    help_text=_(
                        "How many Korean won equal 1 US dollar. PayPal does not settle in KRW, so PayPal "
                        "payments are converted to USD using this rate before being sent to PortOne. "
                        "PortOne/PayPal do not convert currency for you -- update this periodically "
                        "yourself. Required if either PayPal channel key above is set."
                    ),
                    required=False,
                    min_value=Decimal("0.01"),
                ),
            ),
            (
                "naverpay_live_channel_key",
                forms.CharField(
                    label=_("Naver Pay (direct) live channel key"),
                    help_text=_(
                        "Optional: channel key of a separate, direct Naver Pay channel in your PortOne "
                        "store (PG: Naver Pay, not your domestic PG). Naver Pay also works without this, "
                        "routed through your domestic PG's channel above -- but there, its own login step "
                        "opens a nested popup that browsers may block. A direct channel opens a single "
                        "top-level popup instead, which is not subject to that block. Leave both Naver Pay "
                        "fields blank to keep routing it through your domestic PG."
                    ),
                    required=False,
                ),
            ),
            (
                "naverpay_test_channel_key",
                forms.CharField(
                    label=_("Naver Pay (direct) test channel key"),
                    help_text=_(
                        "Channel key of a separate, direct Naver Pay test channel in your PortOne store."
                    ),
                    required=False,
                ),
            ),
        ]
        return OrderedDict(fields + list(super().settings_form_fields.items()))

    def settings_form_clean(self, cleaned_data):
        cleaned_data = super().settings_form_clean(cleaned_data)
        # SecretInput never echoes the stored secret to the browser, so an empty submission means
        # "keep the current value", not "clear it".
        if not cleaned_data.get("payment_portone_api_secret"):
            cleaned_data["payment_portone_api_secret"] = self.settings.api_secret
        if not cleaned_data.get("payment_portone_webhook_secret"):
            cleaned_data["payment_portone_webhook_secret"] = (
                self.settings.webhook_secret
            )
        if not cleaned_data.get(
            "payment_portone_live_channel_key"
        ) and not cleaned_data.get("payment_portone_test_channel_key"):
            raise forms.ValidationError(
                _(
                    "Please configure at least one of the live channel key or the test channel key."
                )
            )
        paypal_channel_configured = cleaned_data.get(
            "payment_portone_paypal_live_channel_key"
        ) or cleaned_data.get("payment_portone_paypal_test_channel_key")
        if paypal_channel_configured and not cleaned_data.get(
            "payment_portone_paypal_krw_usd_rate"
        ):
            raise forms.ValidationError(
                _("Please set a KRW to USD rate -- it is required to offer PayPal.")
            )
        return cleaned_data

    @property
    def payment_form_fields(self):
        choices = method_choices(self)
        return OrderedDict(
            [
                (
                    "method",
                    forms.ChoiceField(
                        label=_("Payment method"),
                        choices=choices,
                        widget=forms.RadioSelect,
                        initial=choices[0][0],
                    ),
                ),
            ]
        )

    def payment_is_valid_session(self, request: HttpRequest) -> bool:
        return bool(request.session.get("payment_portone_method"))

    def checkout_confirm_render(
        self, request, order: Order = None, info_data: dict = None
    ) -> str:
        method = request.session.get("payment_portone_method")
        pay_method, easy_pay_provider = parse_method(method)
        template = get_template("pretix_portone/checkout_payment_confirm.html")
        ctx = {
            "pay_method": pay_method,
            "easy_pay_provider": easy_pay_provider,
            "is_paypal": method == PAYPAL,
            "method_label": dict(method_choices(self)).get(method),
        }
        return template.render(ctx)

    def execute_payment(self, request: HttpRequest, payment: OrderPayment) -> str:
        method = request.session.get("payment_portone_method")
        if not method:
            raise PaymentException(_("Please select a payment method."))

        if method == PAYPAL:
            rate = self.settings.paypal_krw_usd_rate
            if not rate:
                # Settings validation requires this together with a PayPal channel key, so this should
                # only happen if the organizer removed the rate after a customer already reached checkout.
                raise PaymentException(
                    _(
                        "PayPal is not correctly configured for this event. Please contact the event "
                        "organizer."
                    )
                )
            expected_amount = krw_to_usd_minor_units(payment.amount, Decimal(rate))
            expected_currency = "USD"
        else:
            expected_amount = int(payment.amount)
            expected_currency = self.event.currency

        payment.info_data = {
            **payment.info_data,
            "method": method,
            "portone_payment_id": payment.full_id,
            "expected_amount": expected_amount,
            "expected_currency": expected_currency,
        }
        payment.save(update_fields=["info"])

        return eventreverse_absolute(
            self.event,
            "plugins:pretix_portone:checkout",
            kwargs={
                "order": payment.order.code,
                "payment": payment.pk,
                "hash": payment.order.tagged_secret(
                    f"plugins:pretix_portone:checkout:{payment.pk}"
                ),
            },
        )

    def payment_refund_supported(self, payment: OrderPayment) -> bool:
        return True

    def payment_partial_refund_supported(self, payment: OrderPayment) -> bool:
        return True

    def execute_refund(self, refund: OrderRefund):
        payment_id = (
            refund.payment.info_data.get("portone_payment_id") or refund.payment.full_id
        )
        client = get_client(self)
        full_refund = refund.amount == refund.payment.amount

        cancel_amount = None
        if not full_refund:
            # The PortOne-side charge may be in a different currency/amount than pretix's own KRW
            # bookkeeping (e.g. PayPal payments are charged in USD, converted at checkout time). Scale
            # proportionally from the amount we actually told PortOne we charged, rather than
            # re-converting refund.amount with today's exchange rate, which could have moved since the
            # original payment and would refund the wrong amount.
            expected_amount = refund.payment.info_data.get("expected_amount")
            if expected_amount is None:
                cancel_amount = int(refund.amount)
            else:
                # ROUND_HALF_UP, matching krw_to_usd_minor_units()'s policy for the forward conversion --
                # plain round() on a Decimal uses the ambient decimal context, which defaults to
                # ROUND_HALF_EVEN and would round a value sitting exactly on a half-cent boundary down,
                # not up, silently under-refunding by a cent.
                cancel_amount = int(
                    (
                        Decimal(expected_amount)
                        * (refund.amount / refund.payment.amount)
                    ).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
                )

        try:
            resp = client.payment.cancel_payment(
                payment_id=payment_id,
                amount=cancel_amount,
                reason=str(_("Refund via pretix")),
                requester="ADMIN",
            )
        except PortOneError as e:
            logger.exception("PortOne refund failed for %s", payment_id)
            raise PaymentException(
                _(
                    "We had trouble communicating with PortOne. Please try again and get in touch with us if "
                    "this problem persists."
                )
            ) from e

        cancellation = resp.cancellation
        refund.info_data = {
            "cancellationId": getattr(cancellation, "id", None),
            "status": type(cancellation).__name__,
        }
        refund.save(update_fields=["info"])

        if isinstance(cancellation, SucceededPaymentCancellation):
            refund.done()
        elif isinstance(cancellation, FailedPaymentCancellation):
            raise PaymentException(
                _(
                    "PortOne reported an error while cancelling the payment: {reason}"
                ).format(reason=getattr(cancellation, "reason", ""))
            )
        # RequestedPaymentCancellation: cancellation was accepted but is not final yet (e.g. still being
        # processed asynchronously by the PG). We leave the refund in "created" state; a later
        # Transaction.Cancelled/PartialCancelled webhook for this same payment ID (see
        # _record_external_cancellations in views.py) will not advance this particular refund past
        # "created" once the PG confirms it, since its cancellationId is already known -- it only creates
        # new OrderRefunds for cancellations pretix doesn't know about yet. A known limitation.

    def matching_id(self, payment: OrderPayment):
        return payment.info_data.get("portone_payment_id") or payment.info_data.get(
            "transactionId"
        )

    def refund_matching_id(self, refund: OrderRefund):
        return refund.info_data.get("cancellationId")

    def api_payment_details(self, payment: OrderPayment):
        return {
            "payment_id": payment.info_data.get("portone_payment_id"),
            "method": payment.info_data.get("method"),
            "pg_tx_id": payment.info_data.get("pgTxId"),
        }

    def api_refund_details(self, refund: OrderRefund):
        return {
            "cancellation_id": refund.info_data.get("cancellationId"),
        }
