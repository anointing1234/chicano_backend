"""python manage.py reconcile_paystack [--date YYYY-MM-DD]   (default: yesterday). Run daily as a Render cron job."""
from datetime import date, timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.payments.jobs import reconcile


class Command(BaseCommand):
    help = "Compare a day of Paystack payments and transfers with Chicano's records; alert Finance on any difference."

    def add_arguments(self, parser):
        parser.add_argument("--date", type=date.fromisoformat, default=None)

    def handle(self, *args, **opts):
        day = opts["date"] or (timezone.localdate() - timedelta(days=1))
        result = reconcile(day)
        for problem in result.get("problems", []):
            self.stdout.write(self.style.WARNING(problem))
        self.stdout.write(self.style.SUCCESS(f"Reconciled {day}: {len(result.get('problems', []))} problem(s)") if "day" in result
                          else result.get("skipped", ""))
