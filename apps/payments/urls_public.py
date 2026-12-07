"""/api/v1/payments/ (any signed-in app) and /api/v1/webhooks/ (Paystack)."""
from django.urls import path

from . import views, webhooks

payments_urlpatterns = [
    path("capabilities/", views.CapabilitiesView.as_view(), name="payment-capabilities"),
    path("banks/", views.BanksView.as_view(), name="payment-banks"),
]

webhook_urlpatterns = [
    path("psp/paystack/", webhooks.PaystackWebhookView.as_view(), name="paystack-webhook"),
    path("psp/paystack/approve/<str:token>/", webhooks.PaystackTransferApprovalView.as_view(), name="paystack-transfer-approval"),
]
