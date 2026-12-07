"""
Payment housekeeping and reconciliation (spec 8, S11 and 11.11 step 5).

    payments_tick()        once a minute from `manage.py dispatch_worker`
    reconcile(day)         `manage.py reconcile_paystack [--date YYYY-MM-DD]`, daily from a Render cron job
    balance_check()        `manage.py paystack_balance_check`, hourly from a Render cron job
"""
import logging
from datetime import datetime, time, timedelta

from django.conf import settings
from django.db.models import Sum
from django.utils import timezone

from .idempotency import purge_old
from .models import Escrow, EscrowStatus, InboundPayment, Payout, PayoutStatus
from .paystack import PaystackError, get_client

log = logging.getLogger(__name__)


def payments_tick() -> dict:
    if get_client() is None:
        return {"purged": purge_old()}
    from .psp import expire_escrow_if_due, process_transfer_result
    expired = 0
    for escrow in Escrow.objects.filter(status=EscrowStatus.AWAITING_PAYMENT, expires_at__lt=timezone.now() - timedelta(minutes=2))[:100]:
        if expire_escrow_if_due(escrow).status != EscrowStatus.AWAITING_PAYMENT:
            expired += 1
    checked = 0
    for payout in Payout.objects.filter(status=PayoutStatus.PROCESSING, updated_at__lt=timezone.now() - timedelta(minutes=10))[:50]:
        try:
            process_transfer_result({"reference": str(payout.id)})
            checked += 1
        except PaystackError:
            log.warning("Couldn't verify payout %s yet", payout.id)
    # Payouts that never reached Paystack (the process stopped between saving and sending): send them now.
    from .psp import send_payout
    for payout in Payout.objects.filter(status=PayoutStatus.PENDING, bank_account__isnull=False,
                                        created_at__lt=timezone.now() - timedelta(minutes=5))[:50]:
        send_payout(payout.id)
    return {"escrows_closed": expired, "payouts_checked": checked, "purged": purge_old()}


def reconcile(day) -> dict:
    """
    Compare one day of Paystack activity with what we posted. Anything that doesn't match is logged as a
    FINANCE ALERT (and emailed to FINANCE_ALERT_EMAILS) for a person to look at.
    """
    from .psp import _alert_finance
    client = get_client()
    if client is None:
        return {"skipped": "Paystack is off"}
    tz = timezone.get_current_timezone()
    start = timezone.make_aware(datetime.combine(day, time.min), tz)
    end = start + timedelta(days=1)
    problems = []

    paystack_charges = {str(t["reference"]): int(t.get("amount") or 0) for t in client.list_transactions(start, end)
                        if t.get("status") == "success"}
    ours = {p.reference: p.amount for p in InboundPayment.objects.filter(paid_at__gte=start, paid_at__lt=end)}
    for ref, amount in paystack_charges.items():
        if ref not in ours and not InboundPayment.objects.filter(reference=ref).exists():
            problems.append(f"Paystack has payment {ref} (₦{amount / 100:,.2f}) that we never posted")
        elif ref in ours and ours[ref] != amount:
            problems.append(f"Payment {ref}: Paystack ₦{amount / 100:,.2f}, ours ₦{ours[ref] / 100:,.2f}")
    for ref in set(ours) - set(paystack_charges):
        problems.append(f"We posted payment {ref} but Paystack doesn't list it as successful that day")

    paystack_transfers = {str(t["reference"]): t for t in client.list_transfers(start, end)}
    for payout in Payout.objects.filter(updated_at__gte=start, updated_at__lt=end, bank_account__isnull=False):
        t = paystack_transfers.get(str(payout.id))
        if payout.status == PayoutStatus.PAID and (not t or t.get("status") != "success"):
            problems.append(f"Payout {payout.id} is marked paid but Paystack says {t.get('status') if t else 'nothing'}")
        if t and t.get("status") == "success" and payout.status != PayoutStatus.PAID:
            problems.append(f"Paystack paid payout {payout.id} but ours is {payout.status}")

    suspense = InboundPayment.objects.filter(status="suspense").aggregate(n=Sum("amount"))["n"] or 0
    if suspense:
        problems.append(f"₦{suspense / 100:,.2f} is waiting in suspense for a Finance decision")
    for p in problems:
        _alert_finance(f"Reconciliation {day}: {p}")
    return {"day": str(day), "charges": len(paystack_charges), "problems": problems}


def balance_check() -> dict:
    """Payouts are paid from the Paystack balance: warn Finance before it runs low (spec P6)."""
    from .psp import _alert_finance
    client = get_client()
    if client is None:
        return {"skipped": "Paystack is off"}
    balance = client.balance()
    owed = Payout.objects.filter(status__in=[PayoutStatus.PENDING, PayoutStatus.PROCESSING]).aggregate(s=Sum("amount"))["s"] or 0
    if balance < settings.PAYSTACK_MIN_BALANCE_ALERT or balance < owed:
        _alert_finance(f"Paystack balance is ₦{balance / 100:,.2f}; payouts waiting ₦{owed / 100:,.2f}. Top up the Paystack balance.")
    return {"balance": balance, "payouts_waiting": owed}
