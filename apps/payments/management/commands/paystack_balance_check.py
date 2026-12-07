"""python manage.py paystack_balance_check   Run hourly as a Render cron job."""
from django.core.management.base import BaseCommand

from apps.payments.jobs import balance_check


class Command(BaseCommand):
    help = "Alert Finance when the Paystack balance is too low for the payouts waiting."

    def handle(self, *args, **opts):
        self.stdout.write(str(balance_check()))
