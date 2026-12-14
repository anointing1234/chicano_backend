"""
Money. Every amount is an integer in KOBO (₦1 = 100 kobo), never a float.

Customer side
    Wallet / WalletTransaction   prepaid balance, refunds and credits land here. May go negative
                                 when a cash customer owes a cancellation fee (settled on next top-up).
    PaymentMethod                saved cards (only gateway tokens + last4 are stored, never card numbers)
    Payment                      every charge/refund attempt against a card or wallet (audit trail)
    PromoCode / PromoRedemption  discounts; the platform funds them, providers are paid the full fare

Provider side (drivers + riders)
    ProviderLedgerEntry          double-entry style ledger. Balance = sum(amount).
                                 Positive balance = Chicano Cruise owes the provider.
                                 Cash trips create a negative "cash_collected" entry because the
                                 provider already holds the customer's cash.
    Payout                       money sent to the provider's bank (weekly batch or instant cash-out)
    Incentive / IncentiveAward   trip-count bonuses (e.g. "25 trips this weekend = ₦10,000")

Worked example (cash car trip, from the design):
    fare ₦7,850 · promo -₦785 · tip ₦500 · commission 15% of fare = ₦1,177.50
    ledger (kobo): +785,000 fare, -117,750 commission, +50,000 tip, -756,500 cash_collected  => -39,250
    i.e. the driver keeps ₦7,565 cash and owes ₦392.50 net, settled against the next payout.
"""
from django.conf import settings
from django.db import models

from apps.core.models import BaseModel, Service


class Wallet(BaseModel):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="wallet")
    balance_amount = models.BigIntegerField(default=0)
    currency = models.CharField(max_length=3, default="NGN")


class WalletTxKind(models.TextChoices):
    TOPUP = "topup", "Top-up"
    RIDE_PAYMENT = "ride_payment", "Ride payment"
    TIP = "tip", "Tip"
    REFUND = "refund", "Refund"
    CREDIT = "credit", "Ride credit / referral"
    CANCELLATION_FEE = "cancellation_fee", "Cancellation fee"
    ADJUSTMENT = "adjustment", "Adjustment"


