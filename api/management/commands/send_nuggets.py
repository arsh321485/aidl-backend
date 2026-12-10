"""Send the nuggets that are due (nuggets.py): short follow-up tips after someone acknowledged a card.
At most two a day per person, weekdays, 10:00 and 15:00 their time, so run it HOURLY (cron: `0 * * * *`):

    python manage.py send_nuggets

Does nothing unless NUGGETS_ENABLED=True. The daily schedule_package_cards job calls it too.
"""

from django.core.management.base import BaseCommand

from api.nuggets import dispatch_all


class Command(BaseCommand):
    help = "Send the nuggets that are due."

    def handle(self, *args, **options):
        self.stdout.write(f"{dispatch_all()} nugget(s) sent")
