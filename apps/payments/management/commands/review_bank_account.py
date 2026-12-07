"""
python manage.py review_bank_account <provider phone> --approve|--reject --staff <staff phone> [--note "..."]

A payout account whose bank name didn't match the driver's profile name is held for review. After checking the
person's ID, a Finance or Super admin approves it (payouts can start after the 48 h hold) or rejects it.
Every decision is written to the audit log.
"""
from django.core.management.base import BaseCommand, CommandError

from apps.accounts.models import User
from apps.core.models import AuditLog
from apps.payments.models import BankAccountStatus, ProviderBankAccount


class Command(BaseCommand):
    help = "Approve or reject a payout account held because the bank name didn't match."

    def add_arguments(self, parser):
        parser.add_argument("phone")
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument("--approve", action="store_true")
        group.add_argument("--reject", action="store_true")
        parser.add_argument("--staff", required=True, help="Phone of the Finance / Super admin making the decision.")
        parser.add_argument("--note", default="")

    def handle(self, *args, phone, approve, reject, staff, note, **opts):
        reviewer = User.objects.filter(phone=staff, is_staff=True, staff_role__in=["finance", "super_admin"]).first()
        if not reviewer:
            raise CommandError("--staff must be a Finance or Super admin account.")
        account = ProviderBankAccount.objects.filter(provider__user__phone=phone, status=BankAccountStatus.ACTIVE).first()
        if not account:
            raise CommandError("No active payout account for that phone.")
        if approve:
            account.name_matches = True
            account.save(update_fields=["name_matches", "updated_at"])
        else:
            account.status = BankAccountStatus.RETIRED
            account.save(update_fields=["status", "updated_at"])
        AuditLog.objects.create(actor=reviewer, action="bank_account.approve" if approve else "bank_account.reject",
                                target_type="ProviderBankAccount", target_id=str(account.pk),
                                data={"bank": account.bank_name, "last4": account.account_number[-4:], "bank_name_on_account": account.account_name, "note": note})
        self.stdout.write(self.style.SUCCESS("Approved." if approve else "Rejected: they must add a new account."))
