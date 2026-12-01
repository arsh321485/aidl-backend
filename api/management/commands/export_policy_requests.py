"""python manage.py export_policy_requests [--out policy_requests.csv]

The website's "Build my AI policy" requests (PolicyRequest) as CSV, oldest first.
"""
import csv

from django.core.management.base import BaseCommand

from api.models import PolicyRequest


class Command(BaseCommand):
    help = 'Export the website "Build my AI policy" requests as CSV.'

    def add_arguments(self, parser):
        parser.add_argument("--out", default="", help="file to write (default: print)")

    def handle(self, *args, **options):
        stream = open(options["out"], "w", newline="", encoding="utf-8") if options["out"] else self.stdout
        try:
            writer = csv.writer(stream)
            writer.writerow(["received (UTC)", "name", "email", "role", "company", "country", "employees", "needs",
                             "source", "handled"])
            for r in PolicyRequest.objects.order_by("created_at"):
                writer.writerow([r.created_at.strftime("%Y-%m-%d %H:%M"), r.name, r.email, r.role, r.company,
                                 r.country, r.employees, r.needs.replace("\n", "; "), r.source,
                                 "yes" if r.handled else "no"])
        finally:
            if options["out"]:
                stream.close()
        if options["out"]:
            self.stdout.write(f"Wrote {options['out']}")
