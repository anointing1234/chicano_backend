"""
Paystack money flows (spec section 11). Views and webhooks call these; nothing else talks to Paystack.

    capabilities()                       what the apps may switch on (GET /payments/capabilities/)
    banks()                              Paystack's bank list, cached 24 h
    virtual_account(...)                 wallet top-up / repayment account numbers (DVA, consent first)
    create_escrow(ride) / escrow_for()   one-time 'Pay with Transfer' account for a transfer trip
    release_escrow_on_completion(ride)   trip done: provider share + commission settle in the journal
    refund_escrow_to_wallet(ride)        trip cancelled after the money arrived: back to the customer's wallet
    start_bank_account / confirm_bank_account   the ONE payout account (bank name check + SMS code + 48 h hold)
    send_payout(payout_id)               Paystack transfer for a Payout row
    handle_event(event, data)            webhook events, after the signature check and with a re-query

Every amount the apps see is computed here, from the ride or the ledger. The apps never send a price to pay.
"""
from __future__ import annotations

import logging
import re
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from apps.core.exceptions import ApiError, Conflict

from .constants import COMMISSION_PERCENT_BY_SERVICE, NEGOTIATION_MAX_PERCENT, commission_percent_for, NEGOTIATION_MIN_PERCENT
from .ledger import post_journal
from .models import (BankAccountStatus, Escrow, EscrowStatus, InboundPayment, LedgerAccount, LedgerKind, Payment, Payout, PayoutStatus,
                     ProviderBankAccount, ProviderLedgerEntry, VirtualAccount, VirtualAccountPurpose, VirtualAccountStatus,
                     WalletTxKind)
from .paystack import PaystackError, get_client, paystack_enabled

log = logging.getLogger(__name__)
A = LedgerAccount

BANKS_CACHE_KEY = "paystack:banks:v1"


def _client():
    client = get_client()
    if client is None:
        raise ApiError("payments_unavailable", "This payment option isn't available yet.", status_code=400)
    return client


def _provider_unavailable(exc: PaystackError):
    return ApiError("payment_provider_unavailable", "Our payment partner isn't responding. Please try again in a minute.",
                    status_code=502, details={"reason": exc.message})


# =========================================================================== capabilities
def debt_limit() -> int:
    return settings.PROVIDER_DEBT_LIMIT_AMOUNT


def capabilities(service: str | None = None) -> dict:
    """`service` = the signed-in driver/rider's service, so `commission_percent` is their own rate."""
    on = paystack_enabled()
    return {
        "provider": "paystack" if on else None,
        "transfer": on,
        "negotiation": settings.NEGOTIATION_ENABLED,   # Name your price (apps/rides/negotiation.py)
        "wallet_funding": on,
        "commission_percent": commission_percent_for(service),
        "commission_percent_by_service": dict(COMMISSION_PERCENT_BY_SERVICE),
        "negotiation_min_percent": NEGOTIATION_MIN_PERCENT,
        "negotiation_max_percent": NEGOTIATION_MAX_PERCENT,
        "provider_balance": True,
        "bank_account_verification": on,
        "debt_repayment_transfer": on,
        "debt_repayment_data": False,              # paying commission with mobile data: later phase, needs a telecom partner
        "debt_limit_amount": debt_limit(),
        # Paystack test key: the apps say so, and how to pay (Paystack's Demo Bank app), so nobody sends real money.
        "test_mode": on and (settings.PAYMENT_GATEWAY == "fake" or settings.PAYSTACK_TEST_MODE),
    }


# =========================================================================== banks
def banks() -> list[dict]:
    rows = cache.get(BANKS_CACHE_KEY)
    if rows is None:
        try:
            rows = _client().list_banks()
        except PaystackError as exc:
            raise _provider_unavailable(exc) from exc
        rows = sorted(({"code": b["code"], "name": b["name"]} for b in rows), key=lambda b: b["name"].lower())
        cache.set(BANKS_CACHE_KEY, rows, 24 * 3600)
    return rows


def bank_name_for(code: str) -> str | None:
    return next((b["name"] for b in banks() if b["code"] == code), None)


# =========================================================================== people's own account numbers (DVA)
def _paystack_email(user, purpose: str) -> str:
    # Paystack needs an email per customer. People sign in by phone, and the same person may be both a customer
    # (wallet) and a driver (repayment), each with their own Paystack customer: so the address is generated.
    return f"u{user.id.hex}.{purpose[0]}@{settings.PAYSTACK_CUSTOMER_EMAIL_DOMAIN}"


def virtual_account_payload(va: VirtualAccount | None) -> dict:
    if not va:
        return {"status": "none", "bank_name": None, "account_number": None, "account_name": None}
    active = va.status == VirtualAccountStatus.ACTIVE
    return {"status": va.status, "bank_name": va.bank_name if active else None,
            "account_number": va.account_number if active else None, "account_name": va.account_name if active else None}


VA_PAYMENT_CHECK_SECONDS = 15


