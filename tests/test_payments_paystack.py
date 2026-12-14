"""
Paystack money flows (spec section 11), run against the sandbox client (PAYMENT_GATEWAY=fake) and real webhook
signatures. Covers the rules that must never break:

    commission is fixed per service (15/10/20%)     test_commission_is_fixed_per_service
    bank transfer trip: escrow -> dispatch -> trip  test_transfer_trip_end_to_end
    webhook signature, tampering and replays        test_webhook_signature_tamper_and_replay
    money is only posted after re-querying Paystack test_webhook_body_alone_never_posts_money
    wrong amount goes to suspense, not the trip     test_wrong_amount_goes_to_suspense
    unpaid transfer trip expires and is cancelled   test_unpaid_escrow_expires
    cancel after paying: money back to the wallet   test_cancel_after_funding_refunds_wallet
    wallet top-up by transfer (consent first)       test_wallet_funding_account_and_topup
    debt limit blocks going online and accepting    test_debt_limit_blocks_online_and_accept
    paying debt by transfer clears the block        test_debt_repayment_by_transfer
    one payout account: name check + SMS code      test_bank_account_flow_and_payout
    bank details can't be changed via PATCH         test_patch_cannot_change_bank
    idempotency: a retried booking books once       test_idempotent_booking
    journals always balance and can't be edited     test_journal_rules
    transfer approval URL                           test_transfer_approval_url
"""
import hashlib
import hmac
import json
import time
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import OTPCode
from apps.payments import psp
from apps.payments.constants import COMMISSION_PERCENT
from apps.payments.ledger import UnbalancedJournal, account_balance, post_journal
from apps.payments.models import (Escrow, EscrowStatus, InboundPayment, Journal, JournalLine, LedgerAccount, LedgerKind, Payout,
                                  PayoutStatus, ProviderBankAccount, ProviderLedgerEntry, VirtualAccount, WebhookEvent)
from apps.payments.paystack import FakePaystackClient
from apps.payments.services import provider_balance

pytestmark = pytest.mark.django_db

LEKKI = {"lat": "6.447400", "lng": "3.472300"}
VI = {"lat": "6.428100", "lng": "3.421900"}
WHSEC = "whsec_test_secret_for_unit_tests"
SK = "sk_test_unit_tests_only"


@pytest.fixture(autouse=True)
def _paystack(settings):
    settings.PAYMENT_GATEWAY = "fake"
    settings.PAYSTACK_WEBHOOK_SECRET = WHSEC
    settings.PAYSTACK_SECRET_KEY = SK
    settings.PAYSTACK_TRANSFER_APPROVAL_TOKEN = "approve-token-123"
    FakePaystackClient.charges.clear()
    FakePaystackClient.transfers.clear()
    yield


def _signed_post(payload: dict, *, secret=WHSEC, t=None, tamper=False):
    raw = json.dumps(payload).encode()
    t = str(int(t or time.time()))
    sig = hmac.new(secret.encode(), t.encode() + b"." + raw, hashlib.sha512).hexdigest()
    if tamper:
        raw = raw.replace(b'charge.success', b'charge.successX')
    return APIClient().generic("POST", "/api/v1/webhooks/psp/paystack/", raw, content_type="application/json",
                               HTTP_PAYSTACK_SIGNATURE=f"t={t},v1=key1:{sig}")


def _paystack_confirms(reference: str, amount: int, **extra):
    """What GET /transaction/verify/{reference} will say (the sandbox's memory)."""
    FakePaystackClient.charges[reference] = {"reference": reference, "status": "success", "amount": amount, "currency": "NGN", **extra}


def _book_transfer(customer, key="k-book-1"):
    r = customer.post("/api/v1/rides/estimate/", {"service": "car", "pickup": LEKKI, "dropoff": VI}, format="json")
    quote = next(q for q in r.json() if q["ride_type"]["code"] == "car_standard")
    return customer.post("/api/v1/rides/", {"quote_id": quote["quote_id"], "payment_method": "transfer", "pricing_mode": "fixed",
                                            "pickup_address": "14 Admiralty Way", "dropoff_address": "Eko Hotel"},
                         format="json", HTTP_IDEMPOTENCY_KEY=key)


def _journals_balance():
    for j in Journal.objects.all():
        assert sum(j.lines.values_list("amount", flat=True)) == 0, j.kind


