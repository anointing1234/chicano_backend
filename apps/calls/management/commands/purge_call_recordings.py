"""python manage.py purge_call_recordings [--days 180]: delete recordings past the retention period (Render cron: daily)."""
from django.core.management.base import BaseCommand

from apps.calls.services import purge_old_recordings


class Command(BaseCommand):
    help = "Delete call recordings older than CALL_RECORDING_RETENTION_DAYS (kept while the trip has an open ticket)."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=None)

    def handle(self, *args, **opts):
        n = purge_old_recordings(opts["days"])
        self.stdout.write(f"Deleted {n} recording(s).")