def get_virtual_account(user, purpose: str) -> VirtualAccount | None:
    va = VirtualAccount.objects.filter(user=user, purpose=purpose).first()
    if va and va.status == VirtualAccountStatus.PENDING and va.updated_at < timezone.now() - timedelta(seconds=20):
        _refresh_pending_account(va)      # in case the assign webhook was missed
    elif va and va.status == VirtualAccountStatus.ACTIVE:
        check_virtual_account_payments(va)
    return va


def check_virtual_account_payments(va: VirtualAccount) -> int:
    """
    While someone has the wallet / repay screen open, ask Paystack (at most every 15 s per account) for payments
    into their account, so a top-up shows up even if the webhook is late or not set up yet.
    Each payment is confirmed with GET /transaction/verify and posted once (process_charge is idempotent).
    """
    if not va.paystack_email or not cache.add(f"va-check:{va.pk}", 1, VA_PAYMENT_CHECK_SECONDS):
        return 0
    try:
        customer = _client().fetch_customer(va.paystack_email)
    except (PaystackError, ApiError):
        return 0
    posted = 0
    for tx in customer.get("transactions") or []:
        reference = str(tx.get("reference") or "")
        if tx.get("status") != "success" or not reference or InboundPayment.objects.filter(reference=reference).exists():
            continue
        try:
            verified = _client().verify_transaction(reference)
            if verified.get("status") == "success":
                with transaction.atomic():
                    process_charge(verified)
                posted += 1
        except Exception:
            log.exception("virtual account check: %s failed", reference)
    return posted


def _refresh_pending_account(va: VirtualAccount) -> None:
    try:
        customer = _client().fetch_customer(va.paystack_email)
    except (PaystackError, ApiError):
        return
    accounts = customer.get("dedicated_accounts") or ([customer["dedicated_account"]] if customer.get("dedicated_account") else [])
    if accounts:
        _activate_virtual_account(va, accounts[0])
    else:
        VirtualAccount.objects.filter(pk=va.pk).update(updated_at=timezone.now())


def _activate_virtual_account(va: VirtualAccount, account: dict) -> None:
    va.status = VirtualAccountStatus.ACTIVE
    va.bank_name = ((account.get("bank") or {}).get("name") or account.get("bank_name") or "")[:80]
    va.account_number = str(account.get("account_number") or "")[:20]
    va.account_name = (account.get("account_name") or "")[:160]
    va.failure_reason = ""
    va.save()


@transaction.atomic
def create_virtual_account(user, purpose: str, consent: bool) -> VirtualAccount:
    """Only after the person tapped 'Get my account number' (consent): Paystack uses their name and phone number."""
    if not consent:
        raise ApiError("consent_required", "Agree to create your account number first.", details={"consent": ["Must be true."]})
    va = VirtualAccount.objects.select_for_update().filter(user=user, purpose=purpose).first()
    if va and va.status in (VirtualAccountStatus.ACTIVE, VirtualAccountStatus.PENDING):
        return va
    client = _client()
    if not (user.first_name and user.last_name):
        raise ApiError("name_required", "Add your first and last name to your profile first.", status_code=400)
    email = _paystack_email(user, purpose)
    try:
        client.assign_dedicated_account(email=email, first_name=user.first_name, last_name=user.last_name, phone=user.phone,
                                        preferred_bank=settings.PAYSTACK_DVA_BANK)
        customer = client.fetch_customer(email)
    except PaystackError as exc:
        raise _provider_unavailable(exc) from exc
    fields = {"status": VirtualAccountStatus.PENDING, "paystack_customer_code": customer.get("customer_code", ""),
              "paystack_email": email, "consented_at": timezone.now(), "failure_reason": ""}
    if va:
        for k, v in fields.items():
            setattr(va, k, v)
        va.save()
    else:
        va = VirtualAccount.objects.create(user=user, purpose=purpose, **fields)
    if client.name == "fake":   # the sandbox assigns at once
        digits = re.sub(r"\D", "", customer.get("customer_code", ""))[-8:].rjust(8, "0")
        _activate_virtual_account(va, {"bank": {"name": "Test Bank (Paystack sandbox)"}, "account_number": "88" + digits,
                                       "account_name": f"Chicano/{user.full_name}"})
    return va


# =========================================================================== escrow (transfer trips)
def escrow_payload(escrow: Escrow) -> dict:
    return {"status": escrow.status, "amount": escrow.amount, "bank_name": escrow.bank_name, "account_number": escrow.account_number,
            "account_name": escrow.account_name, "expires_at": escrow.expires_at}