# ---------------------------------------------------------------------------------------------------------------
def test_commission_is_fixed_per_service(demo):
    from apps.payments.constants import COMMISSION_PERCENT_BY_SERVICE
    from apps.payments.services import commission_on
    from apps.pricing.models import FareRule
    # changing these needs a code release and a recorded decision
    assert COMMISSION_PERCENT_BY_SERVICE == {"car": 15, "bike": 10, "haul": 20}
    assert COMMISSION_PERCENT == 15
    assert (commission_on(1_000_000, "car"), commission_on(1_000_000, "bike"), commission_on(1_000_000, "haul")) == (150_000, 100_000, 200_000)
    for service, pct in COMMISSION_PERCENT_BY_SERVICE.items():
        rule = FareRule.objects.filter(is_active=True, ride_type__service=service).first()
        assert rule is not None, service
        rule.commission_percent = 40
        rule.save()
        rule.refresh_from_db()
        assert rule.commission_percent == pct
    from apps.dashboard.forms import FareRuleForm
    assert "commission_percent" not in FareRuleForm().fields


def test_capabilities(demo, client_for, user_by_phone):
    caps = client_for(user_by_phone("+2348030000001")).get("/api/v1/payments/capabilities/").json()
    assert caps["transfer"] and caps["wallet_funding"] and caps["bank_account_verification"]
    assert caps["commission_percent"] == 15 and caps["negotiation"] is True and caps["debt_repayment_data"] is False
    assert caps["commission_percent_by_service"] == {"car": 15, "bike": 10, "haul": 20}
    # Drivers/riders get their own service's rate.
    from apps.providers.models import ProviderProfile
    for p in ProviderProfile.objects.all()[:20]:
        got = client_for(p.user).get("/api/v1/payments/capabilities/").json()["commission_percent"]
        assert got == {"car": 15, "bike": 10, "haul": 20}[p.service], p.service


def test_transfer_trip_end_to_end(demo, client_for, user_by_phone):
    ada = user_by_phone("+2348030000001")
    customer = client_for(ada)
    r = _book_transfer(customer)
    assert r.status_code == 201, r.content
    ride = r.json()
    assert ride["status"] == "awaiting_payment" and ride["payment_method"] == "transfer" and ride["escrow_status"] == "awaiting_payment"

    # Nobody is dispatched before the money is in.
    emeka = client_for(user_by_phone("+2348050000001"))
    assert emeka.get("/api/v1/provider/offers/current/").status_code == 204

    esc = customer.get(f"/api/v1/rides/{ride['id']}/escrow/").json()
    assert esc["amount"] == ride["total_amount"] and esc["status"] == "awaiting_payment" and len(esc["account_number"]) == 10

    escrow = Escrow.objects.get(ride_id=ride["id"])
    _paystack_confirms(escrow.reference, escrow.amount, channel="bank_transfer", fees=10_000)
    r = _signed_post({"event": "charge.success", "data": {"reference": escrow.reference, "amount": escrow.amount}})
    assert r.status_code == 200
    escrow.refresh_from_db()
    assert escrow.status == EscrowStatus.FUNDED
    commission = round(ride["gross_amount"] * 15 / 100)
    assert -account_balance(LedgerAccount.PLATFORM_REVENUE) == commission      # booked the moment the money arrived
    assert account_balance(LedgerAccount.PSP_FEES) == 10_000                    # Paystack's fee: Chicano's cost

    # Now dispatch runs: the driver gets it, does the trip; no cash to collect.
    assert customer.get(f"/api/v1/rides/{ride['id']}/").json()["status"] == "searching"
    offer = emeka.get("/api/v1/provider/offers/current/").json()
    assert emeka.post(f"/api/v1/provider/offers/{offer['id']}/accept/").status_code == 200
    for step in ("arrive", "start", "complete"):
        r = emeka.post(f"/api/v1/provider/trips/{ride['id']}/{step}/")
        assert r.status_code == 200, r.content
    trip = r.json()
    assert trip["cash_due_amount"] == 0 and trip["payment_status"] == "paid"
    escrow.refresh_from_db()
    assert escrow.status == EscrowStatus.RELEASED
    assert account_balance(LedgerAccount.ESCROW, ride["id"]) == 0               # escrow fully released
    emeka_p = user_by_phone("+2348050000001").provider_profile
    assert -account_balance(LedgerAccount.PROVIDER_PAYABLE, emeka_p.id) == trip["gross_amount"] - trip["commission_amount"]
    _journals_balance()