class WalletTransaction(BaseModel):
    wallet = models.ForeignKey(Wallet, on_delete=models.CASCADE, related_name="transactions")
    kind = models.CharField(max_length=20, choices=WalletTxKind.choices)
    amount = models.BigIntegerField(help_text="Signed: + credit, - debit (kobo).")
    balance_after = models.BigIntegerField()
    ride = models.ForeignKey("rides.Ride", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    reference = models.CharField(max_length=80, blank=True)
    note = models.CharField(max_length=255, blank=True)


class PaymentMethod(BaseModel):
    """A saved card. Card numbers never touch our servers: the app tokenises with the gateway SDK."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="payment_methods")
    brand = models.CharField(max_length=20)            # visa, mastercard, verve
    last4 = models.CharField(max_length=4)
    exp_month = models.PositiveSmallIntegerField()
    exp_year = models.PositiveSmallIntegerField()
    gateway = models.CharField(max_length=20, default="dummy")
    gateway_token = models.CharField(max_length=255, help_text="Authorization/token from Paystack or similar.")
    is_default = models.BooleanField(default=False)


class PaymentPurpose(models.TextChoices):
    RIDE = "ride", "Ride fare"
    TIP = "tip", "Tip"
    CANCELLATION_FEE = "cancellation_fee", "Cancellation fee"
    TOPUP = "topup", "Wallet top-up"
    REFUND = "refund", "Refund"


class Payment(BaseModel):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="payments")
    ride = models.ForeignKey("rides.Ride", null=True, blank=True, on_delete=models.SET_NULL, related_name="payments")
    purpose = models.CharField(max_length=20, choices=PaymentPurpose.choices)
    method = models.CharField(max_length=10)           # cash | card | wallet | transfer
    amount = models.BigIntegerField()
    status = models.CharField(max_length=10, choices=[("succeeded", "Succeeded"), ("failed", "Failed")])
    gateway_reference = models.CharField(max_length=120, blank=True)
    failure_reason = models.CharField(max_length=255, blank=True)


class DiscountType(models.TextChoices):
    PERCENT = "percent", "Percent"
    FLAT = "flat", "Flat amount"


class PromoCode(BaseModel):
    code = models.CharField(max_length=30, unique=True)
    description = models.CharField(max_length=160, blank=True, help_text="What the user sees, e.g. '10% off your next 2 rides'.")
    discount_type = models.CharField(max_length=7, choices=DiscountType.choices)
    value = models.PositiveIntegerField(help_text="Percent (e.g. 10) or flat kobo amount.")
    max_discount_amount = models.PositiveIntegerField(null=True, blank=True, help_text="Cap for percent promos (kobo).")
    service = models.CharField(max_length=4, choices=Service.choices, null=True, blank=True, help_text="Empty = cars and bikes.")
    usage_limit = models.PositiveIntegerField(null=True, blank=True, help_text="Total redemptions allowed.")
    per_user_limit = models.PositiveIntegerField(default=1)
    first_ride_only = models.BooleanField(default=False)
    budget_amount = models.PositiveBigIntegerField(null=True, blank=True, help_text="Stops when discounts reach this (kobo).")
    spent_amount = models.PositiveBigIntegerField(default=0)
    valid_from = models.DateTimeField()
    valid_to = models.DateTimeField()
    is_active = models.BooleanField(default=True)

    def save(self, *args, **kwargs):
        self.code = self.code.upper().strip()
        super().save(*args, **kwargs)


class PromoRedemption(BaseModel):
    promo = models.ForeignKey(PromoCode, on_delete=models.PROTECT, related_name="redemptions")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="promo_redemptions")
    ride = models.OneToOneField("rides.Ride", on_delete=models.CASCADE, related_name="promo_redemption")
    discount_amount = models.PositiveIntegerField()


class LedgerKind(models.TextChoices):
    FARE = "fare", "Trip fare"
    COMMISSION = "commission", "Platform commission"
    TIP = "tip", "Tip"
    CASH_COLLECTED = "cash_collected", "Cash collected from customer"
    CANCELLATION_FEE = "cancellation_fee", "Cancellation fee (your share)"
    INCENTIVE = "incentive", "Incentive bonus"
    PAYOUT = "payout", "Payout to bank"
    PAYOUT_FEE = "payout_fee", "Instant payout fee"
    PAYOUT_REVERSAL = "payout_reversal", "Failed payout returned"
    ADJUSTMENT = "adjustment", "Adjustment by staff"
    DEBT_REPAYMENT = "debt_repayment", "You paid what you owed"


class ProviderLedgerEntry(BaseModel):
    provider = models.ForeignKey("providers.ProviderProfile", on_delete=models.PROTECT, related_name="ledger")
    ride = models.ForeignKey("rides.Ride", null=True, blank=True, on_delete=models.SET_NULL, related_name="ledger_entries")
    payout = models.ForeignKey("payments.Payout", null=True, blank=True, on_delete=models.SET_NULL, related_name="ledger_entries")
    kind = models.CharField(max_length=20, choices=LedgerKind.choices, db_index=True)
    amount = models.BigIntegerField(help_text="Signed kobo. + owed to provider, - owed by provider.")
    note = models.CharField(max_length=255, blank=True)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError("Ledger entries are append-only. Post an adjustment instead.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Ledger entries are append-only.")


class PayoutStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    PROCESSING = "processing", "Processing"
    PAID = "paid", "Paid"
    FAILED = "failed", "Failed"
    ON_HOLD = "on_hold", "On hold"


class Payout(BaseModel):
    provider = models.ForeignKey("providers.ProviderProfile", on_delete=models.PROTECT, related_name="payouts")
    amount = models.PositiveBigIntegerField()
    fee_amount = models.PositiveIntegerField(default=0)
    method = models.CharField(max_length=10, choices=[("scheduled", "Weekly"), ("instant", "Instant")])
    status = models.CharField(max_length=10, choices=PayoutStatus.choices, default=PayoutStatus.PENDING, db_index=True)
    bank_name = models.CharField(max_length=80)
    bank_account_number = models.CharField(max_length=20)
    bank_account_name = models.CharField(max_length=120)
    reference = models.CharField(max_length=80, blank=True)
    failure_reason = models.CharField(max_length=255, blank=True)
    paid_at = models.DateTimeField(null=True, blank=True)
    processed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    # Paystack transfer (when PAYMENT_GATEWAY=paystack). reference = this payout's id, so a retry can't pay twice.
    bank_account = models.ForeignKey("payments.ProviderBankAccount", null=True, blank=True, on_delete=models.PROTECT, related_name="payouts")
    paystack_transfer_code = models.CharField(max_length=40, blank=True)


class Incentive(BaseModel):
    service = models.CharField(max_length=4, choices=Service.choices)
    name = models.CharField(max_length=80)
    description = models.CharField(max_length=160, blank=True)
    target_trips = models.PositiveIntegerField()
    reward_amount = models.PositiveIntegerField(help_text="kobo")
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    min_acceptance_rate = models.PositiveSmallIntegerField(default=80)
    is_active = models.BooleanField(default=True)


class IncentiveAward(BaseModel):
    incentive = models.ForeignKey(Incentive, on_delete=models.PROTECT, related_name="awards")
    provider = models.ForeignKey("providers.ProviderProfile", on_delete=models.CASCADE, related_name="incentive_awards")
    amount = models.PositiveIntegerField()

    class Meta(BaseModel.Meta):
        constraints = [models.UniqueConstraint(fields=["incentive", "provider"], name="one_award_per_incentive")]


# =============================================================================== Paystack money (December 2026)
#
# Chicano holds customer money in its own Paystack balance and tracks every naira in a double-entry
# journal: each Journal's lines add up to zero. Journals and lines are append-only: corrections are
# new reversing journals, never edits (see payments/ledger.py and the database trigger in migration 0003).
#
# Accounts (JournalLine.account):
#   psp_clearing      money Paystack holds for Chicano (in when customers pay, out when payouts go)
#   escrow            a transfer trip's money, held until the trip ends (owner = ride)
#   platform_revenue  Chicano's commission (cars 15%, bikes 10%, haulage 20%)
#   provider_payable  what Chicano owes a driver/rider (owner = provider), mirrors ProviderLedgerEntry for Paystack money
#   customer_wallet   customers' wallet balances (owner = user)
#   suspense          money that arrived but didn't match anything (wrong amount, late, unknown): Finance decides
#   psp_fees          Paystack's fees, paid by Chicano (never by the driver)

class LedgerAccount(models.TextChoices):
    PSP_CLEARING = "psp_clearing", "Paystack clearing"
    ESCROW = "escrow", "Escrow (transfer trips)"
    PLATFORM_REVENUE = "platform_revenue", "Chicano commission"
    PROVIDER_PAYABLE = "provider_payable", "Owed to drivers/riders"
    CUSTOMER_WALLET = "customer_wallet", "Customer wallets"
    SUSPENSE = "suspense", "Suspense (unmatched money)"
    PSP_FEES = "psp_fees", "Paystack fees"


class Journal(BaseModel):
    kind = models.CharField(max_length=40, db_index=True)        # escrow_funded, escrow_released, wallet_topup, payout_sent ...
    reference = models.CharField(max_length=120, blank=True, db_index=True)   # Paystack reference when there is one
    idempotency_key = models.CharField(max_length=160, unique=True)
    ride = models.ForeignKey("rides.Ride", null=True, blank=True, on_delete=models.PROTECT, related_name="journals")
    memo = models.CharField(max_length=255, blank=True)

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError("Journals are append-only. Post a reversing journal instead.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Journals are append-only.")


class JournalLine(BaseModel):
    journal = models.ForeignKey(Journal, on_delete=models.PROTECT, related_name="lines")
    account = models.CharField(max_length=20, choices=LedgerAccount.choices, db_index=True)
    owner_id = models.CharField(max_length=64, blank=True, db_index=True, help_text="Ride, provider or user id for per-owner accounts.")
    amount = models.BigIntegerField(help_text="Signed kobo: + debit, - credit. A journal's lines sum to 0.")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError("Journal lines are append-only.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("Journal lines are append-only.")


class VirtualAccountPurpose(models.TextChoices):
    WALLET = "wallet", "Customer wallet top-up"
    REPAYMENT = "repayment", "Driver/rider commission repayment"


class VirtualAccountStatus(models.TextChoices):
    PENDING = "pending", "Being created"
    ACTIVE = "active", "Active"
    FAILED = "failed", "Failed"


class VirtualAccount(BaseModel):
    """A permanent account number from Paystack (Dedicated Virtual Account), created only with the person's consent."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="virtual_accounts")
    purpose = models.CharField(max_length=10, choices=VirtualAccountPurpose.choices)
    status = models.CharField(max_length=10, choices=VirtualAccountStatus.choices, default=VirtualAccountStatus.PENDING)
    paystack_customer_code = models.CharField(max_length=40, db_index=True)
    paystack_email = models.CharField(max_length=160)
    bank_name = models.CharField(max_length=80, blank=True)
    account_number = models.CharField(max_length=20, blank=True, db_index=True)
    account_name = models.CharField(max_length=160, blank=True)
    failure_reason = models.CharField(max_length=255, blank=True)
    consented_at = models.DateTimeField()

    class Meta(BaseModel.Meta):
        constraints = [models.UniqueConstraint(fields=["user", "purpose"], name="one_virtual_account_per_purpose")]


class EscrowStatus(models.TextChoices):
    AWAITING_PAYMENT = "awaiting_payment", "Waiting for the transfer"
    FUNDED = "funded", "Money received"
    EXPIRED = "expired", "Expired (no money)"
    REJECTED = "rejected", "Rejected by Paystack (wrong amount or failed checks)"
    REFUNDED = "refunded", "Refunded to the customer"
    RELEASED = "released", "Released: trip completed"
    CANCELLED = "cancelled", "Trip cancelled before any money arrived"


class Escrow(BaseModel):
    """A one-time Paystack 'Pay with Transfer' account for one transfer trip."""
    ride = models.ForeignKey("rides.Ride", on_delete=models.PROTECT, related_name="escrows")
    reference = models.CharField(max_length=80, unique=True)
    amount = models.PositiveBigIntegerField()
    status = models.CharField(max_length=20, choices=EscrowStatus.choices, default=EscrowStatus.AWAITING_PAYMENT, db_index=True)
    bank_name = models.CharField(max_length=80)
    account_number = models.CharField(max_length=20)
    account_name = models.CharField(max_length=160)
    expires_at = models.DateTimeField(db_index=True)
    funded_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)