def create_escrow(ride) -> Escrow:
    """Called inside the booking transaction. If Paystack fails, the booking fails (nothing half-made)."""
    client = _client()
    attempt = Escrow.objects.filter(ride=ride).count() + 1
    reference = f"esc_{ride.id.hex}_{attempt}"
    expires_at = timezone.now() + timedelta(minutes=settings.PAYSTACK_ESCROW_MINUTES)
    try:
        acct = client.charge_bank_transfer(email=_paystack_email(ride.customer, "wallet"), amount=ride.total_amount,
                                           reference=reference, expires_at=expires_at,
                                           metadata={"ride_id": str(ride.id), "purpose": "escrow"})
    except PaystackError as exc:
        raise _provider_unavailable(exc) from exc
    return Escrow.objects.create(ride=ride, reference=reference, amount=ride.total_amount, bank_name=acct.bank_name,
                                 account_number=acct.account_number, account_name=acct.account_name, expires_at=expires_at)


def current_escrow(ride) -> Escrow | None:
    return ride.escrows.order_by("-created_at").first()


ESCROW_CHECK_SECONDS = 8


def check_escrow_now(escrow: Escrow) -> Escrow:
    """
    While the customer's app waits on the 'Pay by transfer' screen, ask Paystack directly (at most every
    8 seconds per trip) whether the money has arrived. The trip then starts within seconds of paying even if
    the webhook is late or not set up yet. The webhook path stays the main one; both are idempotent.
    """
    if escrow.status != EscrowStatus.AWAITING_PAYMENT:
        return escrow
    if not cache.add(f"escrow-check:{escrow.pk}", 1, ESCROW_CHECK_SECONDS):
        return escrow
    try:
        verified = _client().verify_transaction(escrow.reference)
    except (PaystackError, ApiError):
        return escrow
    if verified.get("status") == "success":
        try:
            process_charge(verified)
        except Exception:
            log.exception("escrow check: processing %s failed", escrow.reference)
        escrow.refresh_from_db()
    return escrow


def expire_escrow_if_due(escrow: Escrow, grace_seconds: int = 120) -> Escrow:
    """
    After the account expires (plus a short grace for slow bank webhooks): ask Paystack once more, then either
    fund it (money did arrive) or cancel the ride. Safe to call from GET /rides/{id}/escrow/ and from the cron job.
    """
    if escrow.status != EscrowStatus.AWAITING_PAYMENT or timezone.now() < escrow.expires_at + timedelta(seconds=grace_seconds):
        return escrow
    try:
        verified = _client().verify_transaction(escrow.reference)
    except (PaystackError, ApiError):
        return escrow            # can't tell: try again on the next poll / cron run
    if verified.get("status") == "success":
        process_charge(verified)
        escrow.refresh_from_db()
        return escrow
    with transaction.atomic():
        escrow = Escrow.objects.select_for_update().get(pk=escrow.pk)
        if escrow.status != EscrowStatus.AWAITING_PAYMENT:
            return escrow
        escrow.status, escrow.closed_at = EscrowStatus.EXPIRED, timezone.now()
        escrow.save(update_fields=["status", "closed_at", "updated_at"])
        from apps.rides.services import cancel_unpaid_transfer_ride
        cancel_unpaid_transfer_ride(escrow.ride, "Bank transfer not received in time")
    return escrow


def _escrow_lines_on_funding(escrow: Escrow, fees: int) -> list:
    ride_id = str(escrow.ride_id)
    commission = min(_commission(escrow.ride), escrow.amount)
    lines = [(A.PSP_CLEARING, "", escrow.amount), (A.ESCROW, ride_id, -escrow.amount),
             # Chicano's commission is booked the moment the money arrives (rule R4)
             (A.ESCROW, ride_id, commission), (A.PLATFORM_REVENUE, ride_id, -commission)]
    if fees:
        lines += [(A.PSP_FEES, "", fees), (A.PSP_CLEARING, "", -fees)]   # Paystack's fee is Chicano's cost, never the driver's
    return lines


def _commission(ride) -> int:
    from .services import commission_on
    return commission_on(ride.gross_amount, ride.service)


def release_escrow_on_completion(ride) -> None:
    """Trip completed: the provider's share becomes theirs (the promo discount, if any, is paid by Chicano)."""
    escrow = Escrow.objects.select_for_update().filter(ride=ride, status=EscrowStatus.FUNDED).first()
    if not escrow:
        return
    booked = min(_commission(ride), escrow.amount)
    remaining = escrow.amount - booked
    provider_share = ride.gross_amount - ride.commission_amount
    promo_cost = provider_share - remaining      # platform funds the discount (and any commission rounding)
    lines = [(A.ESCROW, str(ride.id), remaining), (A.PROVIDER_PAYABLE, str(ride.provider_id), -provider_share)]
    if promo_cost:
        lines.append((A.PLATFORM_REVENUE, str(ride.id), promo_cost))
    post_journal("escrow_released", key=f"escrow_released:{escrow.reference}", ride=ride, reference=escrow.reference, lines=lines)
    escrow.status, escrow.closed_at = EscrowStatus.RELEASED, timezone.now()
    escrow.save(update_fields=["status", "closed_at", "updated_at"])