def test_webhook_signature_tamper_and_replay(demo, client_for, user_by_phone):
    customer = client_for(user_by_phone("+2348030000001"))
    ride = _book_transfer(customer).json()
    escrow = Escrow.objects.get(ride_id=ride["id"])
    _paystack_confirms(escrow.reference, escrow.amount)
    payload = {"event": "charge.success", "data": {"reference": escrow.reference}}

    assert _signed_post(payload, secret="whsec_wrong").status_code == 401
    assert _signed_post(payload, tamper=True).status_code == 401
    assert _signed_post(payload, t=time.time() - 3600).status_code == 401          # old timestamp: replay refused
    unsigned = APIClient().post("/api/v1/webhooks/psp/paystack/", payload, format="json")
    assert unsigned.status_code == 401
    assert not InboundPayment.objects.exists()

    assert _signed_post(payload).status_code == 200
    assert _signed_post(payload).status_code == 200                                 # same event again: ignored
    assert InboundPayment.objects.filter(reference=escrow.reference).count() == 1
    assert Journal.objects.filter(kind="escrow_funded").count() == 1
    assert WebhookEvent.objects.count() == 1


def test_legacy_signature_accepted(demo, client_for, user_by_phone, settings):
    customer = client_for(user_by_phone("+2348030000001"))
    ride = _book_transfer(customer).json()
    escrow = Escrow.objects.get(ride_id=ride["id"])
    _paystack_confirms(escrow.reference, escrow.amount)
    raw = json.dumps({"event": "charge.success", "data": {"reference": escrow.reference}}).encode()
    sig = hmac.new(SK.encode(), raw, hashlib.sha512).hexdigest()
    r = APIClient().generic("POST", "/api/v1/webhooks/psp/paystack/", raw, content_type="application/json", HTTP_X_PAYSTACK_SIGNATURE=sig)
    assert r.status_code == 200
    escrow.refresh_from_db()
    assert escrow.status == EscrowStatus.FUNDED
    settings.PAYSTACK_ACCEPT_LEGACY_SIGNATURE = False
    r = APIClient().generic("POST", "/api/v1/webhooks/psp/paystack/", raw, content_type="application/json", HTTP_X_PAYSTACK_SIGNATURE=sig)
    assert r.status_code == 401


def test_webhook_body_alone_never_posts_money(demo, client_for, user_by_phone):
    """A correctly signed webhook still isn't enough: Paystack's verify call must also say success."""
    customer = client_for(user_by_phone("+2348030000001"))
    ride = _book_transfer(customer).json()
    escrow = Escrow.objects.get(ride_id=ride["id"])
    # No _paystack_confirms: the sandbox's verify says "failed".
    r = _signed_post({"event": "charge.success", "data": {"reference": escrow.reference, "status": "success", "amount": escrow.amount}})
    assert r.status_code == 500          # Paystack is asked to send it again later; nothing posted
    escrow.refresh_from_db()
    assert escrow.status == EscrowStatus.AWAITING_PAYMENT and not InboundPayment.objects.exists()


def test_wrong_amount_goes_to_suspense(demo, client_for, user_by_phone):
    customer = client_for(user_by_phone("+2348030000001"))
    ride = _book_transfer(customer).json()
    escrow = Escrow.objects.get(ride_id=ride["id"])
    _paystack_confirms(escrow.reference, 100)       # ₦1 instead of the fare
    _signed_post({"event": "charge.success", "data": {"reference": escrow.reference}})
    escrow.refresh_from_db()
    assert escrow.status == EscrowStatus.AWAITING_PAYMENT
    assert InboundPayment.objects.get(reference=escrow.reference).status == "suspense"
    assert -account_balance(LedgerAccount.SUSPENSE) == 100
    assert customer.get(f"/api/v1/rides/{ride['id']}/").json()["status"] == "awaiting_payment"
    _journals_balance()


def test_unpaid_escrow_expires(demo, client_for, user_by_phone):
    customer = client_for(user_by_phone("+2348030000001"))
    ride = _book_transfer(customer).json()
    Escrow.objects.filter(ride_id=ride["id"]).update(expires_at=timezone.now() - timedelta(minutes=5))
    esc = customer.get(f"/api/v1/rides/{ride['id']}/escrow/").json()
    assert esc["status"] == "expired"
    assert customer.get(f"/api/v1/rides/{ride['id']}/").json()["status"] == "cancelled"


