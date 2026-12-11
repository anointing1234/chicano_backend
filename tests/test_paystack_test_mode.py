"""Paystack test mode (sk_test_ key): what changes, and the flows that must work without waiting for webhooks."""
import os
import subprocess
import sys

import pytest

from apps.payments.models import Escrow, LedgerKind, Payout, PayoutStatus, ProviderLedgerEntry
from apps.payments.paystack import FakePaystackClient

from .test_payments_paystack import _book_transfer, _paystack_confirms

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _paystack(settings):
    settings.PAYMENT_GATEWAY = "fake"
    settings.PAYSTACK_SECRET_KEY = "sk_test_unit"
    settings.PAYSTACK_TRANSFER_APPROVAL_TOKEN = "t"
    FakePaystackClient.charges.clear()
    FakePaystackClient.transfers.clear()
    from django.core.cache import cache
    cache.clear()
    yield


def _settings_with(env: dict) -> dict:
    """Load config.settings in a fresh process with these environment variables."""
    code = ("import os, json, django; os.environ.setdefault('DJANGO_SETTINGS_MODULE','config.settings'); django.setup();"
            "from django.conf import settings as s;"
            "print(json.dumps({'test': s.PAYSTACK_TEST_MODE, 'bank': s.PAYSTACK_DVA_BANK, 'hold': s.PAYOUT_HOLD_HOURS}))")
    base = {k: v for k, v in os.environ.items() if not k.startswith(("PAYSTACK_", "PAYMENT_", "PAYOUT_"))}
    out = subprocess.run([sys.executable, "-c", code], env={**base, **env}, capture_output=True, text=True, check=True)
    import json
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_test_key_switches_on_test_mode_without_extra_settings():
    # A test key alone is enough, even with DEBUG off and no approval token.
    got = _settings_with({"PAYMENT_GATEWAY": "paystack", "PAYSTACK_SECRET_KEY": "sk_test_abc", "DJANGO_DEBUG": "false",
                          "DJANGO_SECRET_KEY": "x" * 50})
    assert got == {"test": True, "bank": "test-bank", "hold": 0}


def test_live_key_keeps_live_rules():
    got = _settings_with({"PAYMENT_GATEWAY": "paystack", "PAYSTACK_SECRET_KEY": "sk_live_abc", "DJANGO_DEBUG": "true",
                          "PAYSTACK_TRANSFER_APPROVAL_TOKEN": "t"})
    assert got == {"test": False, "bank": "titan-paystack", "hold": 48}


def test_capabilities_say_test_mode(demo, client_for, user_by_phone):
    caps = client_for(user_by_phone("+2348030000001")).get("/api/v1/payments/capabilities/").json()
    assert caps["test_mode"] is True and caps["transfer"] is True


def test_trip_starts_when_paid_even_without_webhook(demo, client_for, user_by_phone):
    customer = client_for(user_by_phone("+2348030000001"))
    ride = _book_transfer(customer).json()
    first = customer.get(f"/api/v1/rides/{ride['id']}/escrow/").json()
    assert first["status"] == "awaiting_payment"
    # The customer pays from Paystack's Demo Bank; no webhook arrives (not set up yet).
    escrow = Escrow.objects.get(ride_id=ride["id"])
    _paystack_confirms(escrow.reference, escrow.amount)
    from django.core.cache import cache
    cache.clear()   # skip the 8-second spacing between checks
    after = customer.get(f"/api/v1/rides/{ride['id']}/escrow/").json()
    assert after["status"] == "funded"
    assert customer.get(f"/api/v1/rides/{ride['id']}/").json()["status"] != "awaiting_payment"


def test_escrow_checks_are_spaced_out(demo, client_for, user_by_phone, monkeypatch):
    customer = client_for(user_by_phone("+2348030000001"))
    ride = _book_transfer(customer).json()
    calls = []
    real = FakePaystackClient.verify_transaction
    monkeypatch.setattr(FakePaystackClient, "verify_transaction", lambda self, ref: calls.append(ref) or real(self, ref))
    for _ in range(5):
        customer.get(f"/api/v1/rides/{ride['id']}/escrow/")
    assert len(calls) == 1      # app polls every 4 s; Paystack is asked at most every 8 s


def test_bank_account_code_shown_while_sms_is_off(demo, client_for, user_by_phone, monkeypatch):
    monkeypatch.setenv("OTP_RETURN_CODE_IN_RESPONSE", "true")
    driver = client_for(user_by_phone("+2348050000001"))
    r = driver.post("/api/v1/provider/bank-account/", {"bank_code": "058", "account_number": "0123456789"}, format="json")
    assert r.status_code == 200, r.content
    code = r.json()["debug_code"]
    r = driver.post("/api/v1/provider/bank-account/confirm/", {"challenge_id": r.json()["challenge_id"], "otp": code}, format="json")
    assert r.status_code == 200, r.content


def test_bank_account_code_hidden_when_turned_off(demo, client_for, user_by_phone, monkeypatch, settings):
    monkeypatch.setenv("OTP_RETURN_CODE_IN_RESPONSE", "false")
    settings.OTP_DEBUG_RETURN_CODE = False
    driver = client_for(user_by_phone("+2348050000001"))
    r = driver.post("/api/v1/provider/bank-account/", {"bank_code": "058", "account_number": "0123456789"}, format="json")
    assert "debug_code" not in r.json()