def refund_escrow_to_wallet(ride, reason: str = "") -> int:
    """Trip cancelled after the money arrived: the whole amount goes to the customer's wallet (commission reversed)."""
    from .services import wallet_post
    escrow = Escrow.objects.select_for_update().filter(ride=ride).order_by("-created_at").first()
    if not escrow:
        return 0
    if escrow.status == EscrowStatus.AWAITING_PAYMENT:
        escrow.status, escrow.closed_at = EscrowStatus.CANCELLED, timezone.now()
        escrow.save(update_fields=["status", "closed_at", "updated_at"])
        return 0
    if escrow.status != EscrowStatus.FUNDED:
        return 0
    commission = min(_commission(ride), escrow.amount)
    post_journal("escrow_refunded", key=f"escrow_refunded:{escrow.reference}", ride=ride, reference=escrow.reference, lines=[
        (A.PLATFORM_REVENUE, str(ride.id), commission), (A.ESCROW, str(ride.id), -commission),   # no trip, no commission
        (A.ESCROW, str(ride.id), escrow.amount), (A.CUSTOMER_WALLET, str(ride.customer_id), -escrow.amount)])
    wallet_post(ride.customer, WalletTxKind.REFUND, escrow.amount, ride=ride, reference=escrow.reference,
                note=reason or "Trip cancelled: your transfer is back in your wallet")
    escrow.status, escrow.closed_at = EscrowStatus.REFUNDED, timezone.now()
    escrow.save(update_fields=["status", "closed_at", "updated_at"])
    return escrow.amount


# =========================================================================== incoming money (webhook, after re-query)
def _naira_ok(verified: dict) -> bool:
    return verified.get("status") == "success" and (verified.get("currency") or "NGN") == "NGN"


@transaction.atomic
def process_charge(verified: dict) -> str:
    """
    A charge Paystack has confirmed (data from GET /transaction/verify, never from the webhook body alone).
    Posts exactly once per Paystack reference.
    """
    reference = str(verified.get("reference") or "")
    amount = int(verified.get("amount") or 0)
    fees = int(verified.get("fees") or 0)
    if not reference or not _naira_ok(verified) or amount <= 0:
        return "ignored: not a successful NGN charge"
    if InboundPayment.objects.filter(reference=reference).exists():
        return "duplicate: already posted"
    channel = str(verified.get("channel") or (verified.get("authorization") or {}).get("channel") or "")
    paid_at = timezone.now()

    escrow = Escrow.objects.select_for_update().filter(reference=reference).select_related("ride").first()
    if escrow:
        return _fund_escrow(escrow, verified, amount, fees, channel, paid_at)

    customer = verified.get("customer") or {}
    va = VirtualAccount.objects.select_for_update().filter(paystack_customer_code=customer.get("customer_code") or "~").first()
    if va is None and customer.get("email"):
        va = VirtualAccount.objects.select_for_update().filter(paystack_email=customer["email"]).first()
    if va:
        return _credit_virtual_account(va, reference, amount, fees, channel, paid_at)

    _suspense(reference, amount, fees, channel, paid_at, "Unknown reference or customer")
    return "suspense: unmatched"


def _suspense(reference, amount, fees, channel, paid_at, note, escrow=None, va=None):
    InboundPayment.objects.create(reference=reference, channel=channel or "unknown", amount=amount, fees=fees, paid_at=paid_at,
                                  escrow=escrow, virtual_account=va, status="suspense", note=note[:255])
    lines = [(A.PSP_CLEARING, "", amount), (A.SUSPENSE, reference, -amount)]
    if fees:
        lines += [(A.PSP_FEES, "", fees), (A.PSP_CLEARING, "", -fees)]
    post_journal("suspense", key=f"charge:{reference}", reference=reference, lines=lines, memo=note)
    log.warning("Paystack payment %s to suspense: %s", reference, note)
    _alert_finance(f"Payment {reference} (₦{amount / 100:,.2f}) needs a decision: {note}")


def _fund_escrow(escrow: Escrow, verified, amount, fees, channel, paid_at) -> str:
    from apps.rides.models import RideStatus
    ride = escrow.ride
    if escrow.status in (EscrowStatus.CANCELLED, EscrowStatus.EXPIRED) and amount == escrow.amount:
        # The customer paid after the trip was cancelled or the account expired: it's their money, so it goes
        # straight to their Chicano wallet (they can use it or ask support to send it to their bank).
        return _late_payment_to_wallet(escrow, amount, fees, channel, paid_at)
    if escrow.status != EscrowStatus.AWAITING_PAYMENT:
        _suspense(escrow.reference, amount, fees, channel, paid_at, f"Payment for a {escrow.status} escrow: refund through support",
                  escrow=escrow)
        return "suspense: escrow not open"
    if amount != escrow.amount:
        _suspense(escrow.reference, amount, fees, channel, paid_at, f"Wrong amount: expected {escrow.amount}, got {amount}", escrow=escrow)
        return "suspense: wrong amount"
    InboundPayment.objects.create(reference=escrow.reference, channel=channel or "bank_transfer", amount=amount, fees=fees,
                                  paid_at=paid_at, escrow=escrow, status="matched")
    post_journal("escrow_funded", key=f"charge:{escrow.reference}", ride=ride, reference=escrow.reference,
                 lines=_escrow_lines_on_funding(escrow, fees))
    Payment.objects.create(user=ride.customer, ride=ride, purpose="ride", method="transfer", amount=amount, status="succeeded",
                           gateway_reference=escrow.reference)      # shows in Super Admin › Payments
    escrow.status, escrow.funded_at = EscrowStatus.FUNDED, paid_at
    escrow.save(update_fields=["status", "funded_at", "updated_at"])
    if ride.status == RideStatus.AWAITING_PAYMENT:
        from apps.rides.services import start_after_payment
        start_after_payment(ride)
    else:
        # The ride was cancelled meanwhile (customer or expiry): give the money back straight away.
        refund_escrow_to_wallet(ride, "Your transfer arrived after the trip was cancelled. It's in your wallet.")
    return "escrow funded"


