"""
Django admin for payments: READ-ONLY for every money record.

Ledger entries, payouts, wallets, payments, journals and webhook events can be viewed here but never
added, changed or deleted. Corrections are new reversing entries made through the services (with an
audit log), not edits. Promo codes and incentives stay editable: they are rules, not money records.
"""
from django.contrib import admin

from .models import (Escrow, Incentive, IncentiveAward, InboundPayment, Journal, JournalLine, Payment, PaymentMethod, Payout,
                     PromoCode, PromoRedemption, ProviderBankAccount, ProviderLedgerEntry, VirtualAccount, Wallet,
                     WalletTransaction, WebhookEvent)


class ReadOnlyAdmin(admin.ModelAdmin):
    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class JournalLineInline(admin.TabularInline):
    model = JournalLine
    extra = 0
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False


@admin.register(Journal)
class JournalAdmin(ReadOnlyAdmin):
    list_display = ["created_at", "kind", "reference", "ride"]
    search_fields = ["reference", "idempotency_key"]
    inlines = [JournalLineInline]


for model in (Wallet, WalletTransaction, PaymentMethod, Payment, ProviderLedgerEntry, Payout, PromoRedemption, IncentiveAward,
              Escrow, VirtualAccount, InboundPayment, WebhookEvent):
    admin.site.register(model, ReadOnlyAdmin)


@admin.register(ProviderBankAccount)
class ProviderBankAccountAdmin(ReadOnlyAdmin):
    list_display = ["provider", "bank_name", "masked_number", "status", "cooldown_until"]
    exclude = ["account_number"]

    @admin.display(description="Account")
    def masked_number(self, obj):
        return obj.masked_number


admin.site.register([PromoCode, Incentive])