def _add_account_and_earn(driver, user, monkeypatch, settings):
    settings.PAYSTACK_TEST_MODE = True
    monkeypatch.setenv("OTP_RETURN_CODE_IN_RESPONSE", "true")
    monkeypatch.setattr(FakePaystackClient, "resolved_name", "ZENITH TEST ACCOUNT", raising=False)   # never the driver's name
    r = driver.post("/api/v1/provider/bank-account/", {"bank_code": "057", "account_number": "1000000001"}, format="json")
    r = driver.post("/api/v1/provider/bank-account/confirm/", {"challenge_id": r.json()["challenge_id"], "otp": r.json()["debug_code"]},
                    format="json")
    assert r.status_code == 200, r.content
    ProviderLedgerEntry.objects.create(provider=user.provider_profile, kind=LedgerKind.ADJUSTMENT, amount=500_000, note="test earnings")


def test_test_mode_payout_to_test_account(demo, client_for, user_by_phone, monkeypatch, settings, django_capture_on_commit_callbacks):
    user = user_by_phone("+2348050000001")
    driver = client_for(user)
    settings.PAYOUT_HOLD_HOURS = 0
    _add_account_and_earn(driver, user, monkeypatch, settings)
    with django_capture_on_commit_callbacks(execute=True):
        r = driver.post("/api/v1/provider/payouts/instant/", format="json", HTTP_IDEMPOTENCY_KEY="t-1")
    assert r.status_code == 201, r.content
    assert Payout.objects.get(pk=r.json()["id"]).status == PayoutStatus.PAID


def test_transfer_otp_fails_clearly_and_returns_money(demo, client_for, user_by_phone, monkeypatch, settings,
                                                       django_capture_on_commit_callbacks):
    user = user_by_phone("+2348050000001")
    driver = client_for(user)
    settings.PAYOUT_HOLD_HOURS = 0
    _add_account_and_earn(driver, user, monkeypatch, settings)
    monkeypatch.setattr(FakePaystackClient, "initiate_transfer",
                        lambda self, amount, recipient, reference, reason: {"reference": reference, "transfer_code": "TRF_x", "status": "otp"})
    with django_capture_on_commit_callbacks(execute=True):
        r = driver.post("/api/v1/provider/payouts/instant/", format="json", HTTP_IDEMPOTENCY_KEY="t-2")
    payout = Payout.objects.get(pk=r.json()["id"])
    assert payout.status == PayoutStatus.FAILED and "OTP" in payout.failure_reason
    balance = driver.get("/api/v1/provider/balance/").json()
    assert balance["available_amount"] > 0      # the money is back, ready for another try


def test_instant_success_is_recorded_without_webhook(demo, client_for, user_by_phone, monkeypatch, settings,
                                                     django_capture_on_commit_callbacks):
    user = user_by_phone("+2348050000001")
    driver = client_for(user)
    settings.PAYOUT_HOLD_HOURS = 0
    settings.PAYMENT_GATEWAY = "fake"
    _add_account_and_earn(driver, user, monkeypatch, settings)
    monkeypatch.setattr(FakePaystackClient, "name", "paystack")     # behave like the real client: no automatic settle

    def instant(self, amount, recipient, reference, reason):
        FakePaystackClient.transfers[reference] = {"reference": reference, "status": "success", "amount": amount}
        return {"reference": reference, "transfer_code": "TRF_y", "status": "success"}

    monkeypatch.setattr(FakePaystackClient, "initiate_transfer", instant)
    with django_capture_on_commit_callbacks(execute=True):
        r = driver.post("/api/v1/provider/payouts/instant/", format="json", HTTP_IDEMPOTENCY_KEY="t-3")
    assert Payout.objects.get(pk=r.json()["id"]).status == PayoutStatus.PAID


def test_wallet_topup_shows_without_webhook(demo, client_for, user_by_phone, monkeypatch):
    from apps.payments.models import VirtualAccount
    ada = user_by_phone("+2348030000001")
    customer = client_for(ada)
    acct = customer.post("/api/v1/wallet/funding-account/", {"consent": True}, format="json").json()
    assert acct["status"] == "active"
    va = VirtualAccount.objects.get(user=ada, purpose="wallet")
    before = customer.get("/api/v1/wallet/").json()["balance_amount"]
    # The customer sends ₦5,000 from Paystack's Demo Bank; the webhook isn't set up.
    _paystack_confirms("dva_demo_1", 500_000, channel="dedicated_nuban",
                       customer={"customer_code": va.paystack_customer_code, "email": va.paystack_email})
    real = FakePaystackClient.fetch_customer
    monkeypatch.setattr(FakePaystackClient, "fetch_customer", lambda self, email: {
        **real(self, email), "transactions": [{"reference": "dva_demo_1", "status": "success", "amount": 500_000}]})
    from django.core.cache import cache
    cache.clear()
    customer.get("/api/v1/wallet/funding-account/")      # the wallet screen polls this
    customer.get("/api/v1/wallet/funding-account/")      # a second look doesn't credit twice
    cache.clear()
    customer.get("/api/v1/wallet/funding-account/")
    assert customer.get("/api/v1/wallet/").json()["balance_amount"] == before + 500_000


def test_paystack_expiry_time_is_used():
    from datetime import datetime, timezone as tz

    from apps.payments.paystack import PaystackClient
    client = PaystackClient.__new__(PaystackClient)
    client._request = lambda method, path, json=None: {"data": {
        "reference": "r1", "status": "pending_bank_transfer", "account_name": "TEST-MANAGED-ACCOUNT", "account_number": "1260257501",
        "bank": {"slug": "test-bank", "name": "Test Bank", "id": 24}, "account_expires_at": "2026-12-11T12:30:00.000Z"}}
    got = client.charge_bank_transfer(email="a@b.c", amount=10000, reference="r1",
                                      expires_at=datetime(2026, 12, 11, 12, 0, tzinfo=tz.utc), metadata={})
    assert got.bank_name == "Test Bank" and got.account_number == "1260257501"
    assert got.expires_at == datetime(2026, 12, 11, 12, 30, tzinfo=tz.utc)