def _late_payment_to_wallet(escrow: Escrow, amount, fees, channel, paid_at) -> str:
    from .services import wallet_post
    ride = escrow.ride
    InboundPayment.objects.create(reference=escrow.reference, channel=channel or "bank_transfer", amount=amount, fees=fees,
                                  paid_at=paid_at, escrow=escrow, status="matched", note="Late payment: credited to the wallet")
    fee_lines = [(A.PSP_FEES, "", fees), (A.PSP_CLEARING, "", -fees)] if fees else []
    post_journal("escrow_late_to_wallet", key=f"charge:{escrow.reference}", ride=ride, reference=escrow.reference,
                 lines=[(A.PSP_CLEARING, "", amount), (A.CUSTOMER_WALLET, str(ride.customer_id), -amount)] + fee_lines)
    wallet_post(ride.customer, WalletTxKind.REFUND, amount, ride=ride, reference=escrow.reference,
                note="Your transfer arrived after the trip was cancelled. It's in your wallet.")
    escrow.status, escrow.closed_at = EscrowStatus.REFUNDED, timezone.now()
    escrow.save(update_fields=["status", "closed_at", "updated_at"])
    _notify(ride.customer, "Transfer added to your wallet", f"₦{amount / 100:,.2f} arrived after your trip was cancelled. It's in your Chicano wallet.")
    return "late payment credited to wallet"


def _credit_virtual_account(va: VirtualAccount, reference, amount, fees, channel, paid_at) -> str:
    from .services import wallet_post
    InboundPayment.objects.create(reference=reference, channel=channel or "dedicated_nuban", amount=amount, fees=fees,
                                  paid_at=paid_at, virtual_account=va, status="matched")
    fee_lines = [(A.PSP_FEES, "", fees), (A.PSP_CLEARING, "", -fees)] if fees else []
    if va.purpose == VirtualAccountPurpose.WALLET:
        post_journal("wallet_topup", key=f"charge:{reference}", reference=reference,
                     lines=[(A.PSP_CLEARING, "", amount), (A.CUSTOMER_WALLET, str(va.user_id), -amount)] + fee_lines)
        wallet_post(va.user, WalletTxKind.TOPUP, amount, reference=reference, note="Bank transfer to your Chicano account")
        Payment.objects.create(user=va.user, purpose="topup", method="transfer", amount=amount, status="succeeded", gateway_reference=reference)
        _notify(va.user, "Wallet topped up", f"₦{amount / 100:,.2f} added to your Chicano wallet.")
        return "wallet credited"
    provider = getattr(va.user, "provider_profile", None)
    if not provider:
        _suspense(f"{reference}:noprovider", 0, 0, channel, paid_at, "Repayment account without a driver profile")
        return "suspense: no provider"
    post_journal("debt_repayment", key=f"charge:{reference}", reference=reference,
                 lines=[(A.PSP_CLEARING, "", amount), (A.PROVIDER_PAYABLE, str(provider.id), -amount)] + fee_lines)
    ProviderLedgerEntry.objects.create(provider=provider, kind=LedgerKind.DEBT_REPAYMENT, amount=amount,
                                       note=f"Bank transfer {reference}")
    _notify(va.user, "Payment received", f"₦{amount / 100:,.2f} received. Thank you.")
    return "debt repayment posted"


@transaction.atomic
def process_transfer_rejected(data: dict) -> str:
    reference = str(data.get("reference") or "")
    escrow = Escrow.objects.select_for_update().filter(reference=reference).first()
    if not escrow or escrow.status != EscrowStatus.AWAITING_PAYMENT:
        return "ignored"
    escrow.status = EscrowStatus.REJECTED
    escrow.save(update_fields=["status", "updated_at"])
    _notify(escrow.ride.customer, "Transfer turned away",
            "Your bank transfer didn't match this trip (usually a different amount). Your bank will return it.")
    return "escrow rejected"


