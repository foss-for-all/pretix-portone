from django.urls import include, path
from pretix.multidomain import event_url

from .views import CheckoutView, ReturnView, WebhookView

event_patterns = [
    path(
        "portone/",
        include(
            [
                event_url(
                    r"^webhook/$",
                    WebhookView.as_view(),
                    name="webhook",
                    require_live=False,
                ),
                path(
                    "checkout/<str:order>/<str:hash>/<int:payment>/",
                    CheckoutView.as_view(),
                    name="checkout",
                ),
                path(
                    "return/<str:order>/<str:hash>/<int:payment>/",
                    ReturnView.as_view(),
                    name="return",
                ),
            ]
        ),
    ),
]
