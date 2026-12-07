"""
The ONE function that writes the platform journal. Nothing else creates Journal or JournalLine rows.

    post_journal("escrow_funded", key=f"escrow_funded:{reference}", ride=ride, reference=reference, lines=[
        (LedgerAccount.PSP_CLEARING, "", +785_000),
        (LedgerAccount.ESCROW, ride_id, -785_000),
    ])

* Lines must add up to exactly zero (double entry) and every amount is an integer (kobo).
* `key` is unique: posting the same key twice returns the first journal instead of posting again, so a
  replayed webhook or a retried request can never move money twice.
"""
from django.db import IntegrityError, transaction
from django.db.models import Sum

from .models import Journal, JournalLine, LedgerAccount


class UnbalancedJournal(ValueError):
    pass


def post_journal(kind: str, *, key: str, lines: list[tuple[str, str, int]], ride=None, reference: str = "", memo: str = "") -> Journal:
    if not lines:
        raise UnbalancedJournal("A journal needs lines.")
    if any(not isinstance(amount, int) or isinstance(amount, bool) for _, _, amount in lines):
        raise UnbalancedJournal("Amounts must be whole kobo.")
    if sum(amount for _, _, amount in lines) != 0:
        raise UnbalancedJournal(f"Journal {kind} doesn't balance: {lines}")
    valid = set(LedgerAccount.values)
    if any(account not in valid for account, _, _ in lines):
        raise UnbalancedJournal("Unknown ledger account.")
    existing = Journal.objects.filter(idempotency_key=key).first()
    if existing:
        return existing
    try:
        with transaction.atomic():
            journal = Journal.objects.create(kind=kind, idempotency_key=key, ride=ride, reference=reference, memo=memo[:255])
            JournalLine.objects.bulk_create([JournalLine(journal=journal, account=a, owner_id=str(o or ""), amount=amt)
                                             for a, o, amt in lines if amt])
    except IntegrityError:
        # Another request posted the same key at the same moment: theirs wins.
        return Journal.objects.get(idempotency_key=key)
    return journal


def account_balance(account: str, owner_id: str | None = None) -> int:
    """Sum of an account's lines (+ debit, - credit). For liabilities like escrow, the money held is -balance."""
    qs = JournalLine.objects.filter(account=account)
    if owner_id is not None:
        qs = qs.filter(owner_id=str(owner_id))
    return qs.aggregate(s=Sum("amount"))["s"] or 0