class BankAccountStatus(models.TextChoices):
    PENDING = "pending", "Waiting for the code"
    ACTIVE = "active", "Active"
    RETIRED = "retired", "Replaced"
    ABANDONED = "abandoned", "Not confirmed"


class ProviderBankAccount(BaseModel):
    """The ONE bank account a driver/rider is paid into. Checked with the bank, confirmed by SMS code."""
    provider = models.ForeignKey("providers.ProviderProfile", on_delete=models.PROTECT, related_name="bank_accounts")
    bank_code = models.CharField(max_length=10)
    bank_name = models.CharField(max_length=80)
    account_number = models.CharField(max_length=10)
    account_name = models.CharField(max_length=160, help_text="The name the bank has on the account (from Paystack).")
    name_matches = models.BooleanField(default=False, help_text="False = needs staff review before payouts.")
    status = models.CharField(max_length=10, choices=BankAccountStatus.choices, default=BankAccountStatus.PENDING, db_index=True)
    paystack_recipient_code = models.CharField(max_length=40, blank=True)
    activated_at = models.DateTimeField(null=True, blank=True)
    cooldown_until = models.DateTimeField(null=True, blank=True, help_text="No payouts before this (48 h after a change).")

    class Meta(BaseModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["provider"], condition=models.Q(status="active"), name="one_active_bank_account"),
            models.UniqueConstraint(fields=["bank_code", "account_number"], condition=models.Q(status="active"),
                                    name="bank_account_not_shared"),
        ]

    @property
    def masked_number(self) -> str:
        return f"•••• {self.account_number[-4:]}"


