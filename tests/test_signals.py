import pytest
from django.http import HttpResponse
from types import SimpleNamespace

from pretix_portone.signals import signal_process_response


def _resolved(namespace, url_name):
    return SimpleNamespace(namespace=namespace, url_name=url_name)


@pytest.mark.django_db
def test_csp_relaxed_on_our_checkout_view(monkeypatch):
    monkeypatch.setattr(
        "pretix_portone.signals.resolve",
        lambda path: _resolved("plugins:pretix_portone", "checkout"),
    )
    response = HttpResponse()

    result = signal_process_response(
        sender=None, request=SimpleNamespace(path_info="/x/"), response=response
    )

    csp = result["Content-Security-Policy"]
    assert "https://cdn.portone.io" in csp
    assert "https://api.portone.io" in csp
    # The domestic PG payment window (e.g. Nice Payments' card-entry driver) is embedded as an iframe
    # from this domain -- missed in earlier verification (a headless Chromium pass reported the iframe
    # present in the DOM with no console violation, but the blank screenshot that caused was actually
    # this CSP block, not a headless rendering limitation as first assumed) and only caught when a real
    # user hit the real CSP violation in Firefox trying to complete an actual test payment.
    assert "frame-src" in csp
    assert "https://checkout-service.prod.iamport.co" in csp


@pytest.mark.django_db
@pytest.mark.parametrize(
    "namespace,url_name",
    [
        ("plugins:pretix_portone", "return"),
        ("plugins:pretix_portone", "webhook"),
        ("presale", "event.index"),
    ],
)
def test_csp_untouched_on_other_views(monkeypatch, namespace, url_name):
    monkeypatch.setattr(
        "pretix_portone.signals.resolve",
        lambda path: _resolved(namespace, url_name),
    )
    response = HttpResponse()

    result = signal_process_response(
        sender=None, request=SimpleNamespace(path_info="/x/"), response=response
    )

    assert "Content-Security-Policy" not in result
