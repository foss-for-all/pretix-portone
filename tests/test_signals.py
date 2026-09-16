import pytest
from django.http import HttpResponse
from django.test import RequestFactory
from pretix.multidomain.urlreverse import eventreverse
from pretix.presale.signals import process_response
from types import SimpleNamespace

from pretix_portone.signals import signal_process_response


def _resolved(namespace, url_name):
    return SimpleNamespace(namespace=namespace, url_name=url_name)


@pytest.mark.django_db
def test_csp_relaxed_via_real_signal_dispatch(env):
    # Every other test in this file calls signal_process_response directly and monkeypatches `resolve`,
    # which never proves apps.py actually connects it to pretix's real process_response signal, nor that
    # the real Django URL resolver classifies our checkout URL the way we assume. This test sends the
    # real signal against a real request path instead.
    event, order = env
    payment = order.payments.create(provider="portone", amount=order.total)
    hash_ = order.tagged_secret(f"plugins:pretix_portone:checkout:{payment.pk}")
    path = eventreverse(
        event,
        "plugins:pretix_portone:checkout",
        kwargs={"order": order.code, "payment": payment.pk, "hash": hash_},
    )
    request = RequestFactory().get(path)
    request.path_info = path

    results = process_response.send(
        sender=event, request=request, response=HttpResponse()
    )

    csp_values = [
        resp["Content-Security-Policy"]
        for _, resp in results
        if "Content-Security-Policy" in resp
    ]
    assert csp_values
    assert "https://cdn.portone.io" in csp_values[0]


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
        # Same url_name as our checkout view, but a different plugin's namespace -- "checkout" is a
        # generic enough name that a collision like this is realistic. The namespace check must not be
        # skipped just because url_name matches.
        ("plugins:otherplugin", "checkout"),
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
