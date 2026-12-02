"""Google Workspace weekly plan cards (integrations/google_workspace/weekly.py): give each licensed
person their next approved card when its slot has passed, email it, and send one reminder email
for a card still not acknowledged after 7 days. Run hourly, e.g. a Render cron job:

    python manage.py workspace_weekly_cards
"""

from django.core.management.base import BaseCommand

from integrations.google_workspace import weekly


class Command(BaseCommand):
    help = "Deliver and email Google Workspace weekly plan cards, and send 7-day reminders."

    def handle(self, *args, **options):
        out = weekly.run()
        self.stdout.write(f"{out['delivered']} card(s) delivered, {out['reminded']} reminder(s) sent")