@transaction.atomic
def process_dva_assignment(data: dict, ok: bool) -> str:
    customer = data.get("customer") or {}
    va = (VirtualAccount.objects.select_for_update().filter(paystack_customer_code=customer.get("customer_code") or "~").first()
          or VirtualAccount.objects.select_for_update().filter(paystack_email=customer.get("email") or "~").first())
    if not va:
        return "ignored: unknown customer"
    if ok:
        _activate_virtual_account(va, data.get("dedicated_account") or {})
        return "virtual account active"
    va.status, va.failure_reason = VirtualAccountStatus.FAILED, str(data.get("reason") or data.get("message") or "Paystack couldn't create it")[:255]
    va.save(update_fields=["status", "failure_reason", "updated_at"])
    return "virtual account failed"


# =========================================================================== the one payout account
def _name_tokens(name: str) -> set[str]:
    return {t for t in re.split(r"[^a-z]+", name.lower()) if len(t) > 1}


def names_match(profile_name: str, bank_name: str) -> bool:
    """At least two parts of the person's verified name appear in the bank's name (order and middle names ignored)."""
    mine, theirs = _name_tokens(profile_name), _name_tokens(bank_name)
    return len(mine) >= 2 and len(mine & theirs) >= 2


def _mask_phone(phone: str) -> str:
    return f"{phone[:4]} •••• {phone[-4:]}" if len(phone) > 8 else "your phone"


@transaction.atomic
def start_bank_account(provider, bank_code: str, account_number: str) -> dict:
    from apps.accounts.models import OtpPurpose
    from apps.accounts.services import issue_otp
    if not re.fullmatch(r"\d{10}", account_number or ""):
        raise ApiError("validation_error", "Account numbers have 10 digits.", details={"account_number": ["Enter 10 digits."]})
    bank_name = bank_name_for(bank_code)
    if not bank_name:
        raise ApiError("validation_error", "Choose your bank from the list.", details={"bank_code": ["Unknown bank."]})
    if ProviderBankAccount.objects.filter(status=BankAccountStatus.ACTIVE, bank_code=bank_code, account_number=account_number).exclude(provider=provider).exists():
        raise Conflict("bank_account_in_use", "This account is already used by another driver or rider. Contact support.")
    try:
        resolved = _client().resolve_account(account_number, bank_code)
    except PaystackError as exc:
        if exc.status_code and exc.status_code < 500:
            raise ApiError("account_not_found", "Your bank couldn't find this account. Check the number and bank.",
                           details={"account_number": ["Not found at this bank."]}) from exc
        raise _provider_unavailable(exc) from exc
    ProviderBankAccount.objects.filter(provider=provider, status=BankAccountStatus.PENDING).update(status=BankAccountStatus.ABANDONED)
    account = ProviderBankAccount.objects.create(provider=provider, bank_code=bank_code, bank_name=bank_name, account_number=account_number,
                                                 account_name=resolved[:160], name_matches=names_match(provider.user.full_name, resolved))
    otp, code = issue_otp(provider.user.phone, OtpPurpose.BANK_ACCOUNT)
    from apps.accounts.services import codes_shown_on_screen
    result = {"challenge_id": str(account.id), "resolved_account_name": resolved, "otp_sent_to": _mask_phone(provider.user.phone),
              "expires_at": otp.expires_at}
    if codes_shown_on_screen():
        result["debug_code"] = code
    return result


def confirm_bank_account(provider, challenge_id, otp_code: str):
    from apps.accounts.models import OtpPurpose
    from apps.accounts.services import verify_otp
    account = ProviderBankAccount.objects.filter(pk=challenge_id, provider=provider).first()
    if not account or account.status != BankAccountStatus.PENDING:
        raise Conflict("challenge_expired", "Start again: enter your bank and account number.")
    # Checked outside any transaction, so wrong guesses are counted even though the request fails (5 tries per code).
    verify_otp(provider.user.phone, otp_code, OtpPurpose.BANK_ACCOUNT)
    try:
        recipient = _client().create_transfer_recipient(account.account_name, account.account_number, account.bank_code)
    except PaystackError as exc:
        raise _provider_unavailable(exc) from exc
    return _activate_bank_account(provider, account.pk, recipient)


@transaction.atomic
def _activate_bank_account(provider, account_id, recipient: str):
    from apps.accounts.services import send_sms
    from apps.providers.models import ProviderProfile
    provider = ProviderProfile.objects.select_for_update().get(pk=provider.pk)
    account = ProviderBankAccount.objects.select_for_update().get(pk=account_id)
    if account.status != BankAccountStatus.PENDING:
        raise Conflict("challenge_expired", "Start again: enter your bank and account number.")
    previous = ProviderBankAccount.objects.filter(provider=provider, status=BankAccountStatus.ACTIVE)
    had_previous = previous.exists()
    previous.update(status=BankAccountStatus.RETIRED)
    now = timezone.now()
    account.status, account.activated_at, account.paystack_recipient_code = BankAccountStatus.ACTIVE, now, recipient
    # 48 h without payouts after any change, so a stolen phone can't quietly redirect earnings.
    account.cooldown_until = now + timedelta(hours=settings.PAYOUT_HOLD_HOURS) if had_previous or not account.name_matches else None
    account.save()
    provider.bank_name, provider.bank_account_number, provider.bank_account_name = account.bank_name, account.account_number, account.account_name
    provider.save(update_fields=["bank_name", "bank_account_number", "bank_account_name", "updated_at"])
    message = (f"Your Chicano payout account is now {account.bank_name} {account.masked_number}. "
               "Not you? Call 0916 800 8005 now.")
    transaction.on_commit(lambda: _sms_quietly(send_sms, provider.user.phone, message))
    _notify(provider.user, "Payout account changed", message)
    return provider


