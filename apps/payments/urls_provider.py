"""/api/v1/provider/ earnings routes (Driver/Rider apps)."""
from django.urls import path

from . import views

urlpatterns = [
    path("earnings/summary/", views.EarningsSummaryView.as_view(), name="earnings-summary"),
    path("earnings/ledger/", views.LedgerView.as_view(), name="earnings-ledger"),
    path("payouts/", views.PayoutListView.as_view(), name="payouts"),
    path("payouts/instant/", views.InstantPayoutView.as_view(), name="payout-instant"),
    path("incentives/", views.IncentivesView.as_view(), name="incentives"),
    path("balance/", views.ProviderBalanceView.as_view(), name="provider-balance"),
    path("repayment-account/", views.RepaymentAccountView.as_view(), name="provider-repayment-account"),
    path("bank-account/", views.BankAccountStartView.as_view(), name="provider-bank-account"),
    path("bank-account/confirm/", views.BankAccountConfirmView.as_view(), name="provider-bank-account-confirm"),
]
