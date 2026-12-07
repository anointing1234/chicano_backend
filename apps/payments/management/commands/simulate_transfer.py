"""
DEVELOPMENT ONLY (PAYMENT_GATEWAY=fake): pretend money arrived by bank transfer, to try the apps end to end.

    python manage.py simulate_transfer 9912345678 2150        # an escrow account: pay a transfer trip (₦2,150)
    python manage.py simulate_transfer 8812345678 5000        # a wallet / repayment account number: top up ₦5,000

It goes through exactly the same code as a real, verified Paystack webhook.
"""
import uuid

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.payments.models import Escrow, EscrowStatus, VirtualAccount
from apps.payments.paystack import FakePaystackClient
from apps.payments.psp import handle_event


class Command(BaseCommand):
    help = "DEV ONLY: simulate a bank transfer into an escrow or virtual account (PAYMENT_GATEWAY=fake)."

    def add_arguments(self, parser):
        parser.add_argument("account_number")
        parser.add_argument("naira", type=float)

    def handle(self, *args, account_number, naira, **opts):
        if settings.PAYMENT_GATEWAY != "fake" or not settings.DEBUG:
            raise CommandError("Only with PAYMENT_GATEWAY=fake and DEBUG on.")
        amount = round(naira * 100)
        escrow = Escrow.objects.filter(account_number=account_number, status=EscrowStatus.AWAITING_PAYMENT).order_by("-created_at").first()
        if escrow:
            data = {"reference": escrow.reference, "status": "success", "amount": amount, "currency": "NGN", "channel": "bank_transfer"}
        else:
            va = VirtualAccount.objects.filter(account_number=account_number).first()
            if not va:
                raise CommandError("No open escrow or virtual account with that number.")
            data = {"reference": f"fake_{uuid.uuid4().hex[:16]}", "status": "success", "amount": amount, "currency": "NGN",
                    "channel": "dedicated_nuban", "customer": {"customer_code": va.paystack_customer_code, "email": va.paystack_email}}
        FakePaystackClient.charges[data["reference"]] = data
        self.stdout.write(self.style.SUCCESS(handle_event("charge.success", {"reference": data["reference"]})))