def test_rejected_transfer(demo, client_for, user_by_phone):
    customer = client_for(user_by_phone("+2348030000001"))
    ride = _book_transfer(customer).json()
    escrow = Escrow.objects.get(ride_id=ride["id"])
    assert _signed_post({"event": "bank.transfer.rejected", "data": {"reference": escrow.reference}}).status_code == 200
    assert customer.get(f"/api/v1/rides/{ride['id']}/escrow/").json()["status"] == "rejected"


def test_cancel_after_funding_refunds_wallet(demo, client_for, user_by_phone):
    ada = user_by_phone("+2348030000001")
    customer = client_for(ada)
    before = customer.get("/api/v1/wallet/").json()["balance_amount"]
    ride = _book_transfer(customer).json()
    escrow = Escrow.objects.get(ride_id=ride["id"])
    _paystack_confirms(escrow.reference, escrow.amount)
    _signed_post({"event": "charge.success", "data": {"reference": escrow.reference}})
    r = customer.post(f"/api/v1/rides/{ride['id']}/cancel/", {"reason": "Changed my mind"}, format="json")
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    assert customer.get("/api/v1/wallet/").json()["balance_amount"] == before + escrow.amount
    escrow.refresh_from_db()
    assert escrow.status == EscrowStatus.REFUNDED
    assert account_balance(LedgerAccount.PLATFORM_REVENUE) == 0            # no trip, no commission
    _journals_balance()


def test_cancel_before_paying_closes_escrow(demo, client_for, user_by_phone):
    customer = client_for(user_by_phone("+2348030000001"))
    ride = _book_transfer(customer).json()
    assert customer.post(f"/api/v1/rides/{ride['id']}/cancel/", {}, format="json").status_code == 200
    assert Escrow.objects.get(ride_id=ride["id"]).status == EscrowStatus.CANCELLED
    # Money that arrives after the cancellation goes straight to the customer's wallet.
    escrow = Escrow.objects.get(ride_id=ride["id"])
    before = customer.get("/api/v1/wallet/").json()["balance_amount"]
    _paystack_confirms(escrow.reference, escrow.amount)
    _signed_post({"event": "charge.success", "data": {"reference": escrow.reference}})
    assert InboundPayment.objects.get(reference=escrow.reference).status == "matched"
    assert customer.get("/api/v1/wallet/").json()["balance_amount"] == before + escrow.amount
    _journals_balance()


def test_card_is_retired(demo, client_for, user_by_phone):
    customer = client_for(user_by_phone("+2348030000001"))
    r = customer.post("/api/v1/rides/estimate/", {"service": "car", "pickup": LEKKI, "dropoff": VI}, format="json")
    quote = r.json()[0]
    r = customer.post("/api/v1/rides/", {"quote_id": quote["quote_id"], "payment_method": "card", "pickup_address": "A",
                                         "dropoff_address": "B"}, format="json")
    assert r.status_code == 400 and r.json()["error"]["code"] == "method_not_supported"
    assert customer.post("/api/v1/wallet/top-up/", {}, format="json").status_code == 410
    assert customer.post("/api/v1/wallet/payment-methods/", {}, format="json").status_code == 410
    r = customer.post("/api/v1/rides/", {"quote_id": quote["quote_id"], "payment_method": "cash", "pricing_mode": "negotiated",
                                         "pickup_address": "A", "dropoff_address": "B"}, format="json")
    assert r.json()["error"]["code"] == "offer_required"          # Name your price is on now; it needs an offer


def test_transfer_off_without_paystack(demo, client_for, user_by_phone, settings):
    settings.PAYMENT_GATEWAY = "dummy"
    customer = client_for(user_by_phone("+2348030000001"))
    assert customer.get("/api/v1/payments/capabilities/").json()["transfer"] is False
    r = _book_transfer(customer)
    assert r.status_code == 400 and r.json()["error"]["code"] == "transfer_unavailable"