def _sms_quietly(send_sms, phone, message):
    try:
        send_sms(phone, message)
    except Exception:   # the change is done; the push notification still went out
        log.exception("bank change SMS failed")


def active_bank_account(provider) -> ProviderBankAccount | None:
    return ProviderBankAccount.objects.filter(provider=provider, status=BankAccountStatus.ACTIVE).first()


def payout_blocker(provider) -> ApiError | None:
    """Why a payout can't go to the bank now (Paystack mode), or None."""
    account = active_bank_account(provider)
    if not account or not account.paystack_recipient_code:
        return Conflict("bank_details_missing", "Add your payout account before cashing out.")
    # Test mode: Paystack's test accounts belong to made-up names, so the name check would block every test payout.
    if not account.name_matches and not settings.PAYSTACK_TEST_MODE:
        return Conflict("bank_account_under_review", "The name on your bank account doesn't match your profile. Our team is checking it.")
    if account.cooldown_until and account.cooldown_until > timezone.now():
        return Conflict("payout_on_hold", f"Payouts are paused for {settings.PAYOUT_HOLD_HOURS} hours after a payout account change.",
                        details={"until": account.cooldown_until.isoformat()})
    return None


# =========================================================================== payouts
def send_payout(payout_id) -> None:
    """Send one Payout through Paystack. Called after the payout's transaction commits."""
    client = get_client()
    if client is None:
        return
    with transaction.atomic():
        payout = Payout.objects.select_for_update().select_related("bank_account").get(pk=payout_id)
        if payout.status != PayoutStatus.PENDING or not payout.bank_account:
            return
        payout.status = PayoutStatus.PROCESSING
        payout.reference = str(payout.id)
        payout.save(update_fields=["status", "reference", "updated_at"])
    try:
        data = client.initiate_transfer(payout.amount, payout.bank_account.paystack_recipient_code, str(payout.id), "Chicano payout")
    except PaystackError as exc:
        if exc.timed_out:
            return   # unknown: the reconciliation job verifies it; the same reference can't pay twice
        from .services import mark_payout
        mark_payout(Payout.objects.get(pk=payout_id), PayoutStatus.FAILED, None, f"Paystack refused the transfer: {exc.message}")
        return
    Payout.objects.filter(pk=payout_id).update(paystack_transfer_code=str(data.get("transfer_code") or "")[:40])
    status = str(data.get("status") or "")
    if status == "otp":
        # "Confirm transfers with OTP" is on in the Paystack dashboard: the backend can't type that code.
        from .services import mark_payout
        reason = "Paystack needs a transfer OTP. Turn it off: Paystack Dashboard > Settings > Preferences > Transfers."
        mark_payout(Payout.objects.get(pk=payout_id), PayoutStatus.FAILED, None, reason)
        _alert_finance(f"Payout {payout_id} blocked: {reason}")
        return
    if client.name == "fake":       # the sandbox has no webhook: settle at once
        process_transfer_result({"reference": str(payout_id), "status": "success"}, client=client)
    elif status in ("success", "failed", "reversed"):
        # Settled straight away (common in test mode): record it now, the webhook will be a duplicate.
        try:
            process_transfer_result({"reference": str(payout_id), "status": status}, client=client)
        except PaystackError:
            pass   # the webhook or the reconciliation job will finish it


