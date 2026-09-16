import pytest
from datetime import timedelta
from decimal import Decimal
from django.test import RequestFactory
from django.utils.timezone import now
from django_scopes import scope
from pretix.base.models import Event, Order, Organizer


@pytest.fixture
def env():
    o = Organizer.objects.create(name="Dummy", slug="dummy")
    with scope(organizer=o):
        event = Event.objects.create(
            organizer=o,
            name="Dummy",
            slug="dummy",
            date_from=now(),
            live=True,
            currency="KRW",
        )
        event.enable_plugin("pretix_portone")
        event.save()
        event.settings.set("payment_portone_store_id", "store_test")
        event.settings.set("payment_portone_test_channel_key", "channel-key-test")
        event.settings.set("payment_portone_live_channel_key", "channel-key-live")
        event.settings.set("payment_portone_api_secret", "secret_test")
        event.settings.set("payment_portone_webhook_secret", "whsec_test")
        order = Order.objects.create(
            code="FOOBAR",
            event=event,
            email="dummy@dummy.test",
            status=Order.STATUS_PENDING,
            datetime=now(),
            expires=now() + timedelta(days=10),
            total=Decimal("10000"),
            sales_channel=o.sales_channels.get(identifier="web"),
        )
        yield event, order


@pytest.fixture(autouse=True)
def no_messages(monkeypatch):
    # pretix's message framework needs request/session machinery we don't set up in these unit tests
    monkeypatch.setattr(
        "django.contrib.messages.api.add_message", lambda *args, **kwargs: None
    )


@pytest.fixture
def factory():
    return RequestFactory()