def test_wallet_funding_account_and_topup(demo, client_for, user_by_phone):
    ada = user_by_phone("+2348030000001")
    customer = client_for(ada)
    assert customer.get("/api/v1/wallet/funding-account/").json()["status"] == "none"
    r = customer.post("/api/v1/wallet/funding-account/", {"consent": False}, format="json")
    assert r.status_code == 400 and r.json()["error"]["code"] == "consent_required"
    acct = customer.post("/api/v1/wallet/funding-account/", {"consent": True}, format="json").json()
    assert acct["status"] == "active" and acct["account_number"]
    va = VirtualAccount.objects.get(user=ada, purpose="wallet")

    before = customer.get("/api/v1/wallet/").json()["balance_amount"]
    _paystack_confirms("dva_ref_1", 500_000, channel="dedicated_nuban", fees=5_000,
                       customer={"customer_code": va.paystack_customer_code, "email": va.paystack_email})
    assert _signed_post({"event": "charge.success", "data": {"reference": "dva_ref_1"}}).status_code == 200
    assert customer.get("/api/v1/wallet/").json()["balance_amount"] == before + 500_000
    assert -account_balance(LedgerAccount.CUSTOMER_WALLET, ada.id) == 500_000
    _journals_balance()


def _make_debt(provider, amount):
    ProviderLedgerEntry.objects.create(provider=provider, kind=LedgerKind.COMMISSION, amount=-amount, note="test debt")


def test_debt_limit_blocks_online_and_accept(demo, client_for, user_by_phone, settings):
    emeka_user = user_by_phone("+2348050000001")
    driver = client_for(emeka_user)
    provider = emeka_user.provider_profile
    _make_debt(provider, provider_balance(provider) + settings.PROVIDER_DEBT_LIMIT_AMOUNT + 100)
    bal = driver.get("/api/v1/provider/balance/").json()
    assert bal["debt_amount"] > bal["debt_limit_amount"] and bal["can_go_online"] is False

    r = driver.post("/api/v1/provider/status/", {"is_online": True}, format="json")
    assert r.status_code == 409 and r.json()["error"]["code"] == "debt_limit_reached"

    customer = client_for(user_by_phone("+2348030000001"))
    r = customer.post("/api/v1/rides/estimate/", {"service": "car", "pickup": LEKKI, "dropoff": VI}, format="json")
    quote = next(q for q in r.json() if q["ride_type"]["code"] == "car_standard")
    customer.post("/api/v1/rides/", {"quote_id": quote["quote_id"], "payment_method": "cash", "pickup_address": "A",
                                     "dropoff_address": "B"}, format="json")
    offer = driver.get("/api/v1/provider/offers/current/")
    if offer.status_code == 200:
        r = driver.post(f"/api/v1/provider/offers/{offer.json()['id']}/accept/")
        assert r.status_code == 409 and r.json()["error"]["code"] == "debt_limit_reached"


def test_debt_repayment_by_transfer(demo, client_for, user_by_phone, settings):
    emeka_user = user_by_phone("+2348050000001")
    driver = client_for(emeka_user)
    provider = emeka_user.provider_profile
    _make_debt(provider, provider_balance(provider) + settings.PROVIDER_DEBT_LIMIT_AMOUNT + 100)
    acct = driver.post("/api/v1/provider/repayment-account/", {"consent": True}, format="json").json()
    assert acct["status"] == "active"
    va = VirtualAccount.objects.get(user=emeka_user, purpose="repayment")
    debt = driver.get("/api/v1/provider/balance/").json()["debt_amount"]
    _paystack_confirms("repay_1", debt, channel="dedicated_nuban", customer={"customer_code": va.paystack_customer_code})
    _signed_post({"event": "charge.success", "data": {"reference": "repay_1"}})
    bal = driver.get("/api/v1/provider/balance/").json()
    assert bal["debt_amount"] == 0 and bal["can_go_online"] is True
    assert ProviderLedgerEntry.objects.filter(provider=provider, kind=LedgerKind.DEBT_REPAYMENT, amount=debt).exists()
    assert driver.post("/api/v1/provider/status/", {"is_online": True}, format="json").status_code == 200


def _latest_otp(phone):
    return OTPCode.objects.filter(phone=phone, purpose="bank_account").latest("created_at")


