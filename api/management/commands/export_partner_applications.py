"""python manage.py export_partner_applications [--out partner_applications.csv]

Partner programme applications (PartnerApplication) as CSV, oldest first.
"""
import csv

from django.core.management.base import BaseCommand

from api.models import PartnerApplication


class Command(BaseCommand):
    help = "Export partner programme applications as CSV."

    def add_arguments(self, parser):
        parser.add_argument("--out", default="", help="file to write (default: print)")

    def handle(self, *args, **options):
        stream = open(options["out"], "w", newline="", encoding="utf-8") if options["out"] else self.stdout
        try:
            writer = csv.writer(stream)
            writer.writerow([
                "received (UTC)", "name", "email", "job_title", "phone", "company",
                "website", "country", "country_code", "business_type", "active_customers",
                "territory", "products", "expected_licences", "message", "language",
                "source", "handled",
            ])
            for r in PartnerApplication.objects.order_by("created_at"):
                writer.writerow([
                    r.created_at.strftime("%Y-%m-%d %H:%M"),
                    r.name, r.email, r.job_title, r.phone, r.company, r.website,
                    r.country, r.country_code, r.business_type_label or r.business_type,
                    r.active_customers, r.territory,
                    ", ".join(r.product_names if r.product_names else r.products),
                    r.expected_year_one_licences, r.message, r.language,
                    r.source, "yes" if r.handled else "no",
                ])
        finally:
            if options["out"]:
                stream.close()
