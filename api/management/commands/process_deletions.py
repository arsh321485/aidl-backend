"""Run pending organization deletions whose 30-day grace period has passed.

    python manage.py process_deletions

Also called daily by schedule_package_cards."""

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = "Execute pending AIDL organization deletions past their grace period."

    def handle(self, *args, **options):
        from api.org_deletion import process_pending

        results = process_pending()
        for r in results:
            self.stdout.write(self.style.SUCCESS(f"Deleted: {r}"))
        if not results:
            self.stdout.write("No deletions due.")