def test_bank_account_flow_and_payout(demo, client_for, user_by_phone, monkeypatch, django_capture_on_commit_callbacks):
    emeka_user = user_by_phone("+2348050000001")
    driver = client_for(emeka_user)
    provider = emeka_user.provider_profile
    banks = driver.get("/api/v1/payments/banks/").json()
    assert any(b["code"] == "058" for b in banks)

    # The bank's name for the account must match the driver's verified name.
    monkeypatch.setattr(FakePaystackClient, "resolved_name", emeka_user.full_name.upper(), raising=False)
    sent = {}
    monkeypatch.setattr("apps.accounts.services._hash_code", lambda phone, code: sent.setdefault("code", code) and f"h:{code}")
    r = driver.post("/api/v1/provider/bank-account/", {"bank_code": "058", "account_number": "0123456789"}, format="json")
    assert r.status_code == 200, r.content
    challenge = r.json()
    assert challenge["resolved_account_name"] == emeka_user.full_name.upper()

    r = driver.post("/api/v1/provider/bank-account/confirm/", {"challenge_id": challenge["challenge_id"], "otp": "000000"}, format="json")
    assert r.status_code == 400 and r.json()["error"]["code"] == "otp_invalid"
    r = driver.post("/api/v1/provider/bank-account/confirm/", {"challenge_id": challenge["challenge_id"], "otp": sent["code"]}, format="json")
    assert r.status_code == 200, r.content
    account = ProviderBankAccount.objects.get(provider=provider, status="active")
    assert account.name_matches and account.paystack_recipient_code and account.cooldown_until is None   # first account: no hold

    # Cash out: the transfer goes through Paystack (the sandbox settles at once) and the journal records it.
    ProviderLedgerEntry.objects.create(provider=provider, kind=LedgerKind.ADJUSTMENT, amount=500_000, note="test earnings")
    with django_capture_on_commit_callbacks(execute=True):      # the transfer is sent after the payout row commits
        r = driver.post("/api/v1/provider/payouts/instant/", format="json", HTTP_IDEMPOTENCY_KEY="cashout-1")
    assert r.status_code == 201, r.content
    payout = Payout.objects.get(pk=r.json()["id"])
    assert payout.status == PayoutStatus.PAID and payout.bank_account_id == account.id
    again = driver.post("/api/v1/provider/payouts/instant/", format="json", HTTP_IDEMPOTENCY_KEY="cashout-1")
    assert again.status_code == 201 and again.json()["id"] == str(payout.id)              # retry: same payout, not a second one
    assert Payout.objects.filter(provider=provider).count() == 1

    # Changing the account: 48 h without payouts, and the old one is retired.
    from django.core.cache import cache
    cache.clear()          # the bank-account endpoints allow 5 tries a minute
    r = driver.post("/api/v1/provider/bank-account/", {"bank_code": "044", "account_number": "1112223334"}, format="json")
    sent.clear()
    r = driver.post("/api/v1/provider/bank-account/", {"bank_code": "044", "account_number": "1112223334"}, format="json")
    r = driver.post("/api/v1/provider/bank-account/confirm/", {"challenge_id": r.json()["challenge_id"], "otp": sent["code"]}, format="json")
    assert r.status_code == 200
    assert ProviderBankAccount.objects.filter(provider=provider, status="active").count() == 1
    new = ProviderBankAccount.objects.get(provider=provider, status="active")
    assert new.bank_code == "044" and new.cooldown_until and new.cooldown_until > timezone.now()
    ProviderLedgerEntry.objects.create(provider=provider, kind=LedgerKind.ADJUSTMENT, amount=500_000, note="more")
    r = driver.post("/api/v1/provider/payouts/instant/", format="json")
    assert r.status_code == 409 and r.json()["error"]["code"] == "payout_on_hold"


def test_bank_account_name_mismatch_holds_payouts(demo, client_for, user_by_phone, monkeypatch):
    emeka_user = user_by_phone("+2348050000001")
    driver = client_for(emeka_user)
    monkeypatch.setattr(FakePaystackClient, "resolved_name", "SOMEBODY ELSE ENTIRELY", raising=False)
    sent = {}
    monkeypatch.setattr("apps.accounts.services._hash_code", lambda phone, code: sent.setdefault("code", code) and f"h:{code}")
    r = driver.post("/api/v1/provider/bank-account/", {"bank_code": "058", "account_number": "0123456789"}, format="json")
    driver.post("/api/v1/provider/bank-account/confirm/", {"challenge_id": r.json()["challenge_id"], "otp": sent["code"]}, format="json")
    ProviderLedgerEntry.objects.create(provider=emeka_user.provider_profile, kind=LedgerKind.ADJUSTMENT, amount=500_000, note="x")
    r = driver.post("/api/v1/provider/payouts/instant/", format="json")
    assert r.status_code == 409 and r.json()["error"]["code"] in ("bank_account_under_review", "payout_on_hold")


