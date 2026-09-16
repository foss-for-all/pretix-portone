from django.dispatch import receiver
from django.http import HttpRequest, HttpResponse
from django.urls import resolve
from pretix.base.middleware import add_to_response_csp
from pretix.base.signals import register_payment_providers
from pretix.presale.signals import process_response


@receiver(register_payment_providers, dispatch_uid="payment_portone")
def register_payment_provider(sender, **kwargs):
    from .payment import PortOne

    return PortOne


@receiver(signal=process_response, dispatch_uid="payment_portone_middleware_resp")
def signal_process_response(
    sender, request: HttpRequest, response: HttpResponse, **kwargs
):
    # Our checkout view loads PortOne's browser SDK and calls it immediately, so it needs the
    # SDK's script and API origins allowed by CSP. Scoped narrowly to that one view -- unlike some
    # PSPs, we never load PortOne's SDK on pretix's own checkout/order pages.
    #
    # PayPal domains are included unconditionally on this same view rather than branching on payment
    # method, since it's one narrowly-scoped view either way and PortOne's PayPal button (loadPaymentUI)
    # loads PayPal's own JS/iframes on top of the PortOne SDK. Confirmed empirically (headless Chromium,
    # no CSP console violations) which exact domains PayPal's button actually needs.
    url = resolve(request.path_info)
    if url.namespace == "plugins:pretix_portone" and url.url_name == "checkout":
        add_to_response_csp(
            response,
            {
                "script-src": [
                    "https://cdn.portone.io",
                    "https://www.paypal.com",
                    "https://www.paypalobjects.com",
                ],
                "connect-src": [
                    "https://api.portone.io",
                    # PortOne's own checkout flow (including the PayPal integration) fetches client
                    # credentials from this legacy iamport.co-branded endpoint, not api.portone.io --
                    # confirmed by an actual CSP violation in headless Chromium before this was added.
                    "https://checkout-service.prod.iamport.co",
                    "https://www.paypal.com",
                    "https://www.sandbox.paypal.com",
                ],
                "frame-src": [
                    # The domestic PG payment window itself (e.g. Nice Payments' card-entry driver) is
                    # embedded as an iframe from this domain -- confirmed by an actual CSP violation in
                    # Firefox before this was added.
                    "https://checkout-service.prod.iamport.co",
                    "https://www.paypal.com",
                    "https://www.sandbox.paypal.com",
                ],
                "style-src": ["https://www.paypalobjects.com"],
                "img-src": ["https://www.paypalobjects.com"],
            },
        )
    return response