class InboundPayment(BaseModel):
    """Every payment Paystack confirmed to us. `reference` is unique, so the same money can never post twice."""
    reference = models.CharField(max_length=120, unique=True)
    channel = models.CharField(max_length=30)             # bank_transfer (escrow) | dedicated_nuban (DVA)
    amount = models.BigIntegerField()
    fees = models.BigIntegerField(default=0)
    paid_at = models.DateTimeField(null=True, blank=True)
    escrow = models.ForeignKey(Escrow, null=True, blank=True, on_delete=models.PROTECT, related_name="payments")
    virtual_account = models.ForeignKey(VirtualAccount, null=True, blank=True, on_delete=models.PROTECT, related_name="payments")
    status = models.CharField(max_length=12, choices=[("matched", "Matched"), ("suspense", "Suspense")])
    note = models.CharField(max_length=255, blank=True)


class WebhookEvent(BaseModel):
    """Every Paystack webhook we accepted (signature checked). Unique per event + reference: replays are ignored."""
    event = models.CharField(max_length=60)
    reference = models.CharField(max_length=160)
    signature_scheme = models.CharField(max_length=10)    # v1 (Paystack-Signature) | legacy (X-Paystack-Signature)
    body_sha256 = models.CharField(max_length=64)
    payload = models.JSONField()
    processed_at = models.DateTimeField(null=True, blank=True)
    outcome = models.CharField(max_length=255, blank=True)

    class Meta(BaseModel.Meta):
        constraints = [models.UniqueConstraint(fields=["event", "reference"], name="webhook_event_once")]


class IdempotencyRecord(BaseModel):
    """The first response to a money/booking POST, replayed when the app retries with the same Idempotency-Key."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    key = models.CharField(max_length=100)
    path = models.CharField(max_length=200)
    status_code = models.PositiveSmallIntegerField()
    body = models.JSONField()

    class Meta(BaseModel.Meta):
        constraints = [models.UniqueConstraint(fields=["user", "key"], name="idempotency_key_once")]
