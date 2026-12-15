"""Daily job: start renewal cycles, send reminders, expire overdue licences."""

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Process licence renewals for all paid organizations"

    def handle(self, *args, **options):
        from api.licence_renewal import process_all_orgs

        total = process_all_orgs()
        self.stdout.write(f"Processed {total} renewal actions")