def test_same_account_cant_serve_two_drivers(demo, client_for, user_by_phone, monkeypatch):
    sent = {}
    monkeypatch.setattr("apps.accounts.services._hash_code", lambda phone, code: sent.setdefault(phone, code) and f"h:{code}")
    a = user_by_phone("+2348050000001")
    da = client_for(a)
    r = da.post("/api/v1/provider/bank-account/", {"bank_code": "058", "account_number": "5556667778"}, format="json")
    da.post("/api/v1/provider/bank-account/confirm/", {"challenge_id": r.json()["challenge_id"], "otp": sent[a.phone]}, format="json")
    db = client_for(user_by_phone("+2348050000002"))
    r = db.post("/api/v1/provider/bank-account/", {"bank_code": "058", "account_number": "5556667778"}, format="json")
    assert r.status_code == 409 and r.json()["error"]["code"] == "bank_account_in_use"


def test_patch_cannot_change_bank(demo, client_for, user_by_phone, settings):
    driver = client_for(user_by_phone("+2348050000001"))
    r = driver.patch("/api/v1/provider/me/", {"bank_account_number": "9999999999"}, format="json")
    assert r.status_code == 400 and r.json()["error"]["code"] == "bank_change_requires_verification"
    settings.PAYMENT_GATEWAY = "dummy"
    r = driver.patch("/api/v1/provider/me/", {"bank_name": "X", "bank_account_number": "9999999999", "bank_account_name": "X Y"}, format="json")
    assert r.status_code == 409 and r.json()["error"]["code"] == "bank_change_via_support"   # seed driver already has one
    assert user_by_phone("+2348050000001").provider_profile.bank_account_number == "0123456789"


def test_idempotent_booking(demo, client_for, user_by_phone):
    customer = client_for(user_by_phone("+2348030000001"))
    first = _book_transfer(customer, key="same-key")
    r = customer.post("/api/v1/rides/estimate/", {"service": "car", "pickup": LEKKI, "dropoff": VI}, format="json")
    quote = r.json()[0]
    second = customer.post("/api/v1/rides/", {"quote_id": quote["quote_id"], "payment_method": "transfer", "pickup_address": "A",
                                              "dropoff_address": "B"}, format="json", HTTP_IDEMPOTENCY_KEY="same-key")
    assert second.status_code == 201 and second.json()["id"] == first.json()["id"]
    reused = customer.post("/api/v1/wallet/funding-account/", {"consent": True}, format="json", HTTP_IDEMPOTENCY_KEY="same-key")
    assert reused.status_code == 422 and reused.json()["error"]["code"] == "idempotency_key_reused"


def test_journal_rules(db):
    with pytest.raises(UnbalancedJournal):
        post_journal("bad", key="bad-1", lines=[(LedgerAccount.PSP_CLEARING, "", 100), (LedgerAccount.ESCROW, "x", -99)])
    j = post_journal("ok", key="ok-1", lines=[(LedgerAccount.PSP_CLEARING, "", 100), (LedgerAccount.ESCROW, "x", -100)])
    assert post_journal("ok", key="ok-1", lines=[(LedgerAccount.PSP_CLEARING, "", 100), (LedgerAccount.ESCROW, "x", -100)]).pk == j.pk
    assert Journal.objects.count() == 1
    line = JournalLine.objects.first()
    line.amount = 5
    with pytest.raises(ValueError):
        line.save()
    with pytest.raises(ValueError):
        j.delete()


def test_ledger_entries_are_append_only(demo, user_by_phone):
    provider = user_by_phone("+2348050000001").provider_profile
    entry = ProviderLedgerEntry.objects.create(provider=provider, kind=LedgerKind.ADJUSTMENT, amount=1, note="x")
    entry.amount = 1_000_000
    with pytest.raises(ValueError):
        entry.save()
    with pytest.raises(ValueError):
        entry.delete()