@transaction.atomic
def process_transfer_result(data: dict, client=None) -> str:
    """transfer.success / transfer.failed / transfer.reversed, confirmed with GET /transfer/verify."""
    from .services import mark_payout
    reference = str(data.get("reference") or "")
    payout = Payout.objects.select_for_update().filter(pk=reference).first() if _is_uuid(reference) else None
    if not payout:
        return "ignored: unknown payout"
    try:
        verified = (client or _client()).verify_transfer(reference)
    except PaystackError:
        raise                     # webhook returns 500: Paystack retries later
    status = verified.get("status")
    if status == "success" and int(verified.get("amount") or 0) == payout.amount:
        if payout.status == PayoutStatus.PAID:
            return "duplicate"
        post_journal("payout_paid", key=f"payout_paid:{payout.id}", reference=reference, lines=[
            (A.PROVIDER_PAYABLE, str(payout.provider_id), payout.amount + payout.fee_amount),
            (A.PSP_CLEARING, "", -payout.amount),
            *([(A.PLATFORM_REVENUE, "", -payout.fee_amount)] if payout.fee_amount else [])])
        payout.status, payout.paid_at = PayoutStatus.PAID, timezone.now()
        payout.save(update_fields=["status", "paid_at", "updated_at"])
        _notify(payout.provider.user, "Payout sent", f"₦{payout.amount / 100:,.2f} is on its way to your bank.")
        return "payout paid"
    if status in ("failed", "reversed", "abandoned", "rejected"):
        reason = f"Transfer {status} by the bank"
        if payout.status == PayoutStatus.PAID:
            # Reversed after it was paid: return the money to their balance and undo the journal.
            post_journal("payout_reversed", key=f"payout_reversed:{payout.id}", reference=reference, lines=[
                (A.PROVIDER_PAYABLE, str(payout.provider_id), -(payout.amount + payout.fee_amount)),
                (A.PSP_CLEARING, "", payout.amount),
                *([(A.PLATFORM_REVENUE, "", payout.fee_amount)] if payout.fee_amount else [])])
            ProviderLedgerEntry.objects.create(provider=payout.provider, payout=payout, kind=LedgerKind.PAYOUT_REVERSAL,
                                               amount=payout.amount + payout.fee_amount, note=reason)
            payout.status, payout.failure_reason = PayoutStatus.FAILED, reason
            payout.save(update_fields=["status", "failure_reason", "updated_at"])
        elif payout.status != PayoutStatus.FAILED:
            mark_payout(payout, PayoutStatus.FAILED, None, reason)
        _notify(payout.provider.user, "Payout didn't go through", "The money is back in your Chicano balance. Check your payout account.")
        return "payout failed"
    return f"waiting: transfer {status}"


def _is_uuid(value: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}", value or "", re.I))


def approve_transfer(data: dict) -> bool:
    """Paystack's transfer approval URL: approve only transfers this backend created itself (spec 11.6)."""
    reference = str(data.get("reference") or "")
    payout = Payout.objects.filter(pk=reference).select_related("bank_account").first() if _is_uuid(reference) else None
    if not payout or payout.status != PayoutStatus.PROCESSING or not payout.bank_account:
        return False
    recipient = data.get("recipient")
    recipient_code = recipient.get("recipient_code") if isinstance(recipient, dict) else recipient
    return int(data.get("amount") or 0) == payout.amount and recipient_code == payout.bank_account.paystack_recipient_code


# =========================================================================== webhook dispatcher
def handle_event(event: str, data: dict) -> str:
    client = get_client()
    if client is None:
        return "ignored: Paystack is off"
    if event == "charge.success":
        reference = str(data.get("reference") or "")
        verified = client.verify_transaction(reference)              # never trust the webhook body for money
        if verified.get("status") != "success":
            # Paystack said success but its own record doesn't (yet): answer 500 so Paystack sends it again later.
            raise PaystackError(f"charge {reference} not confirmed yet ({verified.get('status')})")
        return process_charge(verified)
    if event == "bank.transfer.rejected":
        return process_transfer_rejected(data)
    if event == "dedicatedaccount.assign.success":
        return process_dva_assignment(data, ok=True)
    if event == "dedicatedaccount.assign.failed":
        return process_dva_assignment(data, ok=False)
    if event in ("transfer.success", "transfer.failed", "transfer.reversed"):
        return process_transfer_result(data, client=client)
    return "ignored"


# =========================================================================== provider balance
def provider_money(provider) -> dict:
    from apps.rides.models import PROVIDER_BUSY_STATUSES

    from .services import provider_balance
    balance = provider_balance(provider)
    debt = max(0, -balance)
    pending = 0
    for escrow in Escrow.objects.filter(status=EscrowStatus.FUNDED, ride__provider=provider, ride__status__in=PROVIDER_BUSY_STATUSES).select_related("ride"):
        pending += escrow.ride.gross_amount - _commission(escrow.ride)
    return {"available_amount": max(0, balance), "pending_amount": pending, "debt_amount": debt,
            "debt_limit_amount": debt_limit(), "can_go_online": debt <= debt_limit()}


def check_debt_limit(provider) -> None:
    from .services import provider_balance
    debt = max(0, -provider_balance(provider))
    if debt > debt_limit():
        raise Conflict("debt_limit_reached", f"You owe ₦{debt / 100:,.0f} in commission. Pay it to keep taking trips.",
                       details={"debt_amount": debt, "debt_limit_amount": debt_limit()})


# =========================================================================== helpers
def _notify(user, title, body):
    from apps.support.services import notify
    transaction.on_commit(lambda: _notify_quietly(notify, user, title, body))


def _notify_quietly(notify, user, title, body):
    try:
        notify(user, title, body, data={"type": "payment"})
    except Exception:
        log.exception("payment notification failed")


def _alert_finance(message: str) -> None:
    log.error("FINANCE ALERT: %s", message)
    if settings.FINANCE_ALERT_EMAILS:
        from django.core.mail import send_mail
        try:
            send_mail("Chicano payments alert", message, None, settings.FINANCE_ALERT_EMAILS, fail_silently=True)
        except Exception:
            log.exception("finance alert email failed")