def test_transfer_approval_url(demo, client_for, user_by_phone, monkeypatch):
    c = APIClient()
    assert c.post("/api/v1/webhooks/psp/paystack/approve/wrong-token/", {}, format="json").status_code == 404
    r = c.post("/api/v1/webhooks/psp/paystack/approve/approve-token-123/", {"reference": "not-ours", "amount": 100}, format="json")
    assert r.status_code == 400

    provider = user_by_phone("+2348050000001").provider_profile
    account = ProviderBankAccount.objects.create(provider=provider, bank_code="058", bank_name="GTBank", account_number="0123456789",
                                                 account_name="EMEKA", name_matches=True, status="active", paystack_recipient_code="RCP_x")
    payout = Payout.objects.create(provider=provider, amount=250_000, method="instant", status=PayoutStatus.PROCESSING,
                                   bank_name="GTBank", bank_account_number="0123456789", bank_account_name="EMEKA", bank_account=account)
    ok = c.post("/api/v1/webhooks/psp/paystack/approve/approve-token-123/",
                {"reference": str(payout.id), "amount": 250_000, "recipient": {"recipient_code": "RCP_x"}}, format="json")
    assert ok.status_code == 200
    wrong_amount = c.post("/api/v1/webhooks/psp/paystack/approve/approve-token-123/",
                          {"reference": str(payout.id), "amount": 999_999, "recipient": {"recipient_code": "RCP_x"}}, format="json")
    assert wrong_amount.status_code == 400


def test_transfer_failed_returns_money(demo, user_by_phone):
    provider = user_by_phone("+2348050000001").provider_profile
    account = ProviderBankAccount.objects.create(provider=provider, bank_code="058", bank_name="GTBank", account_number="0123456789",
                                                 account_name="EMEKA", name_matches=True, status="active", paystack_recipient_code="RCP_x")
    ProviderLedgerEntry.objects.create(provider=provider, kind=LedgerKind.ADJUSTMENT, amount=300_000, note="x")
    before = provider_balance(provider)
    payout = Payout.objects.create(provider=provider, amount=250_000, method="instant", status=PayoutStatus.PROCESSING,
                                   bank_name="GTBank", bank_account_number="0123456789", bank_account_name="EMEKA", bank_account=account)
    ProviderLedgerEntry.objects.create(provider=provider, payout=payout, kind=LedgerKind.PAYOUT, amount=-250_000)
    FakePaystackClient.transfers[str(payout.id)] = {"reference": str(payout.id), "status": "failed", "amount": 250_000}
    assert _signed_post({"event": "transfer.failed", "data": {"reference": str(payout.id)}}).status_code == 200
    payout.refresh_from_db()
    assert payout.status == PayoutStatus.FAILED and provider_balance(provider) == before


def test_reconcile_runs(demo):
    from datetime import date

    from apps.payments.jobs import balance_check, reconcile
    assert "problems" in reconcile(date.today())
    assert balance_check()["balance"] > 0


def test_psp_name_match():
    assert psp.names_match("Emeka Okafor", "OKAFOR EMEKA JOHN")
    assert not psp.names_match("Emeka Okafor", "TUNDE BAKARE")
    assert not psp.names_match("Emeka", "EMEKA OKAFOR")       # one name isn't enough



def test_wrong_otp_attempts_are_counted(demo, client_for, user_by_phone, monkeypatch):
    emeka_user = user_by_phone("+2348050000001")
    driver = client_for(emeka_user)
    r = driver.post("/api/v1/provider/bank-account/", {"bank_code": "058", "account_number": "0123456789"}, format="json")
    for _ in range(2):
        driver.post("/api/v1/provider/bank-account/confirm/", {"challenge_id": r.json()["challenge_id"], "otp": "000001"}, format="json")
    assert _latest_otp(emeka_user.phone).attempts == 2


def test_cors_allows_idempotency_key(client, settings):
    """Expo Web (a browser) must be allowed to send Idempotency-Key, or bookings fail with a CORS error."""
    origin = settings.CORS_ALLOWED_ORIGINS[0]
    r = client.options("/api/v1/rides/", HTTP_ORIGIN=origin, HTTP_ACCESS_CONTROL_REQUEST_METHOD="POST",
                       HTTP_ACCESS_CONTROL_REQUEST_HEADERS="authorization,content-type,idempotency-key")
    assert "idempotency-key" in r.headers.get("Access-Control-Allow-Headers", "").lower()
